from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text

from backend.shared.database_manager_v2 import get_session
from backend.shared.stock_utils import StockCodeUtil

from . import smart_decision_engine as engine
from . import smart_decision_trend_gate
from .smart_decision_persistence import smart_decision_persistence

logger = logging.getLogger(__name__)

ROBOT_TASK_SOURCE = "smart_decision_robot"
ROBOT_TRIGGER_MODE = "auto"

# 默认参数 = 策略 101（CompoundPlanStrategy）口径：
# 20 仓 / 每日 4 只 / T+5 到期 / 满仓 risk_degree=1.0 / 组内按分数加权 /
# 周线×日线趋势加分 1.5σ / 账户回撤 -12%→0.7、-18%→0.4 / 不做大盘择时。
DEFAULT_POLICY: dict[str, Any] = {
    "policy_version": 2,
    "mode": "strategy",
    "target_positions": 20,
    "daily_new_entries": 4,
    "hold_days": 5,
    "rebalance_band": 0.12,
    "intraday_band": 0.20,
    "intraday_min_notional": 2000.0,
    "intraday_cooldown_seconds": 600,
    "intraday_max_per_symbol": 2,
    "min_order_value": 1000.0,
    "exposure_band": 0.05,
    # 策略 101 参数
    "risk_degree": 1.0,
    "weight_by_score": True,
    "trend_bonus": 1.5,
    "dd_trigger": 0.12,
    "dd_cut": 0.7,
    "dd_stop": 0.18,
    "dd_stop_cut": 0.4,
    "weekly_ma": 26,
    "weekly_slope_lag": 4,
    "daily_fast": 3,
    "daily_slow": 8,
    "max_day_gain": 0.095,
    "min_price": 2.0,
}


def _now() -> datetime:
    return datetime.now(engine.CN_TZ)


