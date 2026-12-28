"""Pandas 回测沙箱内部派发端点（celery-worker-backtest -> engine）。

依据 resource_gateway.py 的架构约束（workers never gain the socket），
Celery Worker 不挂载 /var/run/docker.sock；所有 Pandas 策略沙箱容器
统一通过本内部端点在 engine 进程中拉起执行。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import threading
import time
from secrets import compare_digest
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.services.engine.auth_context import get_authenticated_identity
from backend.services.engine.strategy_lab.runner.container_runner import run_container
from backend.shared.auth import get_internal_call_secret
from backend.shared.resource_lease import ExecutionLease

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/internal/backtest", tags=["Internal-Backtest"])

_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_JOB_TTL_SECONDS = 3600.0


class RunPandasContainerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payload: dict[str, Any]
    timeout_sec: int = Field(default=900, ge=1, le=7200)
    lease_task_id: str | None = None
    lease_token: str | None = None
    lease_epoch: str | None = None
    lease_pool: str | None = None


def _verify_internal_identity(request: Request) -> tuple[str, str]:
    secret = get_internal_call_secret()
    supplied = request.headers.get("X-Internal-Call", "")
    if not secret or not compare_digest(supplied, secret):
        raise HTTPException(status_code=403, detail="需要内部调用凭据（X-Internal-Call）")
    return get_authenticated_identity(request)


def _prune_expired_jobs(now: float) -> None:
    expired = [
        job_id
        for job_id, entry in _JOBS.items()
        if now - float(entry.get("updated_at", now)) > _JOB_TTL_SECONDS
    ]
    for job_id in expired:
        _JOBS.pop(job_id, None)


def _resolve_real_budget(pool: str) -> Any:
    if pool == "backtest":
        from backend.services.engine.qlib_app.resource_budget import get_budget

        return get_budget()
    if pool == "simulation":
        from backend.services.engine.routers.ai_ide.resource_budget import (
            get_simulation_budget,
        )

        return get_simulation_budget()
    if pool == "user_code":
        from backend.services.engine.routers.ai_ide.resource_budget import get_budget

        return get_budget()
    raise HTTPException(status_code=400, detail=f"不支持的资源池: {pool}")


def _build_lease_proxy(
    req: RunPandasContainerRequest,
    *,
    tenant_id: str,
    user_id: str,
) -> tuple[ExecutionLease | None, Any]:
    if req.lease_task_id and req.lease_token:
        if not req.lease_epoch:
            raise HTTPException(status_code=400, detail="缺少租约代际 lease_epoch")
        pool = req.lease_pool or "user_code"
        budget = _resolve_real_budget(pool)
        lease = ExecutionLease(
            task_id=req.lease_task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            token=req.lease_token,
            epoch=req.lease_epoch,
        )
        return lease, budget
    return None, None


async def _execute_container_job(
    job_id: str,
    payload: dict[str, Any],
    timeout_sec: int,
    lease: ExecutionLease | None,
    budget: Any,
) -> None:
    try:
        exit_code, outputs, logs = await asyncio.to_thread(
            run_container,
            payload,
            timeout_sec,
            lease=lease,
            budget=budget,
        )
        encoded_outputs = {
            name: base64.b64encode(raw).decode("ascii")
            for name, raw in (outputs or {}).items()
        }
        with _JOBS_LOCK:
            entry = _JOBS.get(job_id)
            if entry is not None:
                entry.update(
                    {
                        "status": "completed",
                        "exit_code": int(exit_code),
                        "outputs": encoded_outputs,
                        "logs": str(logs or ""),
                        "error": None,
                        "updated_at": time.monotonic(),
                    }
                )
    except Exception as exc:
        logger.error("[%s] Pandas 回测容器内部执行失败: %s", job_id, exc, exc_info=exc)
        with _JOBS_LOCK:
            entry = _JOBS.get(job_id)
            if entry is not None:
                entry.update(
                    {
                        "status": "failed",
                        "error": str(exc),
                        "updated_at": time.monotonic(),
                    }
                )


def _log_orphan_failure(job_id: str, task: asyncio.Task[None]) -> None:
    if task.cancelled():
        logger.error("[%s] Pandas 内部容器任务被取消", job_id)
        return
    exc = task.exception()
    if exc is not None:
        logger.error("[%s] Pandas 内部容器任务异常退出: %s", job_id, exc, exc_info=exc)


@router.post("/pandas/jobs", status_code=202)
async def submit_pandas_container_job(
    req: RunPandasContainerRequest,
    request: Request,
) -> dict[str, Any]:
    """异步提交 Pandas 回测沙箱容器任务，立即返回 job_id 供 Worker 轮询。"""
    user_id, tenant_id = _verify_internal_identity(request)
    payload = dict(req.payload)
    payload["tenant_id"] = tenant_id
    payload["user_id"] = user_id

    job_id = f"pdjob_{uuid4().hex}"
    now = time.monotonic()
    with _JOBS_LOCK:
        _prune_expired_jobs(now)
        _JOBS[job_id] = {
            "job_id": job_id,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "status": "running",
            "updated_at": now,
        }

    lease, budget = _build_lease_proxy(req, tenant_id=tenant_id, user_id=user_id)
    task = asyncio.create_task(
        _execute_container_job(job_id, payload, req.timeout_sec, lease, budget)
    )
    task.add_done_callback(lambda done: _log_orphan_failure(job_id, done))
    return {"job_id": job_id, "status": "running"}


@router.get("/pandas/jobs/{job_id}")
async def get_pandas_container_job(
    job_id: str,
    request: Request,
) -> dict[str, Any]:
    """查询 Pandas 回测沙箱容器任务状态，终态返回完整输出并清理缓存。"""
    user_id, tenant_id = _verify_internal_identity(request)
    with _JOBS_LOCK:
        entry = _JOBS.get(job_id)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"容器任务不存在或已过期: {job_id}")
        if entry.get("tenant_id") != tenant_id or entry.get("user_id") != user_id:
            raise HTTPException(status_code=403, detail="无权访问其他用户的容器任务")
        status = entry.get("status")
        if status in {"completed", "failed"}:
            return dict(_JOBS.pop(job_id))
        return {"job_id": job_id, "status": status}
