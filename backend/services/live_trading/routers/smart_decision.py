from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.services.live_trading.services.smart_decision_engine import (
    REGIME_ORDER,
    normalize_config,
)
from backend.services.live_trading.services.smart_decision_persistence import (
    smart_decision_persistence,
)
from backend.services.live_trading.services.smart_decision_service import (
    SmartDecisionError,
    smart_decision_service,
)
from backend.services.trade_shared.deps import AuthContext, get_auth_context

router = APIRouter(prefix="/smart-decision", tags=["Smart Decision"])


class ExposureConfig(BaseModel):
    attack: float = Field(1.0, ge=0, le=1)
    shock: float = Field(0.7, ge=0, le=1)
    defense: float = Field(0.4, ge=0, le=1)
    crisis: float = Field(0.2, ge=0, le=1)


class DecisionConfigPayload(BaseModel):
    indexCode: str = "000300.SH"
    exposure: ExposureConfig = Field(default_factory=ExposureConfig)
    exposureTolerance: float = Field(0.1, ge=0, le=1)
    maxSingleWeight: float = Field(0.15, gt=0, le=1)
    drawdownLimit: float = Field(0.1, ge=0, le=1)
    liquidityWarnRatio: float = Field(0.03, ge=0, le=1)
    liquidityBlockRatio: float = Field(0.1, ge=0, le=1)
    priceGapWarn: float = Field(0.03, ge=0, le=1)
    staleTradingDays: int = Field(2, ge=0, le=30)
    autoEnabled: bool = False
    excludeSt: bool = True


class BindingPayload(BaseModel):
    model_id: str | None = None
    modelId: str | None = None
    strategy_id: str | None = None
    strategyId: str | None = None
    run_id: str | None = None
    runId: str | None = None


class ConfigUpdateRequest(BaseModel):
    config: DecisionConfigPayload | None = None
    binding: BindingPayload | None = None


class AlertsReadRequest(BaseModel):
    ids: list[str] | None = None


def config_to_frontend(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "indexCode": cfg.get("index_code", "000300.SH"),
        "exposure": {k: float(cfg.get("exposure", {}).get(k, 0.4)) for k in REGIME_ORDER},
        "exposureTolerance": float(cfg.get("exposure_tolerance", 0.1)),
        "maxSingleWeight": float(cfg.get("max_single_weight", 0.15)),
        "drawdownLimit": float(cfg.get("drawdown_limit", 0.1)),
        "liquidityWarnRatio": float(cfg.get("liquidity_warn_ratio", 0.03)),
        "liquidityBlockRatio": float(cfg.get("liquidity_block_ratio", 0.1)),
        "priceGapWarn": float(cfg.get("price_gap_warn", 0.03)),
        "staleTradingDays": int(cfg.get("stale_trading_days", 2)),
        "autoEnabled": bool(cfg.get("auto_enabled", False)),
        "excludeSt": bool(cfg.get("exclude_st", True)),
    }


def _binding_out(binding: dict[str, Any] | None) -> dict[str, str]:
    b = binding or {}
    return {
        "model_id": str(b.get("model_id") or b.get("modelId") or ""),
        "strategy_id": str(b.get("strategy_id") or b.get("strategyId") or ""),
        "run_id": str(b.get("run_id") or b.get("runId") or ""),
    }


def _binding_patch(payload: BindingPayload | None) -> dict[str, str] | None:
    if payload is None:
        return None
    out: dict[str, str] = {}
    model_id = payload.model_id if payload.model_id is not None else payload.modelId
    strategy_id = payload.strategy_id if payload.strategy_id is not None else payload.strategyId
    run_id = payload.run_id if payload.run_id is not None else payload.runId
    if model_id is not None:
        out["model_id"] = str(model_id).strip()
    if strategy_id is not None:
        out["strategy_id"] = str(strategy_id).strip()
    if run_id is not None:
        out["run_id"] = str(run_id).strip()
    return out or None


