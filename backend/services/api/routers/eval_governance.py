"""评估治理 API（P2-3）：风险分级 / 独立验证 / 审批 / 年审 / 急停。

写操作全部要求管理员；读操作按租户隔离。评分卡动作由 ``save_eval_score`` 统一
计算，本路由只维护治理状态（风险级/审批/年审/急停），不直接改交易参数。
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.services.api.user_app.middleware.auth import get_current_user, require_admin
from backend.shared.eval_governance_store import (
    GovernanceError,
    get_object,
    list_events,
    list_objects,
    set_kill_switch,
    transition,
    upsert_object,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/eval/governance", tags=["EvalGovernance"])

OBJECT_TYPES = (
    "factor",
    "model",
    "strategy",
    "account",
    "live_account",
    "daily_selection",
    "strategy_health",
)


class TierPayload(BaseModel):
    risk_tier: Literal["T1", "T2", "T3"] | None = None
    owner: str | None = Field(default=None, max_length=128)
    validator: str | None = Field(default=None, max_length=128)
    next_review_at: str | None = None
    note: str | None = Field(default=None, max_length=1000)


class TransitionPayload(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)
    approvals: list[str] = Field(default_factory=list)


class KillSwitchPayload(BaseModel):
    enabled: bool
    reason: str | None = Field(default=None, max_length=1000)
    approvals: list[str] = Field(default_factory=list)


class OverridePayload(BaseModel):
    reason: str = Field(min_length=2, max_length=1000)


def _check_type(object_type: str) -> str:
    if object_type not in OBJECT_TYPES:
        raise HTTPException(status_code=400, detail=f"非法 object_type: {object_type}")
    return object_type


def _tenant(user: dict) -> str:
    return str(user.get("tenant_id") or "default")


def _actor(user: dict) -> str:
    return str(user.get("user_id") or user.get("username") or "admin")


@router.get("")
async def list_governance_objects(
    object_type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    if object_type:
        _check_type(object_type)
    try:
        items = await list_objects(
            tenant_id=_tenant(current_user),
            object_type=object_type,
            status=status,
            limit=limit,
        )
    except Exception as exc:  # noqa: BLE001 — 表未建/DB 抖动 → 503 且带原因
        raise HTTPException(
            status_code=503, detail=f"治理表不可用（迁移未执行或 DB 异常）：{exc}"
        ) from exc
    return {"items": items, "total": len(items)}


@router.get("/{object_type}/{object_id}")
async def get_governance_object(
    object_type: str,
    object_id: str,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    _check_type(object_type)
    try:
        item = await get_object(object_type, object_id, tenant_id=_tenant(current_user))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=503, detail=f"治理表不可用（迁移未执行或 DB 异常）：{exc}"
        ) from exc
    if item is None:
        raise HTTPException(status_code=404, detail="治理对象不存在")
    return item


@router.put("/{object_type}/{object_id}")
async def upsert_governance_object(
    object_type: str,
    object_id: str,
    payload: TierPayload,
    admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    _check_type(object_type)
    try:
        return await upsert_object(
            object_type=object_type,
            object_id=object_id,
            tenant_id=_tenant(admin),
            risk_tier=payload.risk_tier,
            owner=payload.owner,
            validator=payload.validator,
            next_review_at=payload.next_review_at,
            note=payload.note,
            actor=_actor(admin),
        )
    except GovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _transition(
    object_type: str,
    object_id: str,
    to_status: str,
    payload: TransitionPayload,
    admin: dict,
) -> dict[str, Any]:
    _check_type(object_type)
    try:
        return await transition(
            object_type=object_type,
            object_id=object_id,
            to_status=to_status,
            actor=_actor(admin),
            tenant_id=_tenant(admin),
            reason=payload.reason,
            approvals=payload.approvals,
        )
    except GovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/{object_type}/{object_id}/validate")
async def validate_object(
    object_type: str,
    object_id: str,
    payload: TransitionPayload,
    admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    return await _transition(object_type, object_id, "validated", payload, admin)


@router.post("/{object_type}/{object_id}/approve")
async def approve_object(
    object_type: str,
    object_id: str,
    payload: TransitionPayload,
    admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    return await _transition(object_type, object_id, "approved", payload, admin)


@router.post("/{object_type}/{object_id}/production")
async def promote_object(
    object_type: str,
    object_id: str,
    payload: TransitionPayload,
    admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    return await _transition(object_type, object_id, "production", payload, admin)


@router.post("/{object_type}/{object_id}/de-risk")
async def de_risk_object(
    object_type: str,
    object_id: str,
    payload: TransitionPayload,
    admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    return await _transition(object_type, object_id, "de_risked", payload, admin)


@router.post("/{object_type}/{object_id}/retire")
async def retire_object(
    object_type: str,
    object_id: str,
    payload: TransitionPayload,
    admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    return await _transition(object_type, object_id, "retired", payload, admin)


@router.post("/{object_type}/{object_id}/kill-switch")
async def toggle_kill_switch(
    object_type: str,
    object_id: str,
    payload: KillSwitchPayload,
    admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    _check_type(object_type)
    if not payload.enabled:
        roles = {str(r).strip() for r in payload.approvals if str(r).strip()}
        roles.add(_actor(admin))
        if len(roles) < 2:
            raise HTTPException(
                status_code=422,
                detail="解除急停需双人（approvals 至少含另一个角色/账号）",
            )
    try:
        return await set_kill_switch(
            object_type=object_type,
            object_id=object_id,
            enabled=payload.enabled,
            actor=_actor(admin),
            tenant_id=_tenant(admin),
            reason=payload.reason,
        )
    except GovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/{object_type}/{object_id}/override")
async def override_derisk(
    object_type: str,
    object_id: str,
    payload: OverridePayload,
    admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    """人工覆盖自动降险：解除 de_risked（回 validated）并删 Redis 建议键。"""
    _check_type(object_type)
    from backend.shared.eval_governance_store import append_event

    current = await get_object(object_type, object_id, tenant_id=_tenant(admin))
    if not current:
        raise HTTPException(status_code=404, detail="治理对象不存在")
    result: dict[str, Any] = {"previous_status": current.get("status"), "redis_cleared": False}
    if current.get("status") == "de_risked":
        try:
            result["object"] = await transition(
                object_type=object_type,
                object_id=object_id,
                to_status="validated",
                actor=_actor(admin),
                tenant_id=_tenant(admin),
                reason=f"人工覆盖降险：{payload.reason}",
            )
        except GovernanceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        from backend.shared.eval_monitor import DERISK_KEY
        from backend.shared.redis_unwrap import raw_redis_client
        from backend.services.trade_shared.redis_client import get_redis as get_trade_redis

        raw = raw_redis_client(get_trade_redis())
        if raw is not None:
            raw.delete(DERISK_KEY.format(object_type=object_type, object_id=object_id))
            result["redis_cleared"] = True
    except Exception as exc:  # noqa: BLE001 — 覆盖事件已写，Redis 清理失败要可见
        result["redis_error"] = str(exc)
    await append_event(
        object_type=object_type,
        object_id=object_id,
        tenant_id=_tenant(admin),
        event_type="override",
        from_status=current.get("status"),
        to_status=(result.get("object") or {}).get("status"),
        actor=_actor(admin),
        reason=payload.reason,
        payload={"redis_cleared": result.get("redis_cleared")},
    )
    return result


@router.get("/{object_type}/{object_id}/events")
async def governance_events(
    object_type: str,
    object_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    _check_type(object_type)
    items = await list_events(
        object_type=object_type,
        object_id=object_id,
        tenant_id=_tenant(current_user),
        limit=limit,
    )
    return {"items": items, "total": len(items)}
