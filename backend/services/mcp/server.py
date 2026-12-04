"""MCP transport: Streamable HTTP + JSON-RPC 2.0.

The transport only handles protocol, auth, rate limiting and audit. Tool
definitions live in ``registry`` and are implemented under ``tools/``.
"""

import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from . import errors
from .auth import token_exchange
from .config import config
from .errors import McpError
from .governance import audit, rate_limiter
from .registry import TOOL_META_KEY, registry
from .shaper import (
    build_meta,
    normalize_schema_arrays,
    validate_required,
)
from .task import submission_store
from .upstream import ToolContext, mcp_trace_id, upstream_client

# Importing tools registers them.
from . import tools  # noqa: F401

logging.basicConfig(
    level=getattr(logging, config.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("quantmind.mcp")

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "quantmind-mcp", "version": "0.1.0"}

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# Errors that prove the upstream never accepted the submission. Only these
# release the idempotency receipt; every other failure keeps it, because the
# request may already have reached the upstream (timeout after accept) and a
# retry must not start a second task.
NOT_SUBMITTED_CODES = frozenset(
    {
        "AUTH_MISSING_CREDENTIAL",
        "AUTH_INVALID_KEY",
        "SCOPE_DENIED",
        "TOOL_NOT_FOUND",
        "INVALID_ARGUMENT",
        "RATE_LIMITED",
        "CONCURRENCY_LIMITED",
        "PRECONDITION_FAILED",
    }
)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    yield
    await token_exchange.close()
    await upstream_client.close()


app = FastAPI(title="QuantMind MCP", version="0.1.0", lifespan=_lifespan)


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}


def _jsonrpc_result(req_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _text_content(payload: dict, *, is_error: bool = False) -> dict:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            }
        ],
        "structuredContent": payload,
        "isError": is_error,
    }


def _credentials(request: Request) -> tuple[str | None, str | None]:
    return (
        request.headers.get("x-access-key"),
        request.headers.get("x-secret-key"),
    )


def _client_info(request: Request) -> dict:
    agent = request.headers.get("user-agent")
    return {"user_agent": agent} if agent else {}


def _auth_status(exc: McpError) -> int:
    if exc.code == "UPSTREAM_UNAVAILABLE":
        return 503
    if exc.code == "SCOPE_DENIED":
        return 403
    return 401


def _auth_failure(req_id: Any, exc: McpError) -> JSONResponse:
    return JSONResponse(
        _jsonrpc_error(req_id, INVALID_REQUEST, exc.code, exc.to_envelope()["error"]),
        status_code=_auth_status(exc),
    )


def _request_trace_id(request: Request) -> str:
    candidate = (request.headers.get("x-request-id") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", candidate):
        return candidate
    return uuid.uuid4().hex


async def _resolve_identity(request: Request):
    access_key, secret_key = _credentials(request)
    return await token_exchange.resolve(access_key, secret_key)


def _success_envelope(ctx: ToolContext, data: Any) -> dict:
    if not isinstance(data, dict):
        data = {"result": data}
    extra = data.pop(TOOL_META_KEY, None) or {}
    meta = build_meta(
        as_of=data.get("as_of"),
        units=ctx.units or None,
        degraded=bool(ctx.missing_sources),
        missing_sources=ctx.missing_sources,
        notes=ctx.warnings or None,
        truncated=bool(extra.get("truncated")),
        poll_after_ms=extra.get("poll_after_ms"),
        task=extra.get("task"),
    )
    return {"ok": True, "data": data, "meta": meta}


def _receipt_action(is_error: bool, code: str | None) -> str:
    """Decide what to do with an idempotency receipt after a tool call."""
    if not is_error:
        return "finish"
    if code in NOT_SUBMITTED_CODES:
        return "drop"
    return "keep"


def _append_note(envelope: dict[str, Any], note: str) -> dict[str, Any]:
    """Attach a bookkeeping warning without losing the tool's real result."""
    if envelope.get("ok"):
        meta = envelope.setdefault("meta", {})
        notes = list(meta.get("notes") or [])
        if note not in notes:
            notes.append(note)
        meta["notes"] = notes
        meta["warnings"] = list(notes)
    else:
        envelope.setdefault("error", {})["note"] = note
    return envelope


@app.get("/health")
async def health():
    return {
        "status": "healthy" if config.enabled else "degraded",
        "service": "quantmind-mcp",
        "enabled": config.enabled,
        "tools": len(registry.all()),
    }


@app.post("/mcp")
async def mcp_endpoint(request: Request):
    raw_body = await request.body()
    if config.max_request_bytes > 0 and len(raw_body) > config.max_request_bytes:
        return JSONResponse(
            _jsonrpc_error(None, INVALID_REQUEST, "请求体过大"),
            status_code=413,
        )
    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(_jsonrpc_error(None, PARSE_ERROR, "请求不是合法 JSON"))

    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return JSONResponse(
            _jsonrpc_error(None, INVALID_REQUEST, "JSON-RPC 请求格式无效"),
            status_code=400,
        )

    req_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}
    if not isinstance(params, dict):
        return JSONResponse(
            _jsonrpc_error(req_id, INVALID_PARAMS, "params 必须是对象"),
            status_code=400,
        )

    if method in {"notifications/initialized", "notifications/cancelled"}:
        if "id" not in payload:
            return Response(status_code=202)
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {}})

    if method == "initialize":
        return JSONResponse(
            _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "serverInfo": SERVER_INFO,
                    "capabilities": {"tools": {"listChanged": False}},
                    "instructions": (
                        "QuantMind OSS MCP 第一阶段：模型训练、推理、因子挖掘、策略回测。"
                        "先调用 qm_guide 看步骤，再调用 qm_whoami 确认 scope。"
                        "任务型工具提交后立即返回 task_id，用 qm_task_status 轮询；"
                        "所有工具返回 {ok, data, meta}，meta.degraded=true 表示部分数据源缺失。"
                    ),
                },
            )
        )

    if method == "ping":
        return JSONResponse(_jsonrpc_result(req_id, {}))

    if method == "tools/list":
        return await _handle_tools_list(req_id, request)

    if method == "tools/call":
        return await _handle_tools_call(req_id, request, params)

    return JSONResponse(
        _jsonrpc_error(req_id, METHOD_NOT_FOUND, f"不支持的方法: {method}")
    )


