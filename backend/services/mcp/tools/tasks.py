"""Unified task status, cancel and list tools."""

from typing import Any

from ..errors import McpError
from ..registry import TOOL_META_KEY, arg, build_input_schema, register_tool
from ..shaper import poll_after_ms_for
from ._helpers import to_int
from ..task import (
    KINDS,
    TERMINAL_STATES,
    normalize_state,
    parse_task_id,
    status_from_payload,
    task_store,
)


def _task_summary(
    *,
    task_id: str,
    kind: str,
    status: str,
    raw_status: Any,
    data: dict[str, Any],
    cancellable: bool,
) -> dict[str, Any]:
    result = None
    if status == "succeeded":
        result = data.get("result") if isinstance(data, dict) else None
    error = None
    if isinstance(data, dict):
        error = data.get("error") or data.get("error_message") or data.get("detail")
    payload = {
        "task_id": task_id,
        "kind": kind,
        "status": status,
        "raw_status": raw_status,
        "progress": data.get("progress") if isinstance(data, dict) else None,
        "cancellable": bool(cancellable and status not in TERMINAL_STATES),
        "result": result,
        "error": error,
        "upstream": data,
    }
    record = task_store.get(task_id)
    created_at = float(record.get("created_at")) if record else 0.0
    payload[TOOL_META_KEY] = {
        "poll_after_ms": poll_after_ms_for(created_at) if created_at else 5000,
        "task": {"task_id": task_id, "kind": kind, "status": status},
    }
    return payload


async def _fetch_status(ctx, kind: str, upstream_id: str) -> tuple[dict, str, Any]:
    spec = KINDS[kind]
    if not spec.status_path:
        raise McpError("TASK_NOT_CANCELLABLE", spec.note or "该任务没有独立状态端点")
    try:
        data = await ctx.fetch(
            "task.status",
            spec.service,
            spec.status_path.format(id=upstream_id),
            raw=False,
        )
    except McpError as exc:
        if exc.code == "NOT_FOUND":
            return {}, "not_found", "not_found"
        raise
    status, raw_status = status_from_payload(kind, data)
    return data if isinstance(data, dict) else {}, status, raw_status


def _ensure_owner(ctx, task_id: str) -> None:
    """Reject a task_id that belongs to another owner.

    The registry may legitimately miss a task (container restart, registry
    expiry); upstream services still filter by the authenticated identity, so a
    miss is allowed through and a known foreign owner is not.
    """
    record = task_store.get(task_id)
    if not record:
        return
    owner = str(record.get("owner") or "")
    if owner and owner != ctx.identity.owner:
        raise McpError("TASK_NOT_FOUND", "任务不存在或无权访问")


