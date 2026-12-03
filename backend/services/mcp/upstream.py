"""Authenticated calls to the OSS API and Engine services."""

import asyncio
import contextvars
import logging
import time
import uuid
from typing import Any

import httpx

from .auth import Identity
from .config import config
from .errors import McpError, from_upstream_status
from .shaper import unwrap

logger = logging.getLogger(__name__)

mcp_trace_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_trace_id", default=None
)
REQUEST_ID_HEADER = "X-Request-Id"


def _upstream_reason(resp: httpx.Response) -> str | None:
    try:
        body = resp.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    if isinstance(detail, str):
        return detail.strip()[:300] or None
    if isinstance(detail, list) and detail:
        first = detail[0]
        if isinstance(first, dict):
            return str(first.get("msg") or first.get("message") or first)[:300]
        return str(first)[:300]
    error = body.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"].strip()[:300] or None
    message = body.get("message")
    if isinstance(message, str):
        return message.strip()[:300] or None
    return None


def _apply_trace(headers: dict[str, str], trace_id: str | None) -> None:
    resolved = (trace_id or mcp_trace_id.get() or "").strip() or uuid.uuid4().hex
    headers[REQUEST_ID_HEADER] = resolved


class UpstreamClient:
    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(config.read_timeout_ms / 1000.0),
                limits=httpx.Limits(
                    max_connections=50,
                    max_keepalive_connections=20,
                    keepalive_expiry=30.0,
                ),
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def request(
        self,
        identity: Identity,
        service: str,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        raw: bool = False,
        trace_id: str | None = None,
    ) -> tuple[Any, int, float]:
        if not config.internal_call_secret:
            raise McpError(
                "PRECONDITION_FAILED",
                "INTERNAL_CALL_SECRET 未配置，MCP 无法调用内部服务",
            )
        client = await self._get_client()
        started = time.perf_counter()
        headers = {
            "Accept": "application/json",
            "X-Internal-Call": config.internal_call_secret,
            "X-User-Id": identity.user_id,
            "X-Tenant-Id": identity.tenant_id,
            # 调用来源标记：后端据此把训练任务标记为 mcp 提交，
            # 前端「执行训练」页据此识别并同步展示 MCP 训练进度与日志。
            "X-Client-Source": "mcp",
        }
        _apply_trace(headers, trace_id)
        try:
            response = await client.request(
                method,
                f"{config.service_base(service)}{path}",
                params={
                    key: value
                    for key, value in (params or {}).items()
                    if value is not None
                },
                json=json_body,
                headers=headers,
                timeout=timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise McpError(
                "UPSTREAM_TIMEOUT", f"{path} 超时", failed_source=path
            ) from exc
        except httpx.HTTPError as exc:
            raise McpError(
                "UPSTREAM_UNAVAILABLE", f"{path} 连接失败", failed_source=path
            ) from exc

        elapsed = (time.perf_counter() - started) * 1000
        if response.status_code >= 400:
            envelope = from_upstream_status(
                response.status_code,
                failed_source=path,
                message=_upstream_reason(response),
            )
            raise McpError(
                envelope["error"]["code"],
                envelope["error"]["message"],
                failed_source=path,
                upstream_status=response.status_code,
            )
        if response.status_code == 204 or not response.content:
            return ({} if not raw else {}), response.status_code, elapsed
        try:
            payload = response.json()
        except ValueError as exc:
            raise McpError(
                "UPSTREAM_ERROR", f"{path} 返回非 JSON", failed_source=path
            ) from exc
        return (payload if raw else unwrap(payload)), response.status_code, elapsed


class ToolContext:
    def __init__(
        self, identity: Identity, client: UpstreamClient, trace_id: str | None = None
    ):
        self.identity = identity
        self.client = client
        self.trace_id = (
            trace_id or mcp_trace_id.get() or ""
        ).strip() or uuid.uuid4().hex
        self.missing_sources: list[str] = []
        self.warnings: list[str] = []
        self.units: dict[str, str] = {}
        self.upstream_calls = 0
        self.upstream_total_ms = 0.0
        self._semaphore = asyncio.Semaphore(6)

    async def fetch(
        self,
        source_id: str,
        service: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        method: str = "GET",
        critical: bool = True,
        heavy: bool = False,
        default: Any = None,
        raw: bool = False,
        timeout_ms: int | None = None,
    ) -> Any:
        timeout_s = (
            timeout_ms or (config.heavy_timeout_ms if heavy else config.read_timeout_ms)
        ) / 1000.0
        async with self._semaphore:
            try:
                token = mcp_trace_id.set(self.trace_id)
                try:
                    data, _status, elapsed = await self.client.request(
                        self.identity,
                        service,
                        method,
                        path,
                        params=params,
                        json_body=json_body,
                        timeout_s=timeout_s,
                        raw=raw,
                    )
                finally:
                    mcp_trace_id.reset(token)
            except McpError as exc:
                exc.failed_source = source_id
                if critical:
                    raise
                self.missing_sources.append(source_id)
                self.warnings.append(f"{source_id} 不可用：{exc.message or exc.code}")
                logger.info("non-critical source failed: %s (%s)", source_id, exc.code)
                return default
            self.upstream_calls += 1
            self.upstream_total_ms += elapsed
            return data

    async def gather(self, calls: list[tuple[str, Any]]) -> dict[str, Any]:
        if not calls:
            return {}
        results = await asyncio.gather(
            *[coro for _name, coro in calls], return_exceptions=True
        )
        out: dict[str, Any] = {}
        for (source_id, _coro), value in zip(calls, results, strict=False):
            if isinstance(value, BaseException):
                if isinstance(value, McpError):
                    raise value
                if isinstance(value, asyncio.CancelledError):
                    raise value
                raise McpError(
                    "INTERNAL_ERROR", "数据源调用失败", failed_source=source_id
                )
            out[source_id] = value
        return out

    def note(self, message: str) -> None:
        self.warnings.append(message)

    def mark_degraded(self, source_id: str, reason: str | None = None) -> None:
        if source_id and source_id not in self.missing_sources:
            self.missing_sources.append(source_id)
        if reason:
            self.warnings.append(reason)


upstream_client = UpstreamClient()