def _local_ts(value: Any) -> str | None:
    """数据库时间统一转北京时间字符串（naive 视为 UTC）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(engine.CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    text = str(value)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(engine.CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return text


def _f(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        out = float(value)
        if math.isnan(out) or math.isinf(out):
            return default
        return out
    except Exception:  # noqa: BLE001
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except Exception:  # noqa: BLE001
        return default


def _sym(value: Any) -> str:
    raw = str(value or "").strip().upper()
    if not raw:
        return ""
    try:
        if "." not in raw:
            return str(StockCodeUtil.to_suffix(raw)).upper()
    except Exception:  # noqa: BLE001
        pass
    return raw


def _fmt_money(value: float) -> str:
    return f"{value:,.2f}"


def normalize_policy(
    stored_config: dict[str, Any] | None,
    strategy_params: dict[str, Any] | None,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    raw_cfg = dict(stored_config or {})
    raw = raw_cfg.get("robot") if isinstance(raw_cfg.get("robot"), dict) else {}
    params = dict(strategy_params or {})
    policy = dict(DEFAULT_POLICY)
    policy["target_positions"] = max(
        1,
        _i(
            raw.get("target_positions")
            or params.get("max_positions")
            or params.get("position_count")
            or DEFAULT_POLICY["target_positions"],
            DEFAULT_POLICY["target_positions"],
        ),
    )
    policy["daily_new_entries"] = max(
        1,
        _i(
            raw.get("daily_new_entries")
            or params.get("daily_buy")
            or DEFAULT_POLICY["daily_new_entries"],
            DEFAULT_POLICY["daily_new_entries"],
        ),
    )
    policy["hold_days"] = max(
        1,
        _i(
            raw.get("hold_days")
            or params.get("hold_days")
            or DEFAULT_POLICY["hold_days"],
            DEFAULT_POLICY["hold_days"],
        ),
    )
    for key in (
        "rebalance_band",
        "intraday_band",
        "intraday_min_notional",
        "intraday_cooldown_seconds",
        "intraday_max_per_symbol",
        "min_order_value",
        "exposure_band",
        "risk_degree",
        "trend_bonus",
        "dd_trigger",
        "dd_cut",
        "dd_stop",
        "dd_stop_cut",
        "weekly_ma",
        "weekly_slope_lag",
        "daily_fast",
        "daily_slow",
        "max_day_gain",
        "min_price",
    ):
        if raw.get(key) is not None:
            policy[key] = _f(raw.get(key), DEFAULT_POLICY[key])
        elif params.get(key) is not None:
            policy[key] = _f(params.get(key), DEFAULT_POLICY[key])
    if raw.get("weight_by_score") is not None:
        policy["weight_by_score"] = bool(raw.get("weight_by_score"))
    elif params.get("weight_by_score") is not None:
        policy["weight_by_score"] = bool(params.get("weight_by_score"))
    if raw.get("mode") in {"strategy", "regime"}:
        policy["mode"] = str(raw.get("mode"))
    policy["max_single_weight"] = _f(
        raw.get("max_single_weight"), _f(cfg.get("max_single_weight"), 0.15)
    )
    policy["exclude_st"] = bool(cfg.get("exclude_st", True))
    policy["exposure_tolerance"] = _f(cfg.get("exposure_tolerance"), 0.1)
    return policy


def exposure_for_drawdown(policy: dict[str, Any], drawdown: float) -> float:
    """账户回撤阶梯降仓（策略 101 ``_dynamic_risk_degree`` 口径）。"""
    base = _f(policy.get("risk_degree"), 1.0)
    risk = base
    dd = max(0.0, _f(drawdown, 0.0))
    if dd >= _f(policy.get("dd_stop"), 0.18):
        risk = min(risk, base * _f(policy.get("dd_stop_cut"), 0.4))
    elif dd >= _f(policy.get("dd_trigger"), 0.12):
        risk = min(risk, base * _f(policy.get("dd_cut"), 0.7))
    return max(0.0, min(1.0, risk))


async def _load_account_drawdown(
    tenant_id: str, user_id: str, total_asset: float
) -> float:
    """模拟账户回撤：当前总资产相对历史峰值（含初始资金）的跌幅。"""
    if total_asset <= 0:
        return 0.0
    peak = total_asset
    try:
        async with get_session(read_only=True) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT MAX(total_asset) AS peak
                            FROM simulation_account_daily
                            WHERE tenant_id = :tenant_id AND user_id = :user_id
                            """
                        ),
                        {"tenant_id": tenant_id, "user_id": str(user_id)},
                    )
                )
                .mappings()
                .first()
            )
            if row and row.get("peak"):
                peak = max(peak, _f(row.get("peak"), 0.0))
            row2 = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT initial_equity
                            FROM simulation_accounts
                            WHERE tenant_id = :tenant_id AND user_id = :user_id
                            LIMIT 1
                            """
                        ),
                        {"tenant_id": tenant_id, "user_id": str(user_id)},
                    )
                )
                .mappings()
                .first()
            )
            if row2 and row2.get("initial_equity"):
                peak = max(peak, _f(row2.get("initial_equity"), 0.0))
    except Exception as exc:  # noqa: BLE001
        logger.warning("robot account drawdown query failed: %s", exc)
        return 0.0
    if peak <= 0:
        return 0.0
    return max(0.0, 1.0 - total_asset / peak)


async def _load_open_dates(tenant_id: str, user_id: str) -> dict[str, str]:
    """从模拟持仓批次读每只持仓的最早建仓日（用于 T+N 到期判断）。"""
    try:
        async with get_session(read_only=True) as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT symbol, MIN(open_date) AS open_date
                        FROM simulation_position_lots
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                          AND status = 'open' AND quantity_remaining > 0
                          AND open_date IS NOT NULL
                        GROUP BY symbol
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": str(user_id)},
                )
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.warning("robot load open dates failed: %s", exc)
        return {}
    out: dict[str, str] = {}
    for row in rows:
        symbol = _sym(row[0])
        opened = row[1]
        if isinstance(opened, datetime):
            out[symbol] = opened.date().isoformat()
        elif isinstance(opened, date):
            out[symbol] = opened.isoformat()
        else:
            out[symbol] = str(opened or "")[:10]
    return out


async def _has_active_robot_task(tenant_id: str, user_id: str) -> bool:
    try:
        async with get_session(read_only=True) as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT 1 FROM trade_manual_execution_tasks
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                          AND task_source LIKE 'smart_decision%'
                          AND status IN ('queued', 'validating', 'signal_loading', 'dispatching', 'running')
                        LIMIT 1
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": str(user_id)},
                )
            ).first()
        return row is not None
    except Exception as exc:  # noqa: BLE001
        logger.debug("robot active task check failed: %s", exc)
        return False


async def _has_pending_simulation_orders(tenant_id: str, user_id: str) -> bool:
    """存在待成交的模拟委托（午休/挂单等待成交）时不再重复提交。"""
    try:
        async with get_session(read_only=True) as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT 1 FROM simulation_orders
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                          AND status = 'pending'
                        LIMIT 1
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": str(user_id)},
                )
            ).first()
        return row is not None
    except Exception as exc:  # noqa: BLE001
        logger.debug("pending simulation order check failed: %s", exc)
        return False


def _rank_signals(
    rows: list[dict[str, Any]],
    *,
    exclude_st: bool,
    st_symbols: set[str] | frozenset[str] | None,
) -> list[dict[str, Any]]:
    from .manual_execution_service import _is_st_stock

    ranked: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        symbol = _sym(row.get("symbol"))
        if not symbol:
            continue
        score = _f(row.get("fusion_score"), float("-inf"))
        if score == float("-inf"):
            continue
        name = str(row.get("name") or row.get("symbol_name") or "").strip()
        if exclude_st and _is_st_stock(symbol, name, st_symbols):
            continue
        ranked.append(
            {
                "symbol": symbol,
                "name": name,
                "score": score,
                "expected_price": _f(row.get("expected_price"), 0.0),
            }
        )
    ranked.sort(key=lambda r: (-r["score"], r["symbol"]))
    for idx, item in enumerate(ranked, start=1):
        item["rank"] = idx
    return ranked


def build_daily_target(
    *,
    ranked: list[dict[str, Any]],
    positions: dict[str, dict[str, Any]],
    open_dates: dict[str, str],
    policy: dict[str, Any],
    trade_date: str,
    today: str,
    total_asset: float,
    exposure: float,
    prev_holdings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """策略 101 目标组合：持有到 T+5 到期才卖；每日按分数补新（最多 daily_buy 只，
    组内按调整后分数加权分配 4×slot 预算）；已有持仓不因掉榜卖出。"""
    n = int(policy["target_positions"])
    hold_days = int(policy["hold_days"])
    daily_new = int(policy["daily_new_entries"])
    weight_by_score = bool(policy.get("weight_by_score", True))
    rank_map = {r["symbol"]: r for r in ranked}
    prev_amt: dict[str, float] = {}
    for item in prev_holdings or []:
        if isinstance(item, dict) and item.get("symbol"):
            amt = _f(item.get("target_amount"), 0.0)
            if amt > 0:
                prev_amt[_sym(item["symbol"])] = amt

    kept: list[dict[str, Any]] = []
    sold: list[dict[str, Any]] = []
    for symbol, pos in positions.items():
        sym = _sym(symbol)
        if _f(pos.get("volume"), 0.0) <= 0:
            continue
        opened = open_dates.get(sym)
        held_days = engine.weekdays_between(opened, today) if opened else 0
        expired = bool(opened) and held_days >= hold_days
        info = rank_map.get(sym) or {}
        if expired:
            sold.append(
                {"symbol": sym, "reason": "到期换仓(T+{})".format(hold_days), "held_days": held_days}
            )
            continue
        kept.append(
            {
                "symbol": sym,
                "name": pos.get("name") or info.get("name") or "",
                "rank": info.get("rank"),
                "score": info.get("score"),
                "opened": opened,
                "held_days": held_days,
                "is_new": False,
                "target_amount": round(
                    max(0.0, prev_amt.get(sym) or _f(pos.get("market_value"), 0.0)), 2
                ),
            }
        )

    held_all = {_sym(s) for s in positions if _f((positions.get(s) or {}).get("volume"), 0.0) > 0}
    sold_set = {s["symbol"] for s in sold}
    slots = max(0, n - len(kept))
    new_targets: list[dict[str, Any]] = []
    for row in ranked:
        if len(new_targets) >= min(slots, daily_new):
            break
        sym = row["symbol"]
        if sym in held_all or sym in sold_set:
            continue
        new_targets.append(
            {
                "symbol": sym,
                "name": row.get("name") or "",
                "rank": row["rank"],
                "score": row["score"],
                "opened": None,
                "held_days": 0,
                "is_new": True,
            }
        )

    slot_amt = (total_asset * exposure / n) if n > 0 else 0.0
    max_single = total_asset * _f(policy.get("max_single_weight"), 0.15)
    if max_single > 0:
        slot_amt = min(slot_amt, max_single)
    if new_targets:
        if weight_by_score:
            weights = [max(_f(t.get("score"), 0.0), 0.0) + 1e-9 for t in new_targets]
        else:
            weights = [1.0 for _ in new_targets]
        total_w = sum(weights) or 1.0
        total_budget = slot_amt * len(new_targets)
        for item, w in zip(new_targets, weights):
            amt = total_budget * w / total_w
            if max_single > 0:
                amt = min(amt, max_single)
            item["target_amount"] = round(max(0.0, amt), 2)

    targets = kept + new_targets
    return {
        "trade_date": trade_date,
        "exposure": round(exposure, 6),
        "target_positions": n,
        "daily_new_entries": daily_new,
        "hold_days": hold_days,
        "target_amount_per_slot": round(max(0.0, slot_amt), 2),
        "holdings": targets,
        "sold": sold,
        "ranked_count": len(ranked),
    }


def _board_lot(symbol: str) -> int:
    from .manual_execution_service import _resolve_board_lot_size

    return max(1, int(_resolve_board_lot_size(symbol)))


def _floor_lot(quantity: float, lot: int) -> int:
    if quantity <= 0:
        return 0
    return int(quantity // lot) * lot


def _fee(notional: float, is_sell: bool) -> float:
    from backend.services.trade_shared.trade_config import settings

    rate = float(settings.SIMULATION_COMMISSION_RATE)
    minimum = float(settings.SIMULATION_COMMISSION_MIN)
    stamp = float(settings.SIMULATION_STAMP_DUTY_RATE)
    if notional <= 0:
        return 0.0
    fee = max(notional * rate, minimum)
    if is_sell:
        fee += notional * stamp
    return fee


def _order_price(symbol: str, row_score_price: float, position: dict[str, Any] | None) -> float:
    if position and _f(position.get("last_price"), 0.0) > 0:
        return _f(position.get("last_price"), 0.0)
    if row_score_price > 0:
        return row_score_price
    try:
        from .manual_execution_service import _get_realtime_price

        return _f(_get_realtime_price(symbol), 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def build_daily_orders(
    *,
    target: dict[str, Any],
    positions: dict[str, dict[str, Any]],
    cash: float,
    policy: dict[str, Any],
    ranked_lookup: dict[str, dict[str, Any]],
    total_asset: float,
) -> dict[str, Any]:
    """每日调仓（策略 101 口径）：卖 T+5 到期持仓；买当日新进的加权目标；受敞口与现金约束。"""
    min_order_value = _f(policy.get("min_order_value"), 1000.0)
    exposure = _f(target.get("exposure"), 0.0)
    current_market_value = sum(_f(p.get("market_value"), 0.0) for p in positions.values())
    sell_orders: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    per_symbol_price: dict[str, float] = {}

    # 1) 卖出：到期/掉出目标池，用可卖数量整仓卖出
    for item in target.get("sold") or []:
        symbol = _sym(item["symbol"])
        pos = positions.get(symbol)
        if not pos:
            continue
        price = _f(pos.get("last_price"), 0.0) or _f(
            (ranked_lookup.get(symbol) or {}).get("expected_price"), 0.0
        )
        available = _i(pos.get("available_volume"), 0)
        if price <= 0 or available <= 0:
            skipped.append(
                {
                    "symbol": symbol,
                    "action": "SELL",
                    "reason": f"{item.get('reason', '调仓卖出')}，但当前不可卖（T+1 锁定或缺价）",
                    "source": "robot",
                }
            )
            continue
        lot = _board_lot(symbol)
        qty = _floor_lot(available, lot)
        if qty <= 0:
            continue
        notional = round(qty * price, 2)
        sell_orders.append(
            {
                "symbol": symbol,
                "name": pos.get("name") or "",
                "side": "SELL",
                "trade_action": "SELL_TO_CLOSE",
                "quantity": qty,
                "order_type": "LIMIT",
                "price": price,
                "reference_price": price,
                "estimated_notional": notional,
                "current_volume": _i(pos.get("volume"), 0),
                "current_market_value": round(_f(pos.get("market_value"), notional), 2),
                "reason": f"机器人日终调仓：{item.get('reason', '调仓')}",
                "fusion_score": 0.0,
            }
        )
        per_symbol_price[symbol] = price

    est_sell_proceeds = sum(
        max(o["estimated_notional"] - _fee(o["estimated_notional"], True), 0.0)
        for o in sell_orders
    )
    sell_notional = sum(o["estimated_notional"] for o in sell_orders)
    # 目标敞口约束：卖出后总持仓市值不得高于 总资产 × 环境目标敞口；
    # 当日 T+1 不可卖的掉榜仓位仍计入市值，因此只能买回剩余空间，不做超配加仓。
    target_value = max(0.0, total_asset * exposure)
    post_sell_mv = max(0.0, current_market_value - sell_notional)
    buy_room = max(0.0, target_value - post_sell_mv)
    active_cash = max(0.0, min(cash + est_sell_proceeds, buy_room))

    # 2) 买单：仅当日新进目标（is_new）；策略 101 不补已有持仓、不因掉榜卖出。
    fresh = [
        item
        for item in (target.get("holdings") or [])
        if item.get("is_new") and _sym(item["symbol"]) not in positions
    ]
    fresh.sort(key=lambda x: (_i(x.get("rank"), 9999), x["symbol"]))
    buy_candidates: list[dict[str, Any]] = []
    for item in fresh:
        symbol = _sym(item["symbol"])
        info = ranked_lookup.get(symbol) or {}
        price = _order_price(symbol, _f(info.get("expected_price"), 0.0), None)
        desired = _f(item.get("target_amount"), 0.0)
        if price <= 0 or desired <= 0:
            skipped.append(
                {
                    "symbol": symbol,
                    "action": "BUY",
                    "reason": "新进目标缺价或目标金额为 0",
                    "source": "robot",
                }
            )
            continue
        buy_candidates.append(
            {
                "symbol": symbol,
                "name": item.get("name") or info.get("name") or "",
                "price": price,
                "amount": desired,
                "score": _f(item.get("score"), 0.0),
                "rank": _i(item.get("rank"), 9999),
                "reason": "机器人每日调仓：T+{} 新进（排名 {}）".format(
                    _i(policy.get("hold_days"), 5), item.get("rank")
                ),
                "fusion_score": _f(info.get("score"), 0.0),
                "current_value": 0.0,
            }
        )

    # 3) 买单金额：per = min(target_amount, 可用预算 / 新进数量)，与 101 一致
    buy_orders: list[dict[str, Any]] = []
    remaining = active_cash
    per_cap = (active_cash / len(buy_candidates)) if buy_candidates else 0.0
    for cand in buy_candidates:
        symbol = cand["symbol"]
        price = cand["price"]
        lot = _board_lot(symbol)
        allow = min(remaining, per_cap, cand["amount"])
        if allow <= 0:
            continue
        qty = _floor_lot(allow / price, lot)
        while qty > 0 and qty * price + _fee(qty * price, False) > remaining + 0.01:
            qty -= lot
        if qty <= 0:
            skipped.append(
                {
                    "symbol": symbol,
                    "action": "BUY",
                    "reason": "现金不足买入最小手数",
                    "source": "robot",
                }
            )
            continue
        notional = round(qty * price, 2)
        if notional < min_order_value:
            skipped.append(
                {
                    "symbol": symbol,
                    "action": "BUY",
                    "reason": f"单笔金额 {notional:.0f} 低于最小下单金额 {min_order_value:.0f}",
                    "source": "robot",
                }
            )
            continue
        remaining = max(0.0, remaining - notional - _fee(notional, False))
        buy_orders.append(
            {
                "symbol": symbol,
                "name": cand.get("name") or "",
                "side": "BUY",
                "trade_action": "BUY_TO_OPEN",
                "quantity": qty,
                "order_type": "LIMIT",
                "price": price,
                "reference_price": price,
                "estimated_notional": notional,
                "current_volume": 0,
                "current_market_value": 0.0,
                "reason": cand.get("reason") or "机器人调仓买入",
                "fusion_score": _f(cand.get("fusion_score"), 0.0),
                "rank": cand.get("rank"),
            }
        )

    sold_set = {o["symbol"] for o in sell_orders}
    buy_orders = [o for o in buy_orders if o["symbol"] not in sold_set]

    total_buy = sum(o["estimated_notional"] for o in buy_orders)
    total_sell = sum(o["estimated_notional"] for o in sell_orders)
    summary = {
        "sell_order_count": len(sell_orders),
        "buy_order_count": len(buy_orders),
        "skipped_count": len(skipped),
        "estimated_sell_proceeds": round(est_sell_proceeds, 2),
        "estimated_buy_amount": round(total_buy, 2),
        "estimated_sell_amount": round(total_sell, 2),
        "estimated_remaining_cash": round(remaining, 2),
        "target_count": len(target.get("holdings") or []),
        "target_exposure": target.get("exposure"),
    }
    return {
        "sell_orders": sell_orders,
        "buy_orders": buy_orders,
        "skipped_items": skipped,
        "summary": summary,
    }


def _intent_stats(intents: list[dict[str, Any]], purpose: str, now: datetime) -> dict[str, Any]:
    """统计当日有效意图：按 symbol/side 计数与最近一次时间（排除失败任务）。"""
    per_key: dict[str, int] = {}
    last_time: dict[str, datetime] = {}
    active_task_ids: set[str] = set()
    daily_ok = False
    for item in intents or []:
        status = str(item.get("task_status") or "").lower()
        failed = status in {"failed", "cancelled"}
        if item.get("task_id"):
            active_task_ids.add(str(item["task_id"]))
        if failed:
            continue
        if str(item.get("purpose")) == "daily_rebalance":
            daily_ok = True
        if str(item.get("purpose")) != purpose:
            continue
        key = f"{item.get('symbol')}:{item.get('side')}"
        per_key[key] = per_key.get(key, 0) + 1
        created = item.get("created_at")
        if isinstance(created, datetime):
            created = created.replace(tzinfo=created.tzinfo or engine.CN_TZ)
            prev = last_time.get(str(item.get("symbol")))
            if prev is None or created > prev:
                last_time[str(item.get("symbol"))] = created
    return {
        "per_key": per_key,
        "last_time": last_time,
        "daily_ok": daily_ok,
        "active_task_ids": active_task_ids,
    }


def build_intraday_orders(
    *,
    holdings: list[dict[str, Any]],
    positions: dict[str, dict[str, Any]],
    cash: float,
    total_asset: float,
    exposure: float,
    policy: dict[str, Any],
    intents: list[dict[str, Any]],
    now: datetime,
) -> dict[str, Any]:
    """盘中控仓/加仓：按目标金额漂移小步买卖；超总敞口时先按低排名减仓。"""
    n = max(1, int(policy["target_positions"]))
    band = _f(policy.get("intraday_band"), 0.20)
    raw_min = _f(policy.get("intraday_min_notional"), 2000.0)
    base_min = _f(policy.get("min_order_value"), 1000.0)
    min_notional = max(raw_min, base_min)
    cooldown = _f(policy.get("intraday_cooldown_seconds"), 600.0)
    max_per = max(1, _i(policy.get("intraday_max_per_symbol"), 2))
    tol = _f(policy.get("exposure_tolerance"), 0.1)
    stats = _intent_stats(intents, "intraday", now)
    per_key: dict[str, int] = stats["per_key"]
    last_time: dict[str, datetime] = stats["last_time"]

    sell_orders: list[dict[str, Any]] = []
    buy_orders: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    def _recent_block(symbol: str, side: str) -> bool:
        if per_key.get(f"{symbol}:{side}", 0) >= max_per:
            return True
        last = last_time.get(symbol)
        if last is not None:
            try:
                delta = (now - last).total_seconds()
            except Exception:  # noqa: BLE001
                delta = cooldown + 1
            if 0 <= delta < cooldown:
                return True
        return False

    market_value = sum(_f(p.get("market_value"), 0.0) for p in positions.values())
    est_proceeds = 0.0
    sold_symbols: set[str] = set()

    # 1) 环境降档：总仓位超过有效目标时，按排名从低到高减仓
    excess = market_value - total_asset * exposure
    if excess > max(min_notional, total_asset * _f(policy.get("exposure_band"), 0.05)):
        rank_order = sorted(
            holdings,
            key=lambda h: -_i(h.get("rank"), 9999),
        )
        for item in rank_order:
            if excess <= max(min_notional, total_asset * 0.005):
                break
            symbol = _sym(item["symbol"])
            pos = positions.get(symbol)
            if not pos:
                continue
            available = _i(pos.get("available_volume"), 0)
            price = _f(pos.get("last_price"), 0.0)
            if available <= 0 or price <= 0:
                continue
            if _recent_block(symbol, "SELL"):
                skipped.append({"symbol": symbol, "action": "SELL", "reason": "盘中减仓冷却/次数限制", "source": "robot"})
                continue
            lot = _board_lot(symbol)
            qty = min(available, _floor_lot(excess / price, lot))
            if qty <= 0:
                continue
            notional = round(qty * price, 2)
            if notional < min_notional:
                continue
            sell_orders.append(
                {
                    "symbol": symbol,
                    "name": pos.get("name") or item.get("name") or "",
                    "side": "SELL",
                    "trade_action": "SELL_TO_CLOSE",
                    "quantity": qty,
                    "order_type": "LIMIT",
                    "price": price,
                    "reference_price": price,
                    "estimated_notional": notional,
                    "current_volume": _i(pos.get("volume"), 0),
                    "current_market_value": round(_f(pos.get("market_value"), notional), 2),
                    "reason": f"机器人盘中控仓：仓位超过目标敞口 {exposure * 100:.0f}%，减仓",
                    "fusion_score": _f(item.get("score"), 0.0),
                }
            )
            excess -= notional
            est_proceeds += max(notional - _fee(notional, True), 0.0)
            sold_symbols.add(symbol)

    # 2) 单票漂移：低配加仓 / 超配减仓；每票目标金额=当日 target_amount（买入时
    #    按分数加权分配），缺失时回退为总资产×敞口/剩余目标数。
    remaining_targets = [
        h for h in (holdings or [])
        if _sym(h.get("symbol")) in positions and _sym(h.get("symbol")) not in sold_symbols
    ]
    denom = max(1, len(remaining_targets))
    fallback_slot = (total_asset * exposure / denom) if exposure > 0 else 0.0
    max_single = total_asset * _f(policy.get("max_single_weight"), 0.15)
    if max_single > 0 and exposure > 0:
        fallback_slot = min(fallback_slot, max_single)
    if exposure > 0:
        for item in sorted(holdings, key=lambda h: (_i(h.get("rank"), 9999), h["symbol"])):
            symbol = _sym(item["symbol"])
            pos = positions.get(symbol)
            if not pos:
                continue
            if symbol in sold_symbols:
                continue
            price = _f(pos.get("last_price"), 0.0)
            if price <= 0:
                continue
            per_slot = _f(item.get("target_amount"), 0.0) or fallback_slot
            if per_slot <= 0:
                continue
            # 门槛随单仓金额自适应：min(原固定门槛, 单票目标×偏离带×0.5)，下限=最小下单额
            threshold = max(base_min, min(raw_min, per_slot * band * 0.5))
            current_value = _f(pos.get("market_value"), 0.0)
            if current_value < per_slot * (1.0 - band):
                if _recent_block(symbol, "BUY"):
                    continue
                gap = per_slot - current_value
                lot = _board_lot(symbol)
                qty = _floor_lot(gap / price, lot)
                if qty <= 0:
                    continue
                notional = round(qty * price, 2)
                if notional < threshold:
                    continue
                buy_orders.append(
                    {
                        "symbol": symbol,
                        "name": pos.get("name") or item.get("name") or "",
                        "side": "BUY",
                        "trade_action": "BUY_TO_OPEN",
                        "quantity": qty,
                        "order_type": "LIMIT",
                        "price": price,
                        "reference_price": price,
                        "estimated_notional": notional,
                        "current_volume": _i(pos.get("volume"), 0),
                        "current_market_value": round(current_value, 2),
                        "reason": f"机器人盘中加仓：低于目标 {band * 100:.0f}% 阈值，补足至目标金额",
                        "fusion_score": _f(item.get("score"), 0.0),
                    }
                )
            elif current_value > per_slot * (1.0 + band):
                if _recent_block(symbol, "SELL"):
                    continue
                available = _i(pos.get("available_volume"), 0)
                if available <= 0:
                    continue
                lot = _board_lot(symbol)
                qty = min(available, _floor_lot((current_value - per_slot) / price, lot))
                if qty <= 0:
                    continue
                notional = round(qty * price, 2)
                if notional < threshold:
                    continue
                sell_orders.append(
                    {
                        "symbol": symbol,
                        "name": pos.get("name") or item.get("name") or "",
                        "side": "SELL",
                        "trade_action": "SELL_TO_CLOSE",
                        "quantity": qty,
                        "order_type": "LIMIT",
                        "price": price,
                        "reference_price": price,
                        "estimated_notional": notional,
                        "current_volume": _i(pos.get("volume"), 0),
                        "current_market_value": round(current_value, 2),
                        "reason": f"机器人盘中控仓：高于目标 {band * 100:.0f}% 阈值，减回目标金额",
                        "fusion_score": _f(item.get("score"), 0.0),
                    }
                )
                est_proceeds += max(notional - _fee(notional, True), 0.0)
                sold_symbols.add(symbol)

    # 3) 买入受现金与目标敞口约束
    cash_available = max(0.0, cash + est_proceeds)
    proj_mv = market_value - sum(o["estimated_notional"] for o in sell_orders)
    exposure_cap = total_asset * min(1.0, exposure) + (min_notional if exposure > 0 else 0.0)
    kept_buys: list[dict[str, Any]] = []
    remaining = cash_available
    for order in buy_orders:
        symbol = order["symbol"]
        price = order["price"]
        notional = order["estimated_notional"]
        allow = remaining
        if proj_mv + notional > exposure_cap + 0.01:
            allow = min(allow, max(0.0, exposure_cap - proj_mv))
        if allow + 0.01 < notional:
            lot = _board_lot(symbol)
            qty = _floor_lot(allow / price, lot)
            while qty > 0 and qty * price + _fee(qty * price, False) > remaining + 0.01:
                qty -= lot
            if qty <= 0 or qty * price < min_notional:
                skipped.append(
                    {
                        "symbol": symbol,
                        "action": "BUY",
                        "reason": "盘中加仓受现金/目标敞口约束，跳过",
                        "source": "robot",
                    }
                )
                continue
            order = dict(order)
            order["quantity"] = qty
            order["estimated_notional"] = round(qty * price, 2)
            notional = order["estimated_notional"]
        remaining = max(0.0, remaining - notional - _fee(notional, False))
        proj_mv += notional
        kept_buys.append(order)
    buy_orders = kept_buys

    # 已计划卖出的标的不再同时买入
    sold_syms = {o["symbol"] for o in sell_orders}
    buy_orders = [o for o in buy_orders if o["symbol"] not in sold_syms]

    total_buy = sum(o["estimated_notional"] for o in buy_orders)
    total_sell = sum(o["estimated_notional"] for o in sell_orders)
    summary = {
        "sell_order_count": len(sell_orders),
        "buy_order_count": len(buy_orders),
        "skipped_count": len(skipped),
        "estimated_sell_proceeds": round(est_proceeds, 2),
        "estimated_buy_amount": round(total_buy, 2),
        "estimated_sell_amount": round(total_sell, 2),
        "estimated_remaining_cash": round(remaining, 2),
        "target_exposure": round(exposure, 6),
    }
    return {
        "sell_orders": sell_orders,
        "buy_orders": buy_orders,
        "skipped_items": skipped,
        "summary": summary,
    }


def _plan_hash(*, trade_date: str, purpose: str, orders: dict[str, Any]) -> str:
    payload = {
        "trade_date": trade_date,
        "purpose": purpose,
        "orders": [
            {"symbol": o.get("symbol"), "side": o.get("side")}
            for o in (orders.get("sell_orders") or []) + (orders.get("buy_orders") or [])
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SmartDecisionRobot:
    """决策中心自动交易机器人：目标组合 → 每日差量调仓 → 盘中控仓/加仓。"""

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}_{_now().strftime('%Y%m%d%H%M%S')}_{int(_now().timestamp() * 1000) % 100000}"

    async def process_user(
        self,
        *,
        tenant_id: str,
        user_id: str,
        stored_config: dict[str, Any],
        binding: dict[str, Any],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        from .manual_execution_service import (
            _normalize_positions,
            _normalize_strategy_params,
            _resolve_pool_id_from_prepared,
            manual_execution_service,
        )
        from .smart_decision_service import smart_decision_service

        moment = now or _now()
        cfg = engine.normalize_config(stored_config)
        action: dict[str, Any] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "at": moment.isoformat(),
            "window_open": False,
            "action": "noop",
            "mode": "robot",
        }
        if not bool(cfg.get("auto_enabled", False)):
            action["action"] = "auto_disabled"
            return action
        window_open = engine.execution_window_open(moment)
        action["window_open"] = window_open
        if not window_open:
            action["action"] = "outside_window"
            return action
        if await _has_active_robot_task(tenant_id, user_id):
            action["action"] = "waiting_task"
            action["headline"] = "上一笔自动任务仍在执行，等待完成"
            return action
        if await _has_pending_simulation_orders(tenant_id, user_id):
            action["action"] = "waiting_order"
            action["headline"] = "存在待成交的模拟委托，等待成交后再评估"
            return action

        resolved = await smart_decision_service._resolve_binding(
            tenant_id=tenant_id, user_id=user_id, binding=binding
        )
        model_id = resolved["model_id"]
        run_id = resolved["run_id"]
        strategy_id = resolved["strategy_id"]

        prepared = await manual_execution_service.prepare_manual_execution(
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
            strategy_id=strategy_id,
            model_id=model_id,
            trading_mode="SIMULATION",
            note="智能决策机器人",
        )
        pred_raw = prepared.prediction_trade_date
        pred_date = (
            pred_raw.isoformat() if hasattr(pred_raw, "isoformat") else str(pred_raw)[:10]
        )
        today = moment.date().isoformat()
        # 台账/目标按「执行日」记账：即使当日盘前尚未产出新推理批次，第二天也会
        # 重新建立当日目标组合并执行每日差量调仓（不会因预测日未变而永远锁定）。
        trade_date = today
        expected_data = engine.expected_data_date(moment)
        if engine.weekdays_between(pred_date, expected_data) > int(cfg.get("stale_trading_days", 2)):
            action.update(
                {
                    "action": "data_stale",
                    "decision": "HOLD",
                    "headline": f"信号批次预测日 {pred_date} 落后应有数据日 {expected_data}，暂缓自动交易",
                }
            )
            return action

        signal_rows = await manual_execution_service._load_signal_rows(
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
            model_id=model_id,
            data_trade_date=prepared.run.get("data_trade_date"),
            pool_id=_resolve_pool_id_from_prepared(prepared),
        )
        account = await manual_execution_service._load_simulation_account_snapshot(
            tenant_id=tenant_id, user_id=user_id
        )
        if not account:
            action["action"] = "error"
            action["headline"] = "未检测到模拟账户"
            return action

        policy = normalize_policy(
            stored_config, _normalize_strategy_params(prepared.strategy), cfg
        )
        try:
            regime_daily = await smart_decision_service.build_regime(cfg, realtime=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("robot regime unavailable: %s", exc)
            regime_daily = None
        regime_key = str((regime_daily or {}).get("regime") or "unknown")

        st_symbols = (
            await asyncio.to_thread(smart_decision_service._load_st_symbols)
            if policy.get("exclude_st")
            else None
        )
        ranked = _rank_signals(
            signal_rows, exclude_st=bool(policy.get("exclude_st")), st_symbols=st_symbols
        )
        trend_bonus = _f(policy.get("trend_bonus"), 0.0)
        if trend_bonus > 0 and ranked:
            gate = await asyncio.to_thread(
                smart_decision_trend_gate.load_trend_gate, pred_date, policy
            )
            if gate:
                ranked = smart_decision_trend_gate.apply_trend_bonus(ranked, gate, trend_bonus)
                action["trend_gate_passed"] = sum(1 for r in ranked if r.get("trend_gate"))
            else:
                action["trend_gate_unavailable"] = True
        ranked_lookup = {r["symbol"]: r for r in ranked}
        positions = {_sym(k): v for k, v in _normalize_positions(account.get("positions")).items()}
        open_dates = await _load_open_dates(tenant_id, user_id)
        cash = _f(account.get("available_cash") or account.get("cash"), 0.0)
        total_asset = _f(account.get("total_asset"), 0.0)
        drawdown = await _load_account_drawdown(tenant_id, user_id, total_asset)
        baseline_exposure = exposure_for_drawdown(policy, drawdown)
        action["drawdown"] = round(drawdown, 6)

        saved = await smart_decision_persistence.get_robot_target(
            tenant_id=tenant_id, user_id=user_id, trade_date=trade_date
        )
        intent_rows = await smart_decision_persistence.list_robot_intents(
            tenant_id=tenant_id, user_id=user_id, trade_date=trade_date
        )
        policy_version = _i(policy.get("policy_version"), 1)
        saved_policy = (saved or {}).get("policy_json") or {}
        version_ok = bool(saved) and _i(saved_policy.get("policy_version"), 0) == policy_version
        daily_marked = str(saved_policy.get("daily_checked") or "") == trade_date
        version_tag = f":v{policy_version}:"
        daily_ok = version_ok and (
            daily_marked
            or any(
                str(i.get("purpose")) == "daily_rebalance"
                and version_tag in str(i.get("dedup_key") or "")
                and str(i.get("task_status") or "") not in {"failed", "cancelled"}
                for i in intent_rows
            )
        )
        flat_account = not any(_f(p.get("volume"), 0) > 0 for p in positions.values())
        account_reset = bool(
            daily_ok and flat_account and saved and saved.get("holdings_json")
        )
        if account_reset:
            # 目标还在但账户持仓被清空（重置模拟盘）：当日重新走一次建仓，幂等键带分钟戳
            daily_ok = False
            action["account_reset"] = True
        prev_saved = saved
        if not prev_saved:
            prev_saved = await smart_decision_persistence.get_latest_robot_target(
                tenant_id=tenant_id, user_id=user_id, before_date=trade_date
            )
        prev_holdings = list((prev_saved or {}).get("holdings_json") or [])
        rebuilt = False
        if not saved or str(saved.get("run_id") or "") != run_id or not daily_ok:
            target = build_daily_target(
                ranked=ranked,
                positions=positions,
                open_dates=open_dates,
                policy=policy,
                trade_date=trade_date,
                today=today,
                total_asset=total_asset,
                exposure=baseline_exposure,
                prev_holdings=prev_holdings,
            )
            if not saved or str(saved.get("run_id") or "") != run_id or not version_ok:
                await smart_decision_persistence.save_robot_target(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    trade_date=trade_date,
                    model_id=model_id,
                    run_id=run_id,
                    strategy_id=strategy_id,
                    regime=regime_key,
                    target_exposure=baseline_exposure,
                    policy=policy,
                    holdings=target["holdings"],
                )
            elif not daily_ok and not daily_marked:
                # 目标结构/版本变化或持仓变化后重建，同日只保留一份最新目标
                await smart_decision_persistence.save_robot_target(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    trade_date=trade_date,
                    model_id=model_id,
                    run_id=run_id,
                    strategy_id=strategy_id,
                    regime=regime_key,
                    target_exposure=baseline_exposure,
                    policy=policy,
                    holdings=target["holdings"],
                )
            rebuilt = True
        else:
            target = {
                "trade_date": trade_date,
                "exposure": _f(saved.get("target_exposure"), baseline_exposure),
                "target_positions": int(policy["target_positions"]),
                "daily_new_entries": int(policy["daily_new_entries"]),
                "hold_days": int(policy["hold_days"]),
                "target_amount_per_slot": _f(saved.get("target_amount_per_slot"), 0.0),
                "holdings": list(saved.get("holdings_json") or []),
                "sold": [],
            }
        strategy_name = str(prepared.strategy_name or "")
        action.update(
            {
                "decision": "HOLD",
                "regime": regime_key,
                "target_exposure": baseline_exposure,
                "target_count": len(target.get("holdings") or []),
                "target_rebuilt": rebuilt,
            }
        )

        # ── 阶段一：每日差量调仓（每日一次；失败或新批次到达可重试/重建）──
        if not daily_ok:
            plan = build_daily_orders(
                target=target,
                positions=positions,
                cash=cash,
                policy=policy,
                ranked_lookup=ranked_lookup,
                total_asset=total_asset,
            )
            orders = [o for o in plan["sell_orders"] + plan["buy_orders"]]
            if orders:
                return await self._submit(
                    smart_decision_service=smart_decision_service,
                    manual_execution_service=manual_execution_service,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    model_id=model_id,
                    run_id=run_id,
                    strategy_id=strategy_id,
                    strategy_name=strategy_name,
                    trade_date=trade_date,
                    prediction_date=pred_date,
                    purpose="daily_rebalance",
                    plan=plan,
                    regime_key=regime_key,
                    target_exposure=baseline_exposure,
                    policy=policy,
                    now=moment,
                    existing_intents=intent_rows,
                    action=action,
                    idem_suffix=(
                        f":reset{moment.strftime('%Y%m%d%H%M')}" if account_reset else ""
                    ),
                )
            if rebuilt:
                if not daily_marked:
                    marked = dict(policy)
                    marked["daily_checked"] = trade_date
                    await smart_decision_persistence.save_robot_target(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        trade_date=trade_date,
                        model_id=model_id,
                        run_id=run_id,
                        strategy_id=strategy_id,
                        regime=regime_key,
                        target_exposure=baseline_exposure,
                        policy=marked,
                        holdings=target["holdings"],
                    )
                await self._safe_journal(
                    smart_decision_service,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    regime=regime_key,
                    decision="HOLD",
                    plan=plan,
                    purpose="daily_rebalance",
                    preview_hash=_plan_hash(trade_date=trade_date, purpose="daily", orders=plan),
                    prediction_date=pred_date,
                    strategy_name=strategy_name,
                    note="机器人每日调仓：当前持仓与目标一致，无需调仓",
                    moment=moment,
                )

        # ── 阶段二：盘中控仓/加仓（口径=当日目标敞口，不做大盘择时）──
        live_exposure = baseline_exposure
        saved_holdings = list(target.get("holdings") or [])
        live_plan = build_intraday_orders(
            holdings=saved_holdings,
            positions=positions,
            cash=cash,
            total_asset=total_asset,
            exposure=live_exposure,
            policy=policy,
            intents=intent_rows,
            now=moment,
        )
        if live_plan["sell_orders"] or live_plan["buy_orders"]:
            return await self._submit(
                smart_decision_service=smart_decision_service,
                manual_execution_service=manual_execution_service,
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=model_id,
                run_id=run_id,
                strategy_id=strategy_id,
                strategy_name=strategy_name,
                trade_date=trade_date,
                prediction_date=pred_date,
                purpose="intraday",
                plan=live_plan,
                regime_key=regime_key,
                target_exposure=live_exposure,
                policy=policy,
                now=moment,
                existing_intents=intent_rows,
                action=action,
            )

        action.update(
            {
                "action": "holding",
                "decision": "HOLD",
                "headline": f"盘中巡检：持仓偏离目标均在阈值内/受冷却限制（目标敞口 {live_exposure * 100:.0f}%）",
            }
        )
        return action

    async def overview(
        self,
        *,
        tenant_id: str,
        user_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """决策中心「机器人」面板：目标组合、当前仓位、回撤档位、今日意图与最近任务。"""
        from .manual_execution_service import (
            _normalize_positions,
            manual_execution_service,
        )

        moment = now or _now()
        today = moment.date().isoformat()

        stored = await smart_decision_persistence.get_config(
            tenant_id=tenant_id, user_id=user_id
        ) or {}
        stored_config = stored.get("config") or {}
        cfg = engine.normalize_config(stored_config)
        robot_enabled = bool(stored_config.get("robot_enabled", True))
        policy = normalize_policy(stored_config, {}, cfg)

        target = await smart_decision_persistence.get_robot_target(
            tenant_id=tenant_id, user_id=user_id, trade_date=today
        )
        target_is_today = target is not None
        if not target:
            target = await smart_decision_persistence.get_latest_robot_target(
                tenant_id=tenant_id, user_id=user_id
            )
        target_policy = (target or {}).get("policy_json") or {}
        if target_policy:
            merged = dict(policy)
            merged.update({k: v for k, v in target_policy.items() if v is not None})
            policy = merged

        account = None
        try:
            account = await manual_execution_service._load_simulation_account_snapshot(
                tenant_id=tenant_id, user_id=user_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("robot overview account failed: %s", exc)
        account = account or {}
        positions = _normalize_positions(account.get("positions"))
        total_asset = _f(account.get("total_asset"), 0.0)
        cash = _f(account.get("available_cash") or account.get("cash"), 0.0)
        market_value = _f(account.get("market_value"), 0.0)
        if market_value <= 0:
            market_value = sum(_f(p.get("market_value"), 0.0) for p in positions.values())
        exposure_now = (market_value / total_asset) if total_asset > 0 else 0.0

        drawdown = await _load_account_drawdown(tenant_id, user_id, total_asset)
        dd_trigger = _f(policy.get("dd_trigger"), 0.12)
        dd_stop = _f(policy.get("dd_stop"), 0.18)
        if drawdown >= dd_stop:
            dd_tier, dd_label = "stop", f"回撤≥{dd_stop * 100:.0f}% 降档至 {_f(policy.get('dd_stop_cut'), 0.4) * 100:.0f}%"
        elif drawdown >= dd_trigger:
            dd_tier, dd_label = "cut", f"回撤≥{dd_trigger * 100:.0f}% 降档至 {_f(policy.get('dd_cut'), 0.7) * 100:.0f}%"
        else:
            dd_tier, dd_label = "normal", "正常档（满仓）"
        target_exposure = exposure_for_drawdown(policy, drawdown)

        open_dates = await _load_open_dates(tenant_id, user_id)
        hold_days = _i(policy.get("hold_days"), 5)
        holdings_out: list[dict[str, Any]] = []
        for item in list((target or {}).get("holdings_json") or []):
            sym = _sym(item.get("symbol"))
            pos = positions.get(sym) or {}
            current_value = _f(pos.get("market_value"), 0.0)
            target_amount = _f(item.get("target_amount"), 0.0)
            opened = open_dates.get(sym) or item.get("opened")
            held_days = engine.weekdays_between(opened, today) if opened else 0
            drift = (current_value / target_amount - 1.0) if target_amount > 0 else None
            holdings_out.append(
                {
                    "symbol": sym,
                    "name": item.get("name") or pos.get("name") or "",
                    "rank": item.get("rank"),
                    "score": item.get("score"),
                    "target_amount": round(target_amount, 2),
                    "current_value": round(current_value, 2),
                    "current_volume": _i(pos.get("volume"), 0),
                    "available_volume": _i(pos.get("available_volume"), 0),
                    "weight_pct": round(current_value / total_asset * 100, 2) if total_asset > 0 else 0.0,
                    "drift_pct": round(drift * 100, 2) if drift is not None else None,
                    "opened": opened,
                    "held_days": held_days,
                    "expired": bool(opened) and held_days >= hold_days,
                    "is_new": bool(item.get("is_new")),
                }
            )
        holdings_out.sort(key=lambda x: (_i(x.get("rank"), 9999), x["symbol"]))

        intents: list[dict[str, Any]] = []
        try:
            for row in await smart_decision_persistence.list_robot_intents(
                tenant_id=tenant_id, user_id=user_id, trade_date=today
            ):
                created = row.get("created_at")
                intents.append(
                    {
                        "id": row.get("id"),
                        "purpose": row.get("purpose"),
                        "side": row.get("side"),
                        "symbol": row.get("symbol"),
                        "quantity": _i(row.get("quantity"), 0),
                        "price": _f(row.get("price"), 0.0),
                        "notional": _f(row.get("notional"), 0.0),
                        "status": row.get("status"),
                        "task_status": row.get("task_status") or row.get("status"),
                        "task_id": row.get("task_id"),
                        "created_at": _local_ts(created),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("robot overview intents failed: %s", exc)

        tasks: list[dict[str, Any]] = []
        try:
            tasks = await smart_decision_persistence.list_robot_tasks(
                tenant_id=tenant_id, user_id=user_id, limit=10
            )
            for t in tasks:
                t["created_at"] = _local_ts(t.get("created_at"))
                t["updated_at"] = _local_ts(t.get("updated_at"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("robot overview tasks failed: %s", exc)

        policy_out = {
            "policy_version": _i(policy.get("policy_version"), 1),
            "mode": str(policy.get("mode") or "strategy"),
            "target_positions": _i(policy.get("target_positions"), 20),
            "daily_new_entries": _i(policy.get("daily_new_entries"), 4),
            "hold_days": hold_days,
            "risk_degree": _f(policy.get("risk_degree"), 1.0),
            "weight_by_score": bool(policy.get("weight_by_score", True)),
            "trend_bonus": _f(policy.get("trend_bonus"), 0.0),
            "max_single_weight": _f(policy.get("max_single_weight"), 0.15),
            "intraday_band": _f(policy.get("intraday_band"), 0.2),
            "intraday_min_notional": _f(policy.get("intraday_min_notional"), 2000.0),
            "intraday_cooldown_seconds": _i(policy.get("intraday_cooldown_seconds"), 600),
            "intraday_max_per_symbol": _i(policy.get("intraday_max_per_symbol"), 2),
            "min_order_value": _f(policy.get("min_order_value"), 1000.0),
            "dd_trigger": dd_trigger,
            "dd_cut": _f(policy.get("dd_cut"), 0.7),
            "dd_stop": dd_stop,
            "dd_stop_cut": _f(policy.get("dd_stop_cut"), 0.4),
            "exclude_st": bool(policy.get("exclude_st", True)),
        }

        target_out = None
        if target:
            target_out = {
                "trade_date": str(target.get("trade_date"))[:10],
                "is_today": target_is_today,
                "model_id": target.get("model_id") or "",
                "run_id": target.get("run_id") or "",
                "strategy_id": str(target.get("strategy_id") or ""),
                "regime": target.get("regime") or "",
                "target_exposure": _f(target.get("target_exposure"), target_exposure),
                "target_amount_per_slot": _f(
                    target.get("target_amount_per_slot"),
                    (total_asset * target_exposure / max(1, _i(policy.get("target_positions"), 20))),
                ),
                "count": len(holdings_out),
                "holdings": holdings_out,
                "updated_at": _local_ts(target.get("updated_at")),
            }

        return {
            "enabled": robot_enabled,
            "auto_enabled": bool(cfg.get("auto_enabled", False)),
            "window_open": engine.execution_window_open(moment),
            "server_time": moment.isoformat(),
            "trade_date": today,
            "policy": policy_out,
            "target": target_out,
            "account": {
                "total_asset": round(total_asset, 2),
                "cash": round(cash, 2),
                "market_value": round(market_value, 2),
                "position_count": len(positions),
                "exposure": round(exposure_now, 6),
            },
            "drawdown": {
                "ratio": round(drawdown, 6),
                "tier": dd_tier,
                "label": dd_label,
                "target_exposure": round(target_exposure, 6),
            },
            "intents": intents,
            "tasks": tasks,
        }

    async def _submit(
        self,
        *,
        smart_decision_service: Any,
        manual_execution_service: Any,
        tenant_id: str,
        user_id: str,
        model_id: str,
        run_id: str,
        strategy_id: str,
        strategy_name: str,
        trade_date: str,
        prediction_date: str,
        purpose: str,
        plan: dict[str, Any],
        regime_key: str,
        target_exposure: float,
        policy: dict[str, Any],
        now: datetime,
        existing_intents: list[dict[str, Any]],
        action: dict[str, Any],
        idem_suffix: str = "",
    ) -> dict[str, Any]:
        orders = list(plan.get("sell_orders") or []) + list(plan.get("buy_orders") or [])
        purpose_tag = "daily_rebalance" if purpose == "daily_rebalance" else "intraday"
        n_by_key: dict[str, int] = {}
        for item in existing_intents:
            key = f"{item.get('symbol')}:{item.get('side')}"
            n_by_key[key] = n_by_key.get(key, 0) + 1
        for order in orders:
            symbol = str(order.get("symbol") or "").upper()
            side = str(order.get("side") or "").upper()
            n = n_by_key.get(f"{symbol}:{side}", 0) + 1
            order["dedup_key"] = (
                f"{trade_date}:{purpose_tag}:v{_i(policy.get('policy_version'), 1)}:{symbol}:{side}:{n}"
            )

        preview_hash = _plan_hash(trade_date=trade_date, purpose=purpose, orders=plan)
        try:
            response = await manual_execution_service.submit_robot_plan(
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=model_id,
                run_id=run_id,
                strategy_id=strategy_id,
                trading_mode="SIMULATION",
                sell_orders=plan.get("sell_orders") or [],
                buy_orders=plan.get("buy_orders") or [],
                skipped_items=plan.get("skipped_items") or [],
                plan_meta={
                    "purpose": purpose,
                    "preview_hash": preview_hash,
                    "target_exposure": target_exposure,
                    "policy": policy,
                    "regime": regime_key,
                    "robot": True,
                },
                note=f"智能决策机器人（{'每日调仓' if purpose == 'daily_rebalance' else '盘中控仓'}）",
                task_source=ROBOT_TASK_SOURCE,
                trigger_mode=ROBOT_TRIGGER_MODE,
                idempotency_key=f"robot:{purpose_tag}:{trade_date}:{preview_hash[:16]}{idem_suffix}",
            )
            task_id = str(response.get("task_id") or "")
            await smart_decision_persistence.add_robot_intents(
                tenant_id=tenant_id,
                user_id=user_id,
                trade_date=trade_date,
                purpose=purpose_tag,
                orders=orders,
                task_id=task_id,
                note=str(plan.get("summary") or ""),
            )
            await self._safe_journal(
                smart_decision_service,
                tenant_id=tenant_id,
                user_id=user_id,
                regime=regime_key,
                decision="EXECUTE",
                plan=plan,
                purpose=purpose,
                preview_hash=preview_hash,
                prediction_date=prediction_date,
                strategy_name=strategy_name,
                note=(
                    f"机器人{'每日调仓' if purpose == 'daily_rebalance' else '盘中控仓'}已提交："
                    f"买 {len(plan.get('buy_orders') or [])} 笔 / 卖 {len(plan.get('sell_orders') or [])} 笔"
                ),
                moment=now,
                task_id=task_id,
            )
            action.update(
                {
                    "action": "submitted",
                    "decision": "EXECUTE",
                    "task_id": task_id,
                    "purpose": purpose_tag,
                    "buy_count": len(plan.get("buy_orders") or []),
                    "sell_count": len(plan.get("sell_orders") or []),
                    "buy_amount": round(
                        sum(_f(o.get("estimated_notional"), 0.0) for o in plan.get("buy_orders") or []), 2
                    ),
                    "sell_amount": round(
                        sum(_f(o.get("estimated_notional"), 0.0) for o in plan.get("sell_orders") or []), 2
                    ),
                    "headline": f"机器人{'每日调仓' if purpose == 'daily_rebalance' else '盘中控仓'}："
                    f"买 {len(plan.get('buy_orders') or [])} 笔 / 卖 {len(plan.get('sell_orders') or [])} 笔",
                }
            )
        except Exception as exc:  # noqa: BLE001
            detail = getattr(exc, "detail", None) or str(exc)
            logger.error("robot submit failed: %s", detail, exc_info=False)
            await self._safe_journal(
                smart_decision_service,
                tenant_id=tenant_id,
                user_id=user_id,
                regime=regime_key,
                decision="HOLD",
                plan=plan,
                purpose=purpose,
                preview_hash=preview_hash,
                prediction_date=prediction_date,
                strategy_name=strategy_name,
                note=f"机器人提交失败：{detail}",
                moment=now,
                error=str(detail)[:300],
            )
            action.update(
                {
                    "action": "submit_failed",
                    "decision": "HOLD",
                    "error": str(detail)[:300],
                    "headline": "机器人提交失败，等待下轮重试",
                }
            )
        return action

    async def _safe_journal(
        self,
        smart_decision_service: Any,
        *,
        tenant_id: str,
        user_id: str,
        regime: str,
        decision: str,
        plan: dict[str, Any],
        purpose: str,
        preview_hash: str,
        prediction_date: str,
        strategy_name: str,
        note: str,
        moment: datetime,
        task_id: str | None = None,
        error: str | None = None,
    ) -> None:
        summary = plan.get("summary") or {}
        evaluation = {
            "totals": {
                "buy_count": len(plan.get("buy_orders") or []),
                "sell_count": len(plan.get("sell_orders") or []),
                "skipped_count": len(plan.get("skipped_items") or []),
                "buy_amount": _f(summary.get("estimated_buy_amount"), 0.0),
                "sell_amount": _f(summary.get("estimated_sell_amount"), 0.0),
            }
        }
        try:
            await smart_decision_service._write_journal(
                tenant_id=tenant_id,
                user_id=user_id,
                kind="auto_execute" if task_id else "decision",
                decision=decision,
                regime=regime,
                evaluation=evaluation,
                preview_hash=f"{preview_hash[:16]}:{purpose}",
                prediction_date=prediction_date,
                strategy_name=strategy_name,
                note=note,
                task_id=task_id,
                error=error,
                at=moment,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("robot journal write failed: %s", exc)


smart_decision_robot = SmartDecisionRobot()
