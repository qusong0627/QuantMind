from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.services.trade_shared.deps import AuthContext, get_auth_context
from backend.services.live_trading.services.manual_execution_service import manual_execution_service
from backend.services.live_trading.services.smart_decision_persistence import (
    smart_decision_persistence,
)
from backend.shared.auth import decode_jwt_token

router = APIRouter(prefix="/manual-executions", tags=["Manual Executions"])


class ManualExecutionCreateRequest(BaseModel):
    model_id: str = Field(..., description="模型 ID")
    run_id: str = Field(..., description="推理批次 run_id")
    strategy_id: str = Field(..., description="策略 ID")
    trading_mode: str = Field("SIMULATION", description="REAL / SHADOW / SIMULATION，手动任务实盘与模拟盘均可执行")
    preview_hash: str | None = Field(None, description="调仓预案摘要哈希")
    target_exposure: float | None = Field(None, ge=0, le=1, description="目标仓位（0-1）；传入后买入委托按目标仓位自动缩仓，需与预览时一致")
    note: str | None = Field(None, description="备注")
    idempotency_key: str | None = Field(None, max_length=200, description="幂等键：同键且未失败的任务直接复用，不重复创建")


class ManualExecutionPreviewRequest(BaseModel):
    model_id: str = Field(..., description="模型 ID")
    run_id: str = Field(..., description="推理批次 run_id")
    strategy_id: str = Field(..., description="策略 ID")
    trading_mode: str = Field("SIMULATION", description="REAL / SHADOW / SIMULATION，手动任务实盘与模拟盘均可执行")
    target_exposure: float | None = Field(None, ge=0, le=1, description="目标仓位（0-1）；传入后买入委托按目标仓位自动缩仓")
    note: str | None = Field(None, description="备注")


async def _sse_auth(
    token: Optional[str] = Query(None, description="EventSource 无法设置请求头，令牌通过查询参数传入"),
    authorization: Optional[str] = Header(None),
) -> AuthContext:
    raw = token
    if not raw and authorization and authorization.lower().startswith("bearer "):
        raw = authorization[7:].strip()
    if not raw:
        raise HTTPException(status_code=401, detail="缺少访问令牌")
    try:
        payload = decode_jwt_token(raw)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=401, detail="令牌无效或已过期") from exc
    sub = str(payload.get("sub") or payload.get("user_id") or "").strip()
    if not sub:
        raise HTTPException(status_code=401, detail="Token payload missing subject (sub)")
    tenant_id = str(payload.get("tenant_id") or "default").strip()
    roles = payload.get("roles", ["user"])
    admin = bool(payload.get("is_admin", "admin" in roles))
    try:
        from backend.shared.admin_identity import is_admin_user_id, normalize_admin_user_id

        if is_admin_user_id(sub):
            sub = normalize_admin_user_id(sub)
    except Exception:  # noqa: BLE001
        pass
    return AuthContext(user_id=sub, tenant_id=tenant_id, raw_sub=sub, roles=roles, is_admin=admin)


@router.post("/preview")
async def preview_manual_execution(
    payload: ManualExecutionPreviewRequest,
    auth: AuthContext = Depends(get_auth_context),
):
    return await manual_execution_service.build_execution_preview(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        model_id=payload.model_id,
        run_id=payload.run_id,
        strategy_id=payload.strategy_id,
        trading_mode=payload.trading_mode,
        target_exposure=payload.target_exposure,
        note=payload.note,
    )


@router.post("")
async def create_manual_execution(
    payload: ManualExecutionCreateRequest,
    auth: AuthContext = Depends(get_auth_context),
):
    result = await manual_execution_service.create_manual_task(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        model_id=payload.model_id,
        run_id=payload.run_id,
        strategy_id=payload.strategy_id,
        trading_mode=payload.trading_mode,
        preview_hash=payload.preview_hash,
        target_exposure=payload.target_exposure,
        note=payload.note,
        idempotency_key=payload.idempotency_key,
    )
    return {"status": "success", **result}


@router.get("")
async def list_manual_executions(
    limit: int = Query(20, ge=1, le=100),
    task_type: str | None = Query(None),
    task_source: str | None = Query(None),
    active_runtime_id: str | None = Query(None),
    auth: AuthContext = Depends(get_auth_context),
):
    return await manual_execution_service.list_tasks(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        limit=limit,
        task_type=task_type,
        task_source=task_source,
        active_runtime_id=active_runtime_id,
    )


@router.delete("")
async def clear_manual_executions(
    auth: AuthContext = Depends(get_auth_context),
):
    """清除手动执行历史记录。"""
    return await manual_execution_service.clear_history(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
    )


@router.get("/stream")
async def stream_manual_execution_updates(
    request: Request,
    auth: AuthContext = Depends(_sse_auth),
):
    """决策中心实时事件流（SSE）：日志 / 任务 / 告警任一版本变化即推送。"""

    async def event_generator():
        last_sig = ""
        loop = asyncio.get_event_loop()
        last_ping = loop.time()
        while True:
            if await request.is_disconnected():
                break
            versions = None
            try:
                versions = await smart_decision_persistence.stream_versions(
                    tenant_id=auth.tenant_id, user_id=auth.user_id
                )
            except Exception:  # noqa: BLE001
                versions = None
            now_ts = loop.time()
            if versions is not None:
                sig = f"{versions.get('journal')}:{versions.get('tasks')}:{versions.get('alerts')}"
                if sig != last_sig:
                    last_sig = sig
                    yield f"event: update\ndata: {json.dumps(versions)}\n\n"
                    last_ping = now_ts
                elif now_ts - last_ping >= 15:
                    yield ": ping\n\n"
                    last_ping = now_ts
            await asyncio.sleep(1.5)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{task_id}")
async def get_manual_execution(
    task_id: str,
    auth: AuthContext = Depends(get_auth_context),
):
    task = await manual_execution_service.get_task(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        task_id=task_id,
    )
    if not task:
        raise HTTPException(status_code=404, detail="手动执行任务不存在")
    return task


@router.get("/{task_id}/logs")
async def get_manual_execution_logs(
    task_id: str,
    after_id: str = Query("0-0"),
    limit: int = Query(200, ge=1, le=500),
    auth: AuthContext = Depends(get_auth_context),
):
    return await manual_execution_service.get_logs(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        task_id=task_id,
        after_id=after_id,
        limit=limit,
    )
