"""OSS 内部因子作业执行端点（供 Celery worker 回调 engine 执行持久因子作业）。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from backend.services.engine.alpha_agent.factor_job_budget import get_budget
from backend.services.engine.alpha_agent.factor_jobs import AlphaFactorJobPersistence
from backend.shared.auth import get_internal_call_secret
from backend.shared.owner_scope import OwnerScope

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/internal/alpha-factor-jobs",
    tags=["Internal Alpha Factor Jobs"],
)

_jobs = AlphaFactorJobPersistence()


class InternalRunFactorJobRequest(BaseModel):
    job_id: str
    execution_generation: int
    dispatch_token: str | None = None


@router.post("/run")
async def run_claimed_factor_job(
    payload: InternalRunFactorJobRequest, request: Request
) -> dict[str, str]:
    secret = get_internal_call_secret()
    if not secret or request.headers.get("X-Internal-Call") != secret:
        raise HTTPException(status_code=403, detail="Forbidden")

    tenant_id = (request.headers.get("X-Tenant-Id") or "").strip()
    user_id = (request.headers.get("X-User-Id") or "").strip()
    owner = OwnerScope(tenant_id, user_id)

    job = await _jobs.get(
        payload.job_id, tenant_id=owner.tenant_id, user_id=owner.user_id
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Factor job not found")
    if job["status"] in {"completed", "failed", "cancelled"}:
        return {"job_id": payload.job_id, "status": str(job["status"])}

    generation = int(payload.execution_generation)
    kind = str(job["kind"])
    raw_snapshot = job.get("request_snapshot") or {}
    if isinstance(raw_snapshot, str):
        import json

        raw_snapshot = json.loads(raw_snapshot)
    req_snapshot = (
        raw_snapshot["request"]
        if isinstance(raw_snapshot, dict) and isinstance(raw_snapshot.get("request"), dict)
        else raw_snapshot
    )
    budget = get_budget()
    lifecycle: dict[str, Any] = {"cleanup_confirmed": True, "intent_recorded": False}
    loop = asyncio.get_running_loop()

    def _progress(snapshot: dict[str, Any]) -> None:
        try:
            asyncio.run_coroutine_threadsafe(
                _jobs.update_progress(
                    payload.job_id,
                    tenant_id=owner.tenant_id,
                    user_id=owner.user_id,
                    generation=generation,
                    progress=snapshot,
                ),
                loop,
            )
        except Exception:
            pass

    try:
        result = await _execute_by_kind(
            kind=kind,
            job_id=payload.job_id,
            req_snapshot=req_snapshot,
            owner=owner,
            generation=generation,
            budget=budget,
            lifecycle=lifecycle,
            progress=_progress,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception(
            "[factor-job] execution failed job_id=%s kind=%s", payload.job_id, kind
        )
        await _jobs.finish(
            payload.job_id,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            generation=generation,
            error_code=type(exc).__name__[:128],
            error_message=str(exc)[:1800] or type(exc).__name__,
        )
        return {"job_id": payload.job_id, "status": "failed"}

    await _jobs.finish(
        payload.job_id,
        tenant_id=owner.tenant_id,
        user_id=owner.user_id,
        generation=generation,
        result=result,
    )
    return {"job_id": payload.job_id, "status": "completed"}


async def _execute_by_kind(
    *,
    kind: str,
    job_id: str,
    req_snapshot: dict[str, Any],
    owner: OwnerScope,
    generation: int,
    budget,
    lifecycle: dict[str, Any],
    progress,
) -> dict[str, Any]:
    if kind in {"backtest", "validate"}:
        from backend.services.engine.alpha_agent.factor_job_executor import (
            execute_factor_backtest,
        )

        return await asyncio.to_thread(
            execute_factor_backtest,
            req_snapshot,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            lease=None,
            budget=budget,
            lifecycle=lifecycle,
            progress=progress,
        )
    if kind == "materialize":
        from backend.services.engine.alpha_agent.factor_job_executor import (
            execute_factor_materialization,
        )

        return await asyncio.to_thread(
            execute_factor_materialization,
            req_snapshot,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            lease=None,
            budget=budget,
            lifecycle=lifecycle,
            progress=progress,
        )
    if kind in {"batch_backtest", "batch_validate"}:
        from backend.services.engine.alpha_agent.factor_job_executor import (
            execute_factor_batch,
        )

        return await asyncio.to_thread(
            execute_factor_batch,
            req_snapshot,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            lease=None,
            budget=budget,
            lifecycle=lifecycle,
            progress=progress,
        )
    if kind == "combo":
        from backend.services.engine.alpha_agent.factor_job_executor import (
            execute_factor_combo,
        )

        return await asyncio.to_thread(
            execute_factor_combo,
            req_snapshot,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            lease=None,
            budget=budget,
            lifecycle=lifecycle,
            progress=progress,
        )
    if kind == "factor_recovery":
        from backend.services.engine.alpha_agent.factor_recovery import (
            execute_factor_recovery,
        )

        return await execute_factor_recovery(
            req_snapshot,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            job_id=job_id,
            lease=None,
            budget=budget,
            lifecycle=lifecycle,
            progress=progress,
        )
    if kind == "doc_organize":
        from backend.services.engine.alpha_agent.doc_organizer import (
            execute_doc_organize,
        )

        return await execute_doc_organize(
            req_snapshot,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            job_id=job_id,
            lease=None,
            budget=budget,
            lifecycle=lifecycle,
            progress=progress,
        )
    raise ValueError(f"Unsupported factor job kind: {kind}")