async def _payload(auth: AuthContext) -> dict[str, Any]:
    data = await smart_decision_service.get_config(tenant_id=auth.tenant_id, user_id=auth.user_id)
    status = await smart_decision_service.snapshot_status(
        tenant_id=auth.tenant_id, user_id=auth.user_id
    )
    return {
        "config": config_to_frontend(data["config"]),
        "binding": _binding_out(data.get("binding")),
        "last_run_at": data.get("last_run_at"),
        "last_run_summary": data.get("last_run_summary"),
        "status": status,
        "updated_at": data.get("updated_at"),
    }


@router.get("/config")
async def get_smart_decision_config(auth: AuthContext = Depends(get_auth_context)):
    return await _payload(auth)


@router.put("/config")
async def update_smart_decision_config(
    payload: ConfigUpdateRequest,
    auth: AuthContext = Depends(get_auth_context),
):
    cfg_dict = None
    if payload.config is not None:
        cfg_dict = normalize_config(payload.config.model_dump())
    binding_patch = _binding_patch(payload.binding)
    await smart_decision_service.save_config(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        config=cfg_dict,
        binding=binding_patch,
    )
    return await _payload(auth)


@router.get("/status")
async def get_smart_decision_status(auth: AuthContext = Depends(get_auth_context)):
    return await smart_decision_service.snapshot_status(
        tenant_id=auth.tenant_id, user_id=auth.user_id
    )


@router.get("/robot")
async def get_smart_decision_robot_overview(auth: AuthContext = Depends(get_auth_context)):
    """决策中心「机器人」面板：目标组合、当前仓位、回撤档位、今日意图与最近任务。"""
    from backend.services.live_trading.services.smart_decision_robot import (
        smart_decision_robot,
    )

    try:
        return await smart_decision_robot.overview(
            tenant_id=auth.tenant_id, user_id=auth.user_id
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"机器人状态读取失败: {exc}") from exc


@router.get("/last-plan")
async def get_smart_decision_last_plan(auth: AuthContext = Depends(get_auth_context)):
    """最近一次成功生成的决策评估快照；当前计算无可执行调仓时前端用于回显上一次决策记录。"""
    try:
        snapshot = await smart_decision_persistence.load_plan_snapshot(
            tenant_id=auth.tenant_id, user_id=auth.user_id
        )
    except Exception:  # noqa: BLE001
        snapshot = None
    if not snapshot:
        return {"saved_at": None, "preview_hash": "", "evaluation": None}
    return snapshot


@router.get("/alerts")
async def list_smart_decision_alerts(
    limit: int = Query(30, ge=1, le=200),
    unread_only: bool = Query(False),
    auth: AuthContext = Depends(get_auth_context),
):
    items = await smart_decision_persistence.list_alerts(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        limit=limit,
        unread_only=unread_only,
    )
    unread = await smart_decision_persistence.count_unread_alerts(
        tenant_id=auth.tenant_id, user_id=auth.user_id
    )
    return {"items": items, "unread": unread}


@router.post("/alerts/read")
async def mark_smart_decision_alerts_read(
    payload: AlertsReadRequest | None = None,
    auth: AuthContext = Depends(get_auth_context),
):
    ids = payload.ids if payload else None
    updated = await smart_decision_persistence.mark_alerts_read(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        alert_ids=ids,
    )
    unread = await smart_decision_persistence.count_unread_alerts(
        tenant_id=auth.tenant_id, user_id=auth.user_id
    )
    return {"updated": updated, "unread": unread}


@router.post("/evaluate")
async def evaluate_smart_decision_now(auth: AuthContext = Depends(get_auth_context)):
    """服务端按已保存配置即时评估一次（只读，不提交）。"""
    try:
        result = await smart_decision_service.evaluate_for_user(
            tenant_id=auth.tenant_id, user_id=auth.user_id
        )
    except SmartDecisionError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    if result.get("empty_plan"):
        return {
            "decision": "HOLD",
            "headline": result.get("detail") or "策略未产生委托，无需执行",
            "regime": result.get("regime"),
            "evaluation": None,
        }
    ev = result["evaluation"]
    return {
        "decision": ev["decision"],
        "headline": ev["headline"],
        "regime": result["regime"],
        "checks": ev["checks"],
        "exposure": ev["exposure"],
        "totals": ev["totals"],
        "preview_hash": ev["preview_hash"],
    }
