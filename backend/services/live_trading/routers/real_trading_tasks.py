"""模拟实盘多任务 API。"""

from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.live_trading.routers.real_trading_lifecycle import (
    _default_execution_config,
    _default_live_trade_config,
    _normalize_execution_config,
    _normalize_identity,
    _normalize_live_trade_config,
    _resolve_strategy_detail,
)
from backend.services.simulation.services.live_task_service import (
    SimulationLiveTaskService,
)
from backend.services.trade_shared.deps import (
    AuthContext,
    get_auth_context,
    get_db,
    get_redis,
)
from backend.services.trade_shared.redis_client import RedisClient
from backend.shared.simulation_task_ids import LEGACY_TASK_ID, is_legacy_task

router = APIRouter()


@router.get("/tasks")
async def list_live_tasks(
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db: AsyncSession = Depends(get_db),
):
    user_id, tenant_id = _normalize_identity(auth, user_id=None, tenant_id=None)
    svc = SimulationLiveTaskService(redis, db)
    tasks = await svc.list_tasks(tenant_id, user_id)
    return {"tasks": tasks, "max_tasks": 10}


@router.get("/tasks/{task_id}/status")
async def get_live_task_status(
    task_id: str,
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db: AsyncSession = Depends(get_db),
):
    user_id, tenant_id = _normalize_identity(auth, user_id=None, tenant_id=None)
    svc = SimulationLiveTaskService(redis, db)
    payload = await svc.get_task(tenant_id, user_id, task_id)
    if not payload:
        raise HTTPException(status_code=404, detail="任务不存在")
    return payload


@router.post("/tasks/start")
async def start_live_task(
    strategy_id: str = Form(...),
    model_id: str | None = Form(None),
    initial_capital: float = Form(1_000_000),
    task_name: str | None = Form(None),
    execution_config: str | None = Form(None),
    live_trade_config: str | None = Form(None),
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db: AsyncSession = Depends(get_db),
):
    user_id, tenant_id = _normalize_identity(auth, user_id=None, tenant_id=None)
    detail = await _resolve_strategy_detail(strategy_id=strategy_id, user_id=user_id)
    exec_config = _normalize_execution_config(
        json.loads(execution_config) if execution_config else {},
        detail.get("execution_config") or _default_execution_config(),
    )
    live_config = _normalize_live_trade_config(
        json.loads(live_trade_config) if live_trade_config else {},
        detail.get("live_trade_config") or _default_live_trade_config(),
    )

    resolved_model_id = str(model_id or "").strip() or None
    if not resolved_model_id:
        from backend.services.live_trading.services.manual_execution_service import (
            manual_execution_service,
        )

        status = await manual_execution_service.get_default_model_hosted_status(
            tenant_id=tenant_id, user_id=user_id
        )
        resolved_model_id = (
            str(status.get("latest_default_model_id") or "").strip() or None
        )

    from backend.services.live_trading.services.signal_readiness_service import (
        signal_readiness_service,
    )

    readiness = await signal_readiness_service.evaluate(
        db,
        redis_client=redis.client,
        tenant_id=tenant_id,
        user_id=user_id,
        mode="SIMULATION",
        model_id=resolved_model_id,
    )
    permission = str((readiness or {}).get("trading_permission") or "observe_only")

    svc = SimulationLiveTaskService(redis, db)
    try:
        payload = await svc.start_task(
            tenant_id=tenant_id,
            user_id=user_id,
            strategy_id=str(strategy_id),
            strategy_name=str(detail.get("strategy_name") or strategy_id),
            model_id=resolved_model_id,
            live_trade_config=live_config,
            execution_config=exec_config,
            initial_capital=float(initial_capital or 1_000_000),
            trading_permission=permission,
            signal_readiness=readiness if isinstance(readiness, dict) else None,
            task_name=str(task_name or "").strip()[:64] or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "success", "task": payload}


@router.post("/tasks/{task_id}/stop")
async def stop_live_task(
    task_id: str,
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db: AsyncSession = Depends(get_db),
):
    user_id, tenant_id = _normalize_identity(auth, user_id=None, tenant_id=None)
    if is_legacy_task(task_id):
        from backend.services.live_trading.routers.real_trading_lifecycle import (
            stop_trading,
        )

        return await stop_trading(
            user_id=user_id,
            tenant_id=tenant_id,
            auth=auth,
            redis=redis,
            db=db,
        )
    svc = SimulationLiveTaskService(redis, db)
    result = await svc.stop_task(tenant_id, user_id, task_id)
    return {"status": "success", **result}


@router.post("/tasks/{task_id}/remove")
async def remove_live_task(
    task_id: str,
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db: AsyncSession = Depends(get_db),
):
    user_id, tenant_id = _normalize_identity(auth, user_id=None, tenant_id=None)
    if is_legacy_task(task_id):
        from backend.services.live_trading.routers.real_trading_lifecycle import (
            stop_trading,
        )

        return await stop_trading(
            user_id=user_id,
            tenant_id=tenant_id,
            auth=auth,
            redis=redis,
            db=db,
        )
    svc = SimulationLiveTaskService(redis, db)
    result = await svc.remove_task(tenant_id, user_id, task_id)
    return {"status": "success", **result}


@router.get("/tasks/{task_id}/performance")
async def get_live_task_performance(
    task_id: str,
    days: int = Query(default=365, ge=1, le=3650),
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db: AsyncSession = Depends(get_db),
):
    user_id, tenant_id = _normalize_identity(auth, user_id=None, tenant_id=None)
    from backend.services.simulation.services.task_performance_service import (
        build_task_performance,
    )

    try:
        data = await build_task_performance(
            redis=redis,
            db=db,
            tenant_id=tenant_id,
            user_id=user_id,
            task_id=task_id,
            days=max(1, min(int(days or 365), 3650)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return data
