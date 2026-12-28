"""A-share margin and short-selling ledger for long_short_topk Pandas backtests.

Accounting invariants (realistic cash-collateralized A-share short account):
- Short sale proceeds are frozen as collateral (``frozen_proceeds``), not spent
  as free cash to buy additional longs.
- Total account equity is ``free_cash + long_market_value + frozen_proceeds - short_market_value``.
  Opening a short with zero fees and zero slippage leaves equity strictly invariant.
- Borrow fee accrues daily on ``ACT/365`` against short market value.
- Maintenance collateral ratio is ``(free_cash + long_mv + frozen_proceeds) / short_mv``.
  Falling below ``maintenance_ratio`` (default ``1.30``) emits forced-cover actions.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any


@dataclass
class ShortPosition:
    symbol: str
    qty: int
    entry_price: float
    opened_on: date
    frozen_proceeds: float
    entry_fee: float = 0.0
    accrued_borrow_fee: float = 0.0
    last_price: float = 0.0

    def market_value(self, price: float | None = None) -> float:
        px = float(price if price is not None and math.isfinite(price) and price > 0 else self.last_price)
        return max(0.0, px) * max(0, self.qty)


@dataclass
class MarginLedger:
    borrow_rate: float = 0.08
    financing_rate: float = 0.08
    maintenance_ratio_threshold: float = 1.30
    positions: dict[str, ShortPosition] = field(default_factory=dict)
    total_borrow_fee: float = 0.0
    total_financing_fee: float = 0.0
    forced_cover_events: list[dict[str, Any]] = field(default_factory=list)
    _last_accrual_date: date | None = None

    def open_short(
        self,
        *,
        symbol: str,
        qty: int,
        fill_price: float,
        fee: float,
        trade_date: date,
    ) -> float:
        """Open/add a short position; returns change in free cash (``-fee``)."""
        if qty <= 0 or not math.isfinite(fill_price) or fill_price <= 0:
            return 0.0
        gross = fill_price * qty
        existing = self.positions.get(symbol)
        if existing is None:
            self.positions[symbol] = ShortPosition(
                symbol=symbol,
                qty=qty,
                entry_price=fill_price,
                opened_on=trade_date,
                frozen_proceeds=gross,
                entry_fee=max(0.0, fee),
                last_price=fill_price,
            )
        else:
            new_qty = existing.qty + qty
            existing.entry_price = (existing.frozen_proceeds + gross) / new_qty
            existing.qty = new_qty
            existing.frozen_proceeds += gross
            existing.entry_fee += max(0.0, fee)
            existing.last_price = fill_price
        return -max(0.0, fee)

    def cover_short(
        self,
        *,
        symbol: str,
        qty: int,
        fill_price: float,
        fee: float,
    ) -> tuple[float, float]:
        """Cover short shares; returns ``(free_cash_delta, realized_pnl)``."""
        pos = self.positions.get(symbol)
        if pos is None or pos.qty <= 0 or qty <= 0 or not math.isfinite(fill_price) or fill_price <= 0:
            return 0.0, 0.0
        take = min(qty, pos.qty)
        ratio = take / pos.qty
        released_collateral = pos.frozen_proceeds * ratio
        entry_fee_slice = pos.entry_fee * ratio
        borrow_fee_slice = pos.accrued_borrow_fee * ratio
        cover_cost = fill_price * take + max(0.0, fee)
        cash_delta = released_collateral - cover_cost
        realized_pnl = cash_delta - entry_fee_slice - borrow_fee_slice

        pos.qty -= take
        pos.frozen_proceeds -= released_collateral
        pos.entry_fee -= entry_fee_slice
        pos.accrued_borrow_fee -= borrow_fee_slice
        pos.last_price = fill_price
        if pos.qty <= 0:
            self.positions.pop(symbol, None)
        return cash_delta, realized_pnl

    def accrue_daily(
        self,
        *,
        prices: dict[str, float],
        trade_date: date,
        debit_cash: float = 0.0,
    ) -> float:
        """Accrue ACT/365 borrow and financing fees; returns total cash deducted."""
        if self._last_accrual_date is None:
            self._last_accrual_date = trade_date
            for sym, pos in self.positions.items():
                px = prices.get(sym)
                if px is not None and math.isfinite(px) and px > 0:
                    pos.last_price = float(px)
            return 0.0
        calendar_days = max(0, (trade_date - self._last_accrual_date).days)
        self._last_accrual_date = trade_date
        if calendar_days == 0:
            return 0.0

        day_factor = calendar_days / 365.0
        borrow_cost = 0.0
        for sym, pos in self.positions.items():
            px = prices.get(sym)
            if px is not None and math.isfinite(px) and px > 0:
                pos.last_price = float(px)
            fee = pos.market_value() * max(0.0, self.borrow_rate) * day_factor
            pos.accrued_borrow_fee += fee
            borrow_cost += fee
        financing_cost = max(0.0, debit_cash) * max(0.0, self.financing_rate) * day_factor
        self.total_borrow_fee += borrow_cost
        self.total_financing_fee += financing_cost
        return borrow_cost + financing_cost

    def frozen_total(self) -> float:
        return sum(pos.frozen_proceeds for pos in self.positions.values())

    def short_market_value(self, prices: dict[str, float] | None = None) -> float:
        total = 0.0
        for sym, pos in self.positions.items():
            px = prices.get(sym) if prices is not None else None
            total += pos.market_value(px)
        return total

    def total_equity(
        self,
        *,
        free_cash: float,
        long_mv: float,
        prices: dict[str, float] | None = None,
    ) -> float:
        return free_cash + long_mv + self.frozen_total() - self.short_market_value(prices)

    def maintenance_ratio(
        self,
        *,
        free_cash: float,
        long_mv: float,
        prices: dict[str, float] | None = None,
    ) -> float:
        short_mv = self.short_market_value(prices)
        if short_mv <= 1e-9:
            return math.inf
        collateral = free_cash + long_mv + self.frozen_total()
        return collateral / short_mv

    def symbols_for_forced_cover(
        self,
        *,
        free_cash: float,
        long_mv: float,
        prices: dict[str, float],
        trade_date: date,
    ) -> list[str]:
        ratio = self.maintenance_ratio(
            free_cash=free_cash, long_mv=long_mv, prices=prices
        )
        if ratio >= self.maintenance_ratio_threshold or not self.positions:
            return []
        ordered = sorted(
            self.positions,
            key=lambda s: -self.positions[s].market_value(prices.get(s)),
        )
        self.forced_cover_events.append(
            {
                "date": trade_date.isoformat(),
                "maintenance_ratio": round(ratio, 4),
                "symbols": list(ordered),
            }
        )
        return ordered

    def summary(self) -> dict[str, Any]:
        return {
            "open_short_count": len(self.positions),
            "frozen_proceeds": round(self.frozen_total(), 2),
            "total_borrow_fee": round(self.total_borrow_fee, 4),
            "total_financing_fee": round(self.total_financing_fee, 4),
            "borrow_rate": self.borrow_rate,
            "financing_rate": self.financing_rate,
            "maintenance_ratio_threshold": self.maintenance_ratio_threshold,
            "forced_cover_events": list(self.forced_cover_events),
            "long_short_is_theoretical": False,
        }