@register_tool(
    name="qm_task_status",
    description=(
        "查询并刷新统一任务状态。传入提交工具返回的 task_id；"
        "按 meta.poll_after_ms 轮询。成功时回填 result，失败时给出 error。"
        "任务不存在时返回 status=not_found，可用 qm_task_list 找回。"
    ),
    input_schema=build_input_schema(
        {"task_id": arg("任务 ID")}, required=["task_id"]
    ),
    scopes=["task.run"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_task_status(ctx, args):
    task_id = str(args.get("task_id") or "").strip()
    parsed = parse_task_id(task_id)
    if parsed is None:
        raise McpError("TASK_NOT_FOUND", "task_id 格式无效，可用 qm_task_list 找回")
    spec, upstream_id = parsed
    _ensure_owner(ctx, task_id)
    data, status, raw_status = await _fetch_status(ctx, spec.kind, upstream_id)
    task_store.update_status(task_id, status, raw_status)
    return _task_summary(
        task_id=task_id,
        kind=spec.kind,
        status=status,
        raw_status=raw_status,
        data=data,
        cancellable=spec.cancellable,
    )


async def _peek_status(ctx, spec, upstream_id: str, *, fallback: str) -> tuple[str, Any]:
    if not spec.status_path:
        return "unknown", None
    try:
        _data, status, raw_status = await _fetch_status(ctx, spec.kind, upstream_id)
    except McpError:
        return fallback, None
    return status, raw_status


@register_tool(
    name="qm_task_cancel",
    description=(
        "请求取消任务。传入提交工具返回的 task_id。"
        "cancelled=true 只表示上游已受理取消请求，不等于已停止："
        "用 qm_task_status 轮询到 cancelled 终态才算真正取消。"
        "已终态、不可取消或不存在的任务返回 cancelled=false 与原因。"
    ),
    input_schema=build_input_schema(
        {"task_id": arg("任务 ID")}, required=["task_id"]
    ),
    scopes=["task.run"],
    annotations={"readOnlyHint": False, "openWorldHint": False},
)
async def qm_task_cancel(ctx, args):
    task_id = str(args.get("task_id") or "").strip()
    parsed = parse_task_id(task_id)
    if parsed is None:
        raise McpError("TASK_NOT_FOUND", "task_id 格式无效，可用 qm_task_list 找回")
    spec, upstream_id = parsed
    _ensure_owner(ctx, task_id)

    if not spec.cancellable or not spec.cancel_path:
        status, raw_status = await _peek_status(
            ctx, spec, upstream_id, fallback="unknown"
        )
        return {
            "task_id": task_id,
            "kind": spec.kind,
            "cancelled": False,
            "status": status,
            "raw_status": raw_status,
            "reason": spec.note or "该任务不支持取消",
        }

    # Cancel of an already-terminal task is a silent no-op upstream; report the
    # truth instead of pretending the request stopped something.
    current, current_raw = await _peek_status(
        ctx, spec, upstream_id, fallback="unknown"
    )
    if current in TERMINAL_STATES:
        task_store.update_status(task_id, current, current_raw)
        return {
            "task_id": task_id,
            "kind": spec.kind,
            "cancelled": False,
            "status": current,
            "raw_status": current_raw,
            "reason": (
                "任务不存在或已过期"
                if current == "not_found"
                else "任务已处于终态，无需取消"
            ),
            "note": "cancelled=false 且 status 为终态时，不再发送取消请求。",
        }

    try:
        data = await ctx.fetch(
            "task.cancel",
            spec.service,
            spec.cancel_path.format(id=upstream_id),
            method="POST",
            raw=True,
        )
    except McpError as exc:
        if exc.code == "NOT_FOUND":
            return {
                "task_id": task_id,
                "kind": spec.kind,
                "cancelled": False,
                "status": "not_found",
                "reason": "任务不存在或已过期",
            }
        raise

    status, raw_status = await _peek_status(
        ctx, spec, upstream_id, fallback="cancelling"
    )
    task_store.update_status(task_id, status, raw_status)
    return {
        "task_id": task_id,
        "kind": spec.kind,
        "cancelled": True,
        "status": status,
        "raw_status": raw_status,
        "upstream": data,
        "note": "上游已受理取消请求；请继续轮询到 cancelled 或其他终态后再确认停止。",
    }


@register_tool(
    name="qm_task_list",
    description=(
        "列出当前用户最近通过 MCP 提交的任务（登记默认保留 7 天）。"
        "列表来自登记索引，状态可能滞后；拿到 task_id 后用 qm_task_status 刷新。"
    ),
    input_schema=build_input_schema(
        {
            "kind": arg(
                "任务类型",
                enum=[
                    "model_training",
                    "inference_batch",
                    "alpha_factor_mining",
                    "factor_job",
                    "qlib_backtest",
                ],
            ),
            "status": arg(
                "状态过滤",
                enum=["pending", "running", "succeeded", "failed", "cancelled", "not_found"],
            ),
            "limit": arg("返回条数", type="integer", minimum=1, maximum=100, default=20),
        }
    ),
    scopes=["task.run"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_task_list(ctx, args):
    kind = str(args.get("kind") or "").strip()
    status_filter = str(args.get("status") or "").strip()
    limit = to_int(args.get("limit"), 20, minimum=1, maximum=100)
    records = task_store.list(
        ctx.identity.owner, limit=limit, kind=kind, status=status_filter
    )
    items = [
        {
            "task_id": record.get("task_id"),
            "kind": str(record.get("kind") or ""),
            "status": normalize_state(record.get("status")),
            "raw_status": record.get("raw_status"),
            "upstream_id": record.get("upstream_id"),
            "created_at": record.get("created_at"),
            "updated_at": record.get("updated_at"),
        }
        for record in records
    ]
    return {
        "items": items,
        "total": len(items),
        "note": "列表来自本地登记索引，状态可能滞后；用 qm_task_status 刷新。",
    }