async def _handle_tools_list(req_id: Any, request: Request):
    try:
        identity = await _resolve_identity(request)
        if not config.enabled:
            raise McpError(
                "UPSTREAM_UNAVAILABLE",
                "MCP 服务未启用（MCP_ENABLED=false）",
                retryable=False,
            )
    except McpError as exc:
        return _auth_failure(req_id, exc)
    return JSONResponse(
        _jsonrpc_result(req_id, {"tools": registry.to_manifest(identity.scopes)})
    )


async def _handle_tools_call(req_id: Any, request: Request, params: dict):
    started = time.perf_counter()
    trace_id = _request_trace_id(request)
    trace_token = mcp_trace_id.set(trace_id)
    tool_name = params.get("name")
    arguments = params.get("arguments") or {}

    identity = None
    envelope: dict[str, Any]
    is_error = False
    error_code = None
    ctx = None
    reservation = None
    replayed = False

    try:
        identity = await _resolve_identity(request)
        if not config.enabled:
            raise McpError(
                "UPSTREAM_UNAVAILABLE",
                "MCP 服务未启用（MCP_ENABLED=false）",
                retryable=False,
            )
        spec = registry.get(tool_name) if isinstance(tool_name, str) else None
        if spec is None:
            raise McpError("TOOL_NOT_FOUND")
        if not identity.has_all(spec.scopes):
            raise McpError(
                "SCOPE_DENIED",
                f"{tool_name} 需要 {spec.scopes}",
                details={"required_scopes": spec.scopes},
            )
        if not isinstance(arguments, dict):
            raise McpError("INVALID_ARGUMENT", "arguments 必须是对象")

        allowed, retry_ms = rate_limiter.consume(
            identity.owner, limit=config.rate_limit_per_min
        )
        if not allowed:
            raise McpError(
                "RATE_LIMITED",
                "请求过于频繁",
                details={"retry_after_ms": retry_ms},
            )

        arguments = normalize_schema_arrays(arguments, spec.input_schema)
        validate_required(arguments, spec.input_schema)

        if spec.task_type:
            reservation, cached = submission_store.begin(
                identity.owner, spec.name, arguments
            )
            if cached is not None:
                # Replay of a finished submission: serve the original receipt
                # but keep it audited, otherwise duplicate submits are invisible.
                envelope = cached
                is_error = not envelope.get("ok", False)
                error_code = envelope.get("error", {}).get("code")
                replayed = True

        if not replayed:
            ctx = ToolContext(identity, upstream_client, trace_id=trace_id)
            data = await spec.handler(ctx, arguments)  # type: ignore[misc]
            envelope = _success_envelope(ctx, data)
            is_error = False
    except McpError as exc:
        envelope = exc.to_envelope()
        is_error = True
        error_code = exc.code
    except Exception:
        logger.exception("tool %s failed", tool_name)
        envelope = errors.failure("INTERNAL_ERROR", "内部错误")
        is_error = True
        error_code = "INTERNAL_ERROR"
    finally:
        mcp_trace_id.reset(trace_token)

    if reservation is not None:
        code = envelope.get("error", {}).get("code") if is_error else None
        action = _receipt_action(is_error, code)
        try:
            if action == "drop":
                # The upstream never accepted the submission: release the key so
                # the caller can fix the request and retry with the same key.
                submission_store.drop(reservation)
            elif action == "keep":
                # Outcome unknown (timeout / internal error after the request was
                # sent). Keep the receipt: a retry must not create a second task.
                submission_store.keep(reservation)
            else:
                submission_store.finish(reservation, envelope)
        except McpError as exc:
            # Bookkeeping failed, but the upstream task may well exist. Never
            # replace a successful envelope, or the client loses its task_id.
            logger.warning(
                "idempotency receipt update failed for %s: %s", tool_name, exc.code
            )
            envelope = _append_note(
                envelope,
                f"提交回执保存失败（{exc.code}），请用 qm_task_list 核对该任务是否已创建",
            )
            is_error = not envelope.get("ok", False)
            error_code = envelope.get("error", {}).get("code")

    elapsed_ms = (time.perf_counter() - started) * 1000
    if identity is not None:
        audit(
            trace_id=trace_id,
            identity=identity,
            tool_name=str(tool_name or ""),
            status="error" if is_error else "ok",
            error_code=error_code,
            elapsed_ms=elapsed_ms,
            upstream_calls=ctx.upstream_calls if ctx else 0,
            response_bytes=len(
                json.dumps(envelope, ensure_ascii=False).encode("utf-8")
            ),
            client_info=_client_info(request),
            replayed=replayed,
        )
    return _tool_response(req_id, envelope, is_error, trace_id)


def _tool_response(
    req_id: Any, envelope: dict, is_error: bool, trace_id: str
) -> JSONResponse:
    response = JSONResponse(
        _jsonrpc_result(req_id, _text_content(envelope, is_error=is_error))
    )
    response.headers["X-Request-Id"] = trace_id
    return response
