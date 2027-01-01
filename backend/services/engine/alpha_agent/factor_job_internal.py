"""OSS 内部因子作业执行端点（供 Celery worker 回调 engine 执行持久因子作业）。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from backend.services.engine.alpha_agent.factor_job_budget import POOL, get_budget
from backend.services.engine.alpha_agent.factor_jobs import AlphaFactorJobPersistence
from backend.shared.auth import get_internal_call_secret
from backend.shared.owner_scope import OwnerScope
from backend.shared.process_witness import capture_process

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
        payload.job_id,
        tenant_id=owner.tenant_id,
        user_id=owner.user_id,
        consistent=True,
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Factor job not found")
    if job["status"] in {"completed", "failed", "cancelled"}:
        return {"job_id": payload.job_id, "status": str(job["status"])}

    generation = int(payload.execution_generation)
    if job["execution_generation"] != generation:
        raise HTTPException(status_code=409, detail="Factor job generation changed")
    if job["status"] == "stopping":
        return {"job_id": payload.job_id, "status": "stopping"}
    if job["status"] != "running" or not payload.dispatch_token:
        raise HTTPException(status_code=409, detail="Factor job dispatch is not active")
    kind = str(job["kind"])
    raw_snapshot = job.get("request_snapshot") or {}
    if isinstance(raw_snapshot, str):
        import json

        raw_snapshot = json.loads(raw_snapshot)
    req_snapshot = (
        raw_snapshot["request"]
        if isinstance(raw_snapshot, dict)
        and isinstance(raw_snapshot.get("request"), dict)
        else raw_snapshot
    )
    budget = get_budget()
    lease = await asyncio.to_thread(
        budget.store.get_lease,
        POOL,
        payload.job_id,
        owner.tenant_id,
        owner.user_id,
        expected_dispatch_token=payload.dispatch_token,
    )
    if lease is None:
        raise HTTPException(status_code=409, detail="Factor job lease is unavailable")
    claim = await asyncio.to_thread(
        budget.store.claim_engine_execution,
        POOL,
        lease,
        dispatch_token=payload.dispatch_token,
        engine_process=capture_process(),
        execution_generation=generation,
    )
    if claim == "existing_same":
        return {"job_id": payload.job_id, "status": "running"}
    if claim == "stop_requested":
        return {"job_id": payload.job_id, "status": "stopping"}
    if claim != "claimed":
        raise HTTPException(
            status_code=409, detail="Factor job execution is not claimable"
        )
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

    result = None
    error: Exception | None = None
    try:
        result = await _execute_by_kind(
            kind=kind,
            job_id=payload.job_id,
            req_snapshot=req_snapshot,
            owner=owner,
            generation=generation,
            lease=lease,
            budget=budget,
            lifecycle=lifecycle,
            progress=_progress,
        )
    except Exception as exc:  # noqa: BLE001
        error = exc
        logger.exception(
            "[factor-job] execution failed job_id=%s kind=%s", payload.job_id, kind
        )

    await asyncio.to_thread(
        budget.store.mark_engine_request_finished,
        POOL,
        lease,
        dispatch_token=payload.dispatch_token,
        request_id=payload.dispatch_token,
        execution_generation=generation,
    )
    current = await _jobs.get(
        payload.job_id,
        tenant_id=owner.tenant_id,
        user_id=owner.user_id,
        consistent=True,
    )
    if current and current["status"] == "stopping":
        if lifecycle["cleanup_confirmed"] and await _jobs.confirm_cancelled(
            payload.job_id,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            generation=generation,
        ):
            return {"job_id": payload.job_id, "status": "cancelled"}
        return {"job_id": payload.job_id, "status": "stopping"}
    status = "completed" if error is None else "failed"
    outcome = (
        {"result": result}
        if error is None
        else {
            "error_code": type(error).__name__[:128],
            "error_message": str(error)[:1800] or type(error).__name__,
        }
    )
    finished = await _jobs.finish(
        payload.job_id,
        tenant_id=owner.tenant_id,
        user_id=owner.user_id,
        generation=generation,
        **outcome,
    )
    return {"job_id": payload.job_id, "status": status if finished else "running"}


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
    lease=None,
) -> dict[str, Any]:
    if kind in {"backtest", "validate"}:
        from backend.services.engine.alpha_agent.factor_job_executor import (
            execute_factor_backtest,
            execute_factor_batch,
        )

        execute = (
            execute_factor_batch
            if "factor_items" in req_snapshot
            else execute_factor_backtest
        )
        return await asyncio.to_thread(
            execute,
            req_snapshot,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            lease=lease,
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
            lease=lease,
            budget=budget,
            lifecycle=lifecycle,
            progress=progress,
        )
    if kind == "compose":
        from backend.services.engine.alpha_agent.factor_job_executor import (
            execute_factor_combo,
        )

        return await asyncio.to_thread(
            execute_factor_combo,
            req_snapshot,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            progress=progress,
        )
    job_args = {
        "owner": owner,
        "job_id": job_id,
        "generation": generation,
        "jobs": _jobs,
    }
    if kind in {"recovery", "pool_research"}:
        from backend.services.engine.alpha_agent.factor_recovery import execute_recovery
        from backend.services.engine.alpha_agent.pool_research import (
            execute_pool_research,
        )

        execute = execute_recovery if kind == "recovery" else execute_pool_research
        return await execute(
            req_snapshot,
            **job_args,
            lease=lease,
            budget=budget,
            lifecycle=lifecycle,
            thread_progress=progress,
        )
    if kind == "cleanup":
        from backend.services.engine.alpha_agent.artifact_cleanup import execute_cleanup
        from backend.services.engine.alpha_agent.launcher import get_launcher

        return await execute_cleanup(
            req_snapshot,
            root=Path(get_launcher()._log_dir),
            **job_args,
            lifecycle=lifecycle,
        )
    if kind in {"purge", "purge_task"}:
        from backend.services.engine.alpha_agent.owner_purge import execute_owner_purge

        return await execute_owner_purge(req_snapshot, **job_args)
    if kind in {"doc_parse", "doc_organize"}:
        from backend.services.engine.alpha_agent.doc_organizer import (
            execute_document_organization,
        )
        from backend.services.engine.alpha_agent.doc_parser import (
            execute_document_parse,
        )

        async def update_progress(snapshot: dict[str, Any]) -> None:
            await _jobs.update_progress(
                job_id,
                tenant_id=owner.tenant_id,
                user_id=owner.user_id,
                generation=generation,
                progress=snapshot,
            )

        async def is_cancelled() -> bool:
            job = await _jobs.get(
                job_id,
                tenant_id=owner.tenant_id,
                user_id=owner.user_id,
                consistent=True,
            )
            return (
                job is None
                or job["execution_generation"] != generation
                or job["status"] != "running"
            )

        execute = (
            execute_document_parse
            if kind == "doc_parse"
            else execute_document_organization
        )
        return await execute(
            req_snapshot,
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            job_id=job_id,
            lifecycle=lifecycle,
            progress=update_progress,
            is_cancelled=is_cancelled,
        )
    raise ValueError(f"Unsupported factor job kind: {kind}")
