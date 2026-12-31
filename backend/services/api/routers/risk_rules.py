"""User-scoped simulation risk-rule CRUD, events, and dry-run.

普通用户在「模拟盘 Tab → 风险控制」管理**本人**模拟盘风控规则的接口。
与 admin/risk.py 的区别：
- 鉴权为普通登录用户（get_current_user），不再要求 admin；
- 创建/修改强制 applies_to_all=False、user_ids=[本人]、parameters.trading_mode=SIMULATION；
- 列表只返回本人规则 + 全局生效中的规则；修改/预演仅限本人规则（全局规则只读）；
- 删除允许本人规则，也允许删除全局规则（全局规则由管理员维护，普通用户不可编辑但可删除）。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import select

from backend.services.api.user_app.middleware.auth import get_current_user
from backend.services.live_trading.services.risk_rule_types import (
    RiskRuleValidationError,
    validate_rule_parameters,
)
from backend.services.live_trading.services.risk_service import RiskService
from backend.services.live_trading.services.risk_trigger_eval import parse_user_id
from backend.services.live_trading.services.risk_trigger_service import (
    apply_candidates,
    collect_needed_symbols,
    ensure_risk_events_table,
    evaluate_user_account,
    fetch_quotes_from_redis,
    load_implicit_stop_loss,
    today_trade_date,
)
from backend.services.trade_shared.models.risk_event import RiskEvent
from backend.services.trade_shared.redis_client import redis_client
from backend.services.trade_shared.schemas.risk_rule import (
    RiskEventResponse,
    RiskRuleCreate,
    RiskRuleResponse,
    RiskRuleUpdate,
)
from backend.services.trade_shared.simulation_manager import SimulationAccountManager
from backend.shared.database_manager_v2 import get_session

router = APIRouter()


class RiskDryRunUserRequest(BaseModel):
    """用户级预演请求：身份一律以后端 token 为准，不接受 user_id。"""

    tenant_id: str = "default"
    market: str = "CN"


class UserRiskRuleCreateRequest(BaseModel):
    """用户级创建请求：作用域由后端接管，容忍老客户端传入 applies_to_all/user_ids。"""

    rule_name: str = Field(..., min_length=1, max_length=100)
    rule_type: str = Field(..., min_length=1, max_length=50)
    description: str | None = Field(None, max_length=500)
    is_active: bool = True
    parameters: dict[str, Any] = Field(default_factory=dict)
    applies_to_all: bool | None = None
    user_ids: list[int] | None = None
    priority: int = Field(0, ge=0, le=100)

    @model_validator(mode="after")
    def _validate_parameters(self) -> UserRiskRuleCreateRequest:
        self.parameters = validate_rule_parameters(self.rule_type, self.parameters)
        return self


class UserRiskRuleUpdateRequest(BaseModel):
    """用户级更新请求：作用域由后端接管，容忍老客户端传入 applies_to_all/user_ids。"""

    rule_name: str | None = Field(None, min_length=1, max_length=100)
    rule_type: str | None = Field(None, min_length=1, max_length=50)
    description: str | None = Field(None, max_length=500)
    is_active: bool | None = None
    parameters: dict[str, Any] | None = None
    applies_to_all: bool | None = None
    user_ids: list[int] | None = None
    priority: int | None = Field(None, ge=0, le=100)

    @model_validator(mode="after")
    def _validate_parameters(self) -> UserRiskRuleUpdateRequest:
        if self.rule_type is not None and self.parameters is not None:
            self.parameters = validate_rule_parameters(self.rule_type, self.parameters)
        return self


def _ensure_redis():
    if redis_client.client is None:
        redis_client.connect()
    return redis_client


def _ok(data, message: str = "success"):
    return {"success": True, "code": 200, "message": message, "data": data}


def _uid_of(current_user: dict) -> int:
    return parse_user_id((current_user or {}).get("user_id"))


def _is_owner(rule, uid: int) -> bool:
    if rule is None or bool(getattr(rule, "applies_to_all", True)):
        return False
    try:
        return uid in {int(item) for item in (getattr(rule, "user_ids", None) or [])}
    except (TypeError, ValueError):
        return False


def _visible_to_user(rule, uid: int) -> bool:
    """本人规则全部可见；全局规则仅生效中的可见（只读）。"""
    if _is_owner(rule, uid):
        return True
    return bool(getattr(rule, "applies_to_all", False)) and bool(
        getattr(rule, "is_active", False)
    )


async def _require_owned_rule(service: RiskService, rule_id: int, uid: int):
    rule = await service.get_rule(rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="规则不存在")
    if not _is_owner(rule, uid):
        raise HTTPException(status_code=403, detail="仅可管理本人创建的模拟盘规则")
    return rule


async def _require_deletable_rule(service: RiskService, rule_id: int, uid: int):
    """可删除：本人规则，或全局规则（全局规则只读但允许删除）。"""
    rule = await service.get_rule(rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="规则不存在")
    if not (_is_owner(rule, uid) or bool(getattr(rule, "applies_to_all", False))):
        raise HTTPException(status_code=403, detail="仅可删除本人规则或全局规则")
    return rule


@router.get("/risk-rules")
async def list_my_risk_rules(
    active_only: bool = Query(False),
    current_user: dict = Depends(get_current_user),
):
    uid = _uid_of(current_user)
    async with get_session() as db:
        service = RiskService(db, _ensure_redis())
        rules = await service.list_rules(active_only=active_only)
        visible = [rule for rule in rules if _visible_to_user(rule, uid)]
        return _ok([RiskRuleResponse.model_validate(rule).model_dump() for rule in visible])


@router.post("/risk-rules")
async def create_my_risk_rule(
    payload: UserRiskRuleCreateRequest,
    current_user: dict = Depends(get_current_user),
):
    uid = _uid_of(current_user)
    if not uid:
        raise HTTPException(status_code=401, detail="无法识别当前用户")
    async with get_session() as db:
        service = RiskService(db, _ensure_redis())
        # 名称全局唯一（DB unique 约束）：提前给出明确提示。
        existing = await service.get_rule_by_name(payload.rule_name)
        if existing is not None:
            raise HTTPException(status_code=400, detail="规则名称已存在请换一个")
        params = dict(payload.parameters or {})
        params["trading_mode"] = "SIMULATION"
        params.setdefault("markets", ["CN"])
        try:
            create_payload = RiskRuleCreate(
                rule_name=payload.rule_name,
                rule_type=payload.rule_type,
                description=payload.description,
                is_active=payload.is_active,
                parameters=params,
                applies_to_all=False,
                user_ids=[uid],
                priority=payload.priority,
            )
            rule = await service.create_rule(create_payload)
        except (RiskRuleValidationError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _ok(RiskRuleResponse.model_validate(rule).model_dump(), "created")


@router.patch("/risk-rules/{rule_id}")
async def update_my_risk_rule(
    rule_id: int,
    payload: UserRiskRuleUpdateRequest,
    current_user: dict = Depends(get_current_user),
):
    uid = _uid_of(current_user)
    async with get_session() as db:
        service = RiskService(db, _ensure_redis())
        rule = await _require_owned_rule(service, rule_id, uid)
        if payload.rule_name and payload.rule_name != rule.rule_name:
            existing = await service.get_rule_by_name(payload.rule_name)
            if existing is not None and existing.id != rule.id:
                raise HTTPException(status_code=400, detail="规则名称已存在请换一个")
        # 作用域字段普通用户不可改；交易模式锁定模拟盘。
        update_kwargs: dict[str, Any] = {
            "rule_name": payload.rule_name,
            "rule_type": payload.rule_type,
            "description": payload.description,
            "is_active": payload.is_active,
            "priority": payload.priority,
            "applies_to_all": None,
            "user_ids": None,
        }
        if payload.parameters is not None or payload.rule_type is not None:
            params = dict(
                payload.parameters
                if payload.parameters is not None
                else (rule.parameters or {})
            )
            params["trading_mode"] = "SIMULATION"
            params.setdefault("markets", ["CN"])
            update_kwargs["parameters"] = params
            update_kwargs["rule_type"] = payload.rule_type or rule.rule_type
        try:
            update_payload = RiskRuleUpdate(**update_kwargs)
            updated = await service.update_rule(rule_id, update_payload)
        except (RiskRuleValidationError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="规则不存在")
        return _ok(RiskRuleResponse.model_validate(updated).model_dump(), "updated")


@router.delete("/risk-rules/{rule_id}")
async def delete_my_risk_rule(
    rule_id: int,
    current_user: dict = Depends(get_current_user),
):
    uid = _uid_of(current_user)
    async with get_session() as db:
        service = RiskService(db, _ensure_redis())
        await _require_deletable_rule(service, rule_id, uid)
        deleted = await service.delete_rule(rule_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="规则不存在")
        return _ok({"deleted": True})


@router.get("/risk-events")
async def list_my_risk_events(
    rule_type: str | None = Query(None),
    trade_date: date | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    uid = _uid_of(current_user)
    async with get_session() as db:
        await ensure_risk_events_table(db)
        stmt = select(RiskEvent).order_by(RiskEvent.created_at.desc(), RiskEvent.id.desc())
        stmt = stmt.where(RiskEvent.user_id == uid)
        if rule_type:
            stmt = stmt.where(RiskEvent.rule_type == rule_type)
        if trade_date is not None:
            stmt = stmt.where(RiskEvent.trade_date == trade_date)
        if status:
            stmt = stmt.where(RiskEvent.status == status)
        else:
            # 预演（dry_run）只用于单次试算不应污染“最近触发”列表；
            # 需要查看时显式传 ?status=dry_run。
            stmt = stmt.where(RiskEvent.status != "dry_run")
        stmt = stmt.limit(limit)
        rows = list((await db.execute(stmt)).scalars().all())
        return _ok([RiskEventResponse.model_validate(row).model_dump() for row in rows])


@router.post("/risk-rules/{rule_id}/dry-run")
async def dry_run_my_risk_rule(
    rule_id: int,
    payload: RiskDryRunUserRequest,
    current_user: dict = Depends(get_current_user),
):
    uid = _uid_of(current_user)
    if not uid:
        raise HTTPException(status_code=401, detail="无法识别当前用户")
    redis = _ensure_redis()
    async with get_session() as db:
        await ensure_risk_events_table(db)
        service = RiskService(db, redis)
        rule = await service.get_rule(rule_id)
        if rule is None:
            raise HTTPException(status_code=404, detail="规则不存在")
        if not _visible_to_user(rule, uid):
            raise HTTPException(status_code=403, detail="仅可预演本人可见的规则")
        manager = SimulationAccountManager(redis)
        account = await manager.get_account(
            uid, tenant_id=payload.tenant_id, market=payload.market
        )
        if not account:
            raise HTTPException(status_code=404, detail="模拟账户不存在")
        positions = account.get("positions") or {}
        from backend.services.live_trading.services.risk_trigger_eval import RuleView

        views = [RuleView.from_orm(rule)]
        implicit = load_implicit_stop_loss(redis, payload.tenant_id, uid)
        quotes = fetch_quotes_from_redis(
            redis, collect_needed_symbols(positions, views + ([implicit] if implicit else []))
        )
        candidates = evaluate_user_account(
            positions=positions,
            quotes=quotes,
            rules=views,
            user_id=uid,
            market=payload.market,
            account_mode="SIMULATION",
            implicit_rule=implicit,
        )
        applied = await apply_candidates(
            db,
            redis,
            candidates,
            tenant_id=payload.tenant_id,
            user_id=uid,
            trade_date=today_trade_date(),
            dry_run=True,
        )
        return _ok(
            [
                {
                    "rule_id": item.rule_id,
                    "rule_name": item.rule_name,
                    "rule_type": item.rule_type,
                    "symbol": item.symbol,
                    "action": item.action,
                    "quantity": item.quantity,
                    "trigger_price": item.trigger_price,
                    "cost_price": item.cost_price,
                    "pnl_pct": item.pnl_pct,
                    "status": item.status,
                    "message": item.message,
                }
                for item in applied
            ]
        )
