"""Delegate Pandas backtest sandbox execution to engine without granting workers Docker access."""

from __future__ import annotations

import asyncio
import base64
import os
import time
from typing import Any

import httpx

from backend.shared.auth import get_internal_call_secret


def should_dispatch_pandas_to_engine() -> bool:
    """无本地 Docker socket 的 Worker 进程将沙箱起容器步骤派发至 engine。"""
    service_mode = (os.getenv("SERVICE_MODE") or "").strip().lower()
    if service_mode in {"engine", "all"}:
        return False
    from backend.services.engine.strategy_lab.runner.container_runner import (
        _has_docker_socket,
    )

    if _has_docker_socket():
        return False
    return bool(os.getenv("ENGINE_SERVICE_URL") or get_internal_call_secret())


async def dispatch_pandas_container_via_engine(
    payload: dict[str, Any],
    timeout_sec: int,
    *,
    lease: Any = None,
    budget: Any = None,
) -> tuple[int, dict[str, bytes], str]:
    """向 engine 内部端点提交并轮询 Pandas 回测沙箱容器任务。"""
    secret = get_internal_call_secret()
    if not secret:
        raise RuntimeError("Pandas backtest dispatch requires INTERNAL_CALL_SECRET")
    base_url = os.getenv("ENGINE_SERVICE_URL", "http://quantmind:8001").rstrip("/")
    headers = {
        "X-Internal-Call": secret,
        "X-Tenant-Id": str(payload.get("tenant_id") or "default"),
        "X-User-Id": str(payload.get("user_id") or ""),
    }
    body: dict[str, Any] = {
        "payload": payload,
        "timeout_sec": int(timeout_sec),
    }
    if lease is not None:
        body["lease_task_id"] = getattr(lease, "task_id", None)
        body["lease_token"] = getattr(lease, "token", None)
        body["lease_epoch"] = getattr(lease, "epoch", None)
    if budget is not None:
        body["lease_pool"] = getattr(budget, "pool", None)

    deadline = time.monotonic() + float(timeout_sec) + 60.0
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0), trust_env=False
    ) as client:
        resp = await client.post(
            f"{base_url}/api/v1/internal/backtest/pandas/jobs",
            headers=headers,
            json=body,
        )
        if resp.is_error:
            raise RuntimeError(
                f"engine Pandas 沙箱派发失败（HTTP {resp.status_code}）：{resp.text[:500]}"
            )
        job_id = resp.json()["job_id"]
        while True:
            if time.monotonic() > deadline:
                raise RuntimeError(f"engine Pandas 沙箱轮询超时: {job_id}")
            await asyncio.sleep(0.5)
            poll = await client.get(
                f"{base_url}/api/v1/internal/backtest/pandas/jobs/{job_id}",
                headers=headers,
            )
            if poll.is_error:
                raise RuntimeError(
                    f"engine Pandas 沙箱状态查询失败（HTTP {poll.status_code}）：{poll.text[:500]}"
                )
            data = poll.json()
            status = data.get("status")
            if status == "completed":
                raw_outputs = {
                    k: base64.b64decode(v, validate=True)
                    for k, v in (data.get("outputs") or {}).items()
                }
                return int(data["exit_code"]), raw_outputs, str(data.get("logs") or "")
            if status == "failed":
                raise RuntimeError(str(data.get("error") or "engine Pandas 沙箱执行失败"))
