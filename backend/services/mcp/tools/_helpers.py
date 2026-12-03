"""Shared helpers for task-submitting tools."""

import time
from typing import Any

from ..config import config
from ..errors import McpError
from ..registry import TOOL_META_KEY
from ..task import build_task_id, task_store


def ensure_capacity(ctx) -> None:
    limit = config.max_task_concurrency
    if limit <= 0:
        return
    active = task_store.active_count(ctx.identity.owner)
    if active >= limit:
        raise McpError(
            "CONCURRENCY_LIMITED",
            f"进行中的 MCP 任务已达上限（{active}/{limit}），请等待任务完成",
            details={"active": active, "limit": limit},
        )


def register_task(
    ctx,
    *,
    kind: str,
    upstream_id: str,
    tool: str,
    status: str = "pending",
) -> str:
    task_id = build_task_id(kind, upstream_id)
    now = time.time()
    task_store.save(
        {
            "task_id": task_id,
            "kind": kind,
            "owner": ctx.identity.owner,
            "tenant_id": ctx.identity.tenant_id,
            "user_id": ctx.identity.user_id,
            "upstream_id": str(upstream_id),
            "tool": tool,
            "status": status,
            "raw_status": status,
            "created_at": now,
            "updated_at": now,
        }
    )
    return task_id


def task_meta(
    task_id: str,
    kind: str,
    status: str = "pending",
    *,
    poll_after_ms: int | None = None,
) -> dict[str, Any]:
    return {
        TOOL_META_KEY: {
            "poll_after_ms": poll_after_ms or config.poll_after_ms_fast,
            "task": {"task_id": task_id, "kind": kind, "status": status},
        }
    }


def submitted(
    ctx,
    *,
    kind: str,
    upstream_id: str,
    tool: str,
    data: dict[str, Any],
    status: str = "pending",
) -> dict[str, Any]:
    task_id = register_task(
        ctx, kind=kind, upstream_id=upstream_id, tool=tool, status=status
    )
    payload: dict[str, Any] = {
        "task_id": task_id,
        "kind": kind,
        "status": status,
        "upstream_id": str(upstream_id),
        **(data or {}),
    }
    payload.update(task_meta(task_id, kind, status))
    return payload


def first_str(data: Any, *keys: str) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = data.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value)
    return None


def to_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))
