"""模拟实盘任务收益分析：按 task_id 聚合 KPI 与权益曲线。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.simulation.services.fund_snapshot_service import (
    SimulationFundSnapshotService,
)
from backend.services.simulation.services.live_task_service import (
    SimulationLiveTaskService,
)
from backend.services.trade_shared.redis_client import RedisClient
from backend.services.trade_shared.simulation_manager import SimulationAccountManager
from backend.shared.simulation_task_ids import normalize_task_id


def _as_date_str(value: object) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text_value = str(value or "").strip()
    return text_value[:10] if text_value else ""


def _max_drawdown(equities: list[float]) -> float:
    peak = 0.0
    max_dd = 0.0
    for equity in equities:
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = (peak - equity) / peak
            if dd > max_dd:
                max_dd = dd
    return max_dd


async def build_task_performance(
    *,
    redis: RedisClient,
    db: AsyncSession,
    tenant_id: str,
    user_id: str,
    task_id: str,
    days: int = 365,
) -> dict[str, Any]:
    tid = normalize_task_id(task_id)
    svc = SimulationLiveTaskService(redis, db)
    task = await svc.get_task(tenant_id, user_id, tid)
    if not task:
        raise ValueError("任务不存在")

    initial = float(task.get("initial_capital") or 1_000_000.0)
    started_at = task.get("started_at")
    snapshots = await SimulationFundSnapshotService.list_user_daily(
        tenant_id, str(user_id), days=days, task_id=tid
    )
    curve: list[dict[str, Any]] = []
    for snap in reversed(snapshots):
        curve.append(
            {
                "date": _as_date_str(snap.snapshot_date),
                "total_asset": float(snap.total_asset or 0.0),
                "total_pnl": float(snap.total_pnl or 0.0),
                "today_pnl": float(snap.today_pnl or 0.0),
                "initial_capital": float(snap.initial_capital or initial),
            }
        )

    manager = SimulationAccountManager(redis)
    uid_int = int(user_id) if str(user_id).isdigit() else 0
    account = await manager.get_account(
        uid_int, tenant_id=tenant_id, market="CN", task_id=tid
    )
    current_asset = float((account or {}).get("total_asset") or 0.0)
    if current_asset <= 0 and curve:
        current_asset = float(curve[-1]["total_asset"])
    if current_asset <= 0:
        current_asset = initial

    today = date.today().isoformat()
    if not curve or curve[-1]["date"] != today:
        curve.append(
            {
                "date": today,
                "total_asset": current_asset,
                "total_pnl": current_asset - initial,
                "today_pnl": 0.0,
                "initial_capital": initial,
            }
        )
    else:
        curve[-1]["total_asset"] = current_asset
        curve[-1]["total_pnl"] = current_asset - initial

    if len(curve) >= 2:
        curve[-1]["today_pnl"] = float(curve[-1]["total_asset"]) - float(
            curve[-2]["total_asset"]
        )

    total_pnl = current_asset - initial
    return_ratio = (total_pnl / initial) if initial > 0 else 0.0
    today_pnl = float(curve[-1]["today_pnl"]) if curve else 0.0
    equities = [float(p["total_asset"]) for p in curve]
    win_days = sum(1 for p in curve if float(p.get("today_pnl") or 0) > 0)
    counted_days = sum(1 for p in curve if abs(float(p.get("today_pnl") or 0)) > 1e-9)
    daily_win_rate = (win_days / counted_days) if counted_days else 0.0

    trade_count = 0
    total_fee = 0.0
    try:
        row = (
            (
                await db.execute(
                    text(
                        """
                    SELECT COUNT(*) AS n,
                           COALESCE(SUM(COALESCE(total_fee, commission, 0)), 0) AS fees
                    FROM sim_trades
                    WHERE tenant_id = :tenant_id
                      AND CAST(user_id AS text) = :user_id
                      AND task_id = :task_id
                    """
                    ),
                    {
                        "tenant_id": tenant_id,
                        "user_id": str(user_id),
                        "task_id": tid,
                    },
                )
            )
            .mappings()
            .first()
        )
        if row:
            trade_count = int(row["n"] or 0)
            total_fee = float(row["fees"] or 0.0)
    except Exception:
        trade_count = 0
        total_fee = 0.0

    return {
        "task_id": tid,
        "task_name": task.get("task_name"),
        "strategy_id": task.get("strategy_id"),
        "strategy_name": task.get("strategy_name"),
        "model_id": task.get("model_id"),
        "status": task.get("status") or "running",
        "started_at": started_at,
        "initial_capital": initial,
        "current_asset": current_asset,
        "total_pnl": total_pnl,
        "return_ratio": return_ratio,
        "today_pnl": today_pnl,
        "max_drawdown": _max_drawdown(equities),
        "daily_win_rate": daily_win_rate,
        "trade_count": trade_count,
        "total_fee": total_fee,
        "equity_curve": curve,
    }
