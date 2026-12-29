from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import text

from backend.shared.database_manager_v2 import get_session
from backend.shared.stock_utils import StockCodeUtil

from . import smart_decision_engine as engine
from .smart_decision_persistence import smart_decision_persistence

logger = logging.getLogger(__name__)

ROBOT_TASK_SOURCE = "smart_decision_robot"
ROBOT_TRIGGER_MODE = "auto"

DEFAULT_POLICY: dict[str, Any] = {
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
}


def _now() -> datetime:
    return datetime.now(engine.CN_TZ)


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
    ):
        if raw.get(key) is not None:
            policy[key] = _f(raw.get(key), DEFAULT_POLICY[key])
    policy["max_single_weight"] = _f(
        raw.get("max_single_weight"), _f(cfg.get("max_single_weight"), 0.15)
    )
    policy["exclude_st"] = bool(cfg.get("exclude_st", True))
    policy["exposure_tolerance"] = _f(cfg.get("exposure_tolerance"), 0.1)
    return policy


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
) -> dict[str, Any]:
    """生成当日目标组合：在目标池内且未到期的保留；到期/掉榜的卖出；空位按排名补新。"""
    n = int(policy["target_positions"])
    hold_days = int(policy["hold_days"])
    daily_new = int(policy["daily_new_entries"])
    rank_map = {r["symbol"]: r for r in ranked}
    top_set = {r["symbol"] for r in ranked[:n]}

    kept: list[dict[str, Any]] = []
    sold: list[dict[str, Any]] = []
    for symbol, pos in positions.items():
        sym = _sym(symbol)
        if _f(pos.get("volume"), 0.0) <= 0:
            continue
        opened = open_dates.get(sym)
        held_days = engine.weekdays_between(opened, today) if opened else 0
        expired = bool(opened) and held_days >= hold_days
        in_target = sym in top_set
        info = rank_map.get(sym) or {}
        if in_target and not expired:
            kept.append(
                {
                    "symbol": sym,
                    "name": pos.get("name") or info.get("name") or "",
                    "rank": info.get("rank"),
                    "score": info.get("score"),
                    "opened": opened,
                    "held_days": held_days,
                }
            )
        else:
            reason = "到期换仓(T+{})".format(hold_days) if expired else "掉出目标池"
            sold.append({"symbol": sym, "reason": reason, "held_days": held_days})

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
            }
        )

    targets = kept + new_targets
    per_slot = (total_asset * exposure / n) if n > 0 else 0.0
    max_single = total_asset * _f(policy.get("max_single_weight"), 0.15)
    per_slot = min(per_slot, max_single) if max_single > 0 else per_slot
    for item in targets:
        item["target_amount"] = round(max(0.0, per_slot), 2)

    return {
        "trade_date": trade_date,
        "exposure": round(exposure, 6),
        "target_positions": n,
        "daily_new_entries": daily_new,
        "hold_days": hold_days,
        "target_amount_per_slot": round(max(0.0, per_slot), 2),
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
    """每日差量调仓：卖到期/掉榜，买低配/新进，再按目标敞口与现金约束裁剪。"""
    band = _f(policy.get("rebalance_band"), 0.12)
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

    # 2) 目标持仓：低配（新进/加仓）买入，超配减仓
    buy_candidates: list[dict[str, Any]] = []
    holdings_sorted = sorted(target.get("holdings") or [], key=lambda x: (_i(x.get("rank"), 9999), x["symbol"]))
    for item in holdings_sorted:
        symbol = _sym(item["symbol"])
        pos = positions.get(symbol)
        info = ranked_lookup.get(symbol) or {}
        price = _order_price(symbol, _f(info.get("expected_price"), 0.0), pos)
        desired = _f(item.get("target_amount"), 0.0)
        if price <= 0 or desired <= 0:
            continue
        per_symbol_price[symbol] = price
        current_value = _f(pos.get("market_value"), 0.0) if pos else 0.0
        if pos is None:
            buy_candidates.append(
                {
                    "symbol": symbol,
                    "name": item.get("name") or info.get("name") or "",
                    "price": price,
                    "amount": desired,
                    "score": _f(info.get("score"), 0.0),
                    "rank": _i(item.get("rank"), 9999),
                    "reason": f"机器人调仓：新进目标持仓（排名 {item.get('rank')}）",
                    "fusion_score": _f(info.get("score"), 0.0),
                    "current_value": 0.0,
                }
            )
            continue
        if current_value < desired * (1.0 - band):
            buy_candidates.append(
                {
                    "symbol": symbol,
                    "name": item.get("name") or pos.get("name") or "",
                    "price": price,
                    "amount": desired - current_value,
                    "score": _f(info.get("score"), 0.0),
                    "rank": _i(item.get("rank"), 9999),
                    "reason": "机器人调仓：补足目标权重",
                    "fusion_score": _f(info.get("score"), 0.0),
                    "current_value": current_value,
                }
            )
        elif current_value > desired * (1.0 + band):
            available = _i(pos.get("available_volume"), 0)
            if available <= 0:
                skipped.append(
                    {
                        "symbol": symbol,
                        "action": "SELL",
                        "reason": "超配减仓，但 T+1 锁定不可卖",
                        "source": "robot",
                    }
                )
                continue
            lot = _board_lot(symbol)
            qty = min(available, _floor_lot((current_value - desired) / price, lot))
            if qty <= 0:
                continue
            notional = round(qty * price, 2)
            if notional < min_order_value:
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
                    "reason": "机器人调仓：超配减仓回到目标权重",
                    "fusion_score": _f(info.get("score"), 0.0),
                }
            )
            est_sell_proceeds += max(notional - _fee(notional, True), 0.0)
            sell_notional += notional
            post_sell_mv = max(0.0, current_market_value - sell_notional)
            buy_room = max(0.0, target_value - post_sell_mv)
            active_cash = max(0.0, min(cash + est_sell_proceeds, buy_room))

    # 3) 买单按排名优先分配现金（卖单已先行回款）
    buy_orders: list[dict[str, Any]] = []
    remaining = active_cash
    for cand in sorted(buy_candidates, key=lambda c: (c["rank"], c["symbol"])):
        symbol = cand["symbol"]
        price = cand["price"]
        lot = _board_lot(symbol)
        allow = min(remaining, cand["amount"])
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
        if notional < min_order_value and _i((positions.get(symbol) or {}).get("volume"), 0) == 0:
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
        pos = positions.get(symbol)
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
                "current_volume": _i((pos or {}).get("volume"), 0),
                "current_market_value": round(_f(cand.get("current_value"), 0.0), 2),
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
    """盘中控仓/加仓：按目标金额漂移小步买卖；环境降档时先减超配。"""
    n = max(1, int(policy["target_positions"]))
    band = _f(policy.get("intraday_band"), 0.20)
    min_notional = max(_f(policy.get("intraday_min_notional"), 2000.0), _f(policy.get("min_order_value"), 1000.0))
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
                    "reason": f"机器人盘中控仓：仓位超过环境目标 {exposure * 100:.0f}%，减仓",
                    "fusion_score": _f(item.get("score"), 0.0),
                }
            )
            excess -= notional
            est_proceeds += max(notional - _fee(notional, True), 0.0)
            sold_symbols.add(symbol)

    # 2) 单票漂移：低配加仓 / 超配减仓（按降仓后剩余目标持仓数均分目标敞口）
    remaining_targets = [
        h for h in (holdings or [])
        if _sym(h.get("symbol")) in positions and _sym(h.get("symbol")) not in sold_symbols
    ]
    denom = max(1, len(remaining_targets))
    per_slot = (total_asset * exposure / denom) if exposure > 0 else 0.0
    max_single = total_asset * _f(policy.get("max_single_weight"), 0.15)
    if max_single > 0 and exposure > 0:
        per_slot = min(per_slot, max_single)
    if exposure > 0 and per_slot > 0:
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
                if notional < min_notional:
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
                        "reason": f"机器人盘中加仓：低于目标权重 {band * 100:.0f}% 阈值，补足至目标金额",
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
                        "current_market_value": round(current_value, 2),
                        "reason": f"机器人盘中控仓：高于目标权重 {band * 100:.0f}% 阈值，减回目标金额",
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
        regime_daily = await smart_decision_service.build_regime(cfg, realtime=False)
        if not regime_daily:
            action["action"] = "error"
            action["headline"] = "行情不足，无法计算市场环境"
            return action
        baseline_exposure = _f(regime_daily.get("exposure_target"), 0.0)
        regime_key = str(regime_daily.get("regime") or "shock")

        st_symbols = (
            await asyncio.to_thread(smart_decision_service._load_st_symbols)
            if policy.get("exclude_st")
            else None
        )
        ranked = _rank_signals(
            signal_rows, exclude_st=bool(policy.get("exclude_st")), st_symbols=st_symbols
        )
        ranked_lookup = {r["symbol"]: r for r in ranked}
        positions = {_sym(k): v for k, v in _normalize_positions(account.get("positions")).items()}
        open_dates = await _load_open_dates(tenant_id, user_id)
        cash = _f(account.get("available_cash") or account.get("cash"), 0.0)
        total_asset = _f(account.get("total_asset"), 0.0)

        saved = await smart_decision_persistence.get_robot_target(
            tenant_id=tenant_id, user_id=user_id, trade_date=trade_date
        )
        intent_rows = await smart_decision_persistence.list_robot_intents(
            tenant_id=tenant_id, user_id=user_id, trade_date=trade_date
        )
        daily_ok = any(
            str(i.get("purpose")) == "daily_rebalance"
            and str(i.get("task_status") or "") not in {"failed", "cancelled"}
            for i in intent_rows
        )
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
            )
            if not saved or str(saved.get("run_id") or "") != run_id:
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
                )
            if rebuilt:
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

        # ── 阶段二：盘中控仓/加仓（实时环境风险只降不升）──
        regime_live = await smart_decision_service.build_regime(cfg, realtime=True)
        live_exposure = baseline_exposure
        if regime_live:
            live_exposure = min(
                baseline_exposure, _f(regime_live.get("exposure_target"), baseline_exposure)
            )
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
            order["dedup_key"] = f"{trade_date}:{purpose_tag}:{symbol}:{side}:{n}"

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
                idempotency_key=f"robot:{purpose_tag}:{trade_date}:{preview_hash[:16]}",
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
