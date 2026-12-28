"""A股模拟撮合器 —— 涨跌停、整手、费用、滑点。

供日线回放使用，与实时模拟盘共用申报股数和滑点取整规则。
所有价格均为不复权实际价格（与 LocalMarketData 的 DailyBar 口径一致）。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date

from backend.services.simulation.services.local_market_data import DailyBar
from backend.services.simulation.services.market_rules import (
    floor_buy_quantity,
    lot_size_for_symbol,
    market_fill_price,
)

logger = logging.getLogger(__name__)

# ── 费用常量 ──────────────────────────────────────────────────────────
_COMMISSION_RATE = 0.0003  # 佣金费率（双向）
_COMMISSION_MIN = 5.0  # 佣金最低 5 元
_STAMP_DUTY_RATE = 0.0005  # 印花税（仅卖出，2023-08-28 降为 0.05%）
_TRANSFER_FEE_RATE = 0.00001  # 过户费（沪深双向，0.001%）
_LOT_SIZE = 100  # A股 1 手 = 100 股


@dataclass(frozen=True)
class MatchConfig:
    """撮合参数（可由前端 SimulationSettings 编辑）。"""

    price_mode: str = "close"  # open / close / vwap
    slippage_bps: float = 5.0  # 滑点（基点）
    commission_rate: float = _COMMISSION_RATE
    commission_min: float = _COMMISSION_MIN
    stamp_duty_rate: float = _STAMP_DUTY_RATE
    transfer_fee_rate: float = _TRANSFER_FEE_RATE
    lot_size: int = _LOT_SIZE


@dataclass
class MatchResult:
    """撮合结果。"""

    success: bool
    fill_price: float = 0.0
    fill_quantity: int = 0
    commission: float = 0.0
    stamp_duty: float = 0.0
    transfer_fee: float = 0.0
    total_fee: float = 0.0
    reason: str = ""


def execution_base_price(bar: DailyBar, mode: str, *, fallback_to_close: bool = True) -> float:
    price = {"vwap": bar.vwap, "open": bar.open}.get(mode, bar.close)
    if fallback_to_close and not price > 0:
        return bar.close
    return price


def compute_fees(
    quantity: int,
    price: float,
    side: str,
    cfg: MatchConfig,
) -> tuple[float, float, float, float]:
    """计算 A 股三项费用。返回 (commission, stamp_duty, transfer_fee, total_fee)。"""
    if (
        not isinstance(quantity, int)
        or isinstance(quantity, bool)
        or quantity <= 0
        or isinstance(price, bool)
        or not isinstance(price, (int, float))
        or not math.isfinite(price)
        or price <= 0
        or side not in {"buy", "sell"}
        or not _valid_fee_config(cfg)
    ):
        raise ValueError("费用计算参数无效")
    try:
        gross = quantity * price
    except OverflowError as exc:
        raise ValueError("成交金额非有限值") from exc
    if not math.isfinite(gross):
        raise ValueError("成交金额非有限值")
    commission = max(gross * cfg.commission_rate, cfg.commission_min)
    stamp_duty = gross * cfg.stamp_duty_rate if side == "sell" else 0.0
    transfer_fee = gross * cfg.transfer_fee_rate
    total_fee = commission + stamp_duty + transfer_fee
    if not all(math.isfinite(value) for value in (commission, stamp_duty, transfer_fee, total_fee)):
        raise ValueError("成交费用非有限值")
    return commission, stamp_duty, transfer_fee, total_fee


def _valid_fee_config(cfg: MatchConfig) -> bool:
    values = (
        cfg.slippage_bps,
        cfg.commission_rate,
        cfg.commission_min,
        cfg.stamp_duty_rate,
        cfg.transfer_fee_rate,
    )
    return all(
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value >= 0
        for value in values
    )


def match_order(
    side: str,
    quantity: int,
    bar: DailyBar,
    cfg: MatchConfig,
    available_volume: float | None = None,
) -> MatchResult:
    """对单笔订单执行 A 股撮合规则。

    Args:
        side: "buy" / "sell"
        quantity: 委托数量（股）
        bar: 当日行情（不复权）
        cfg: 撮合参数
        available_volume: T+1 可卖量（仅 sell 时需要）
    """
    if side not in {"buy", "sell"}:
        return MatchResult(success=False, reason="INVALID_SIDE")
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
        return MatchResult(success=False, reason="INVALID_QUANTITY")
    if not _valid_fee_config(cfg):
        return MatchResult(success=False, reason="INVALID_CONFIG")

    # ── 停牌 ──
    if bar.suspended:
        return MatchResult(success=False, reason="SUSPENDED")

    # ── 执行价格 ──
    base_price = execution_base_price(bar, cfg.price_mode)
    if not math.isfinite(base_price) or base_price <= 0:
        return MatchResult(success=False, reason="INVALID_PRICE")

    if (
        (not math.isfinite(bar.limit_up) and bar.limit_up != math.inf)
        or not math.isfinite(bar.limit_down)
        or (math.isfinite(bar.limit_up) and bar.limit_up <= 0)
        or bar.limit_down < 0
    ):
        return MatchResult(success=False, reason="INVALID_PRICE")

    # ── 涨跌停 ──
    # Daily OHLC bars do not show whether the limit was reached later in the
    # session. Judge the fill against the selected execution price: otherwise
    # an opening-price order is incorrectly rejected because the stock closed
    # at limit-up/down after the opening fill window.
    if side == "buy" and math.isfinite(bar.limit_up) and base_price >= bar.limit_up:
        return MatchResult(success=False, reason="LIMIT_UP")
    if side == "sell" and bar.limit_down > 0 and base_price <= bar.limit_down:
        return MatchResult(success=False, reason="LIMIT_DOWN")

    # ── T+1 可卖量 ──
    if side == "sell" and available_volume is not None:
        if (
            isinstance(available_volume, bool)
            or not isinstance(available_volume, (int, float))
            or not math.isfinite(available_volume)
            or available_volume < 0
        ):
            return MatchResult(success=False, reason="INVALID_AVAILABLE_VOLUME")
        if quantity > available_volume:
            return MatchResult(
                success=False,
                reason=f"INSUFFICIENT_AVAILABLE_VOLUME:{available_volume:.0f}",
            )

    # ── 整手 ──
    lot_size = max(1, int(lot_size_for_symbol(bar.symbol) or cfg.lot_size or _LOT_SIZE))
    if side == "buy":
        fill_qty = floor_buy_quantity(bar.symbol, quantity, lot_size)
        if fill_qty <= 0:
            return MatchResult(success=False, reason="BELOW_LOT_SIZE")
    else:
        # 卖出允许清仓零头（不满一手也可以卖完）
        fill_qty = quantity

    # ── 成交价 + 滑点 ──
    fill_price = market_fill_price(
        base_price, side, cfg.slippage_bps, bar.limit_up, bar.limit_down
    )

    # ── 费用 ──
    try:
        commission, stamp_duty, transfer_fee, total_fee = compute_fees(
            fill_qty, fill_price, side, cfg
        )
    except ValueError:
        return MatchResult(success=False, reason="INVALID_NOTIONAL")

    return MatchResult(
        success=True,
        fill_price=fill_price,
        fill_quantity=fill_qty,
        commission=commission,
        stamp_duty=stamp_duty,
        transfer_fee=transfer_fee,
        total_fee=total_fee,
    )
