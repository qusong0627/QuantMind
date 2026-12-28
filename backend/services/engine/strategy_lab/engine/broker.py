"""Minimal A-share broker simulator.

Day-2 scope:
- T+1 sell rule (a position acquired today cannot be sold today)
- Per-trade commission, slippage on entry, sell-side tax + transfer fee
- 100-share lot size for A-share (rounded down)
- Order intents (buy/sell/set_position/set_target_holdings) → list of Trade
- Mark-to-market at close

The broker is intentionally engine-agnostic — the runner feeds it a
``DataProvider`` for price/snapshot lookups. Tests use ``InMemoryProvider``.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from ..runner.result_collector import EquityPoint, PositionSnapshot, TradeRecord
from ..sdk.context import Context, OrderIntent
from ..sdk.position import Position
from backend.shared.corporate_action_snapshot import theoretical_factor_multiplier
from backend.shared.corporate_action_math import (
    adjust_lot_cost_for_dividend,
    adjust_lot_for_share_action,
    calculate_corporate_action_effects,
)

logger = logging.getLogger(__name__)

LOT_SIZE = 100  # A-share standard lot


@dataclass
class _Lot:
    """Internal record of a single buy lot — used for FIFO accounting."""

    qty: float
    cost: float
    bought_on: pd.Timestamp


@dataclass
class _Holding:
    symbol: str
    lots: list[_Lot] = field(default_factory=list)
    total_qty: float = 0
    total_cost: float = 0.0
    last_price: float = 0.0
    holding_days: int = 0
    reason: str = ""

    def sellable_qty(self, today: pd.Timestamp) -> int:
        """Whole shares available today; fractional action residue stays in the lot."""
        quantity = sum(lot.qty for lot in self.lots if lot.bought_on < today)
        return max(0, math.floor(quantity + 1e-9))

    def market_value(self) -> float:
        return self.total_qty * self.last_price


class SimpleBroker:
    """Stateless broker — call ``process_day`` once per trading day."""

    def __init__(
        self,
        ctx: Context,
        provider: Any,
        cash: float,
    ) -> None:
        self._ctx = ctx
        self._provider = provider
        self._cash: float = float(cash)
        self._holdings: dict[str, _Holding] = {}
        self._trades: list[TradeRecord] = []
        self._equity_curve: list[EquityPoint] = []
        self._positions_snap: list[PositionSnapshot] = []
        self._initial_cash = float(cash)
        # Active risk rules per-symbol (registered via ctx.set_stop_loss/...)
        self._stop_loss: dict[str, float] = {}
        self._take_profit: dict[str, float] = {}
        self._max_hold_days: dict[str, int] = {}
        self._account_stop_loss: float | None = None
        self._account_halted: bool = False

    # ------------------------------------------------------------------
    # Pricing helpers
    # ------------------------------------------------------------------
    def _close(self, symbol: str, today: pd.Timestamp) -> float | None:
        try:
            s = self._provider.history(
                symbol=symbol, n=1, field="close", today=today
            )
        except Exception as e:
            logger.debug("history fetch failed %s @ %s: %s", symbol, today, e)
            return None
        if s is None or len(s) == 0:
            return None
        try:
            v = float(s.iloc[-1])
        except Exception:
            return None
        if math.isnan(v) or math.isinf(v) or v <= 0:
            return None
        return v

    def _benchmark_close(self, today: pd.Timestamp) -> float | None:
        try:
            s = self._provider.benchmark_history(self._ctx.benchmark, 1, today)
        except Exception:
            return None
        if s is None or len(s) == 0:
            return None
        try:
            return float(s.iloc[-1])
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Order resolution
    # ------------------------------------------------------------------
    def _lot_size(self, symbol: str) -> int:
        return LOT_SIZE

    def _qty_for_weight(
        self, weight: float, price: float, equity: float, *, symbol: str | None = None
    ) -> int:
        if price <= 0 or weight <= 0:
            return 0
        target_value = equity * weight
        raw_qty = int(target_value // price)
        lot_size = self._lot_size(symbol or "")
        return (raw_qty // lot_size) * lot_size

    def _execute_buy(
        self,
        symbol: str,
        qty: int,
        price: float,
        today: pd.Timestamp,
        reason: str,
        detail: dict[str, Any],
    ) -> None:
        if qty <= 0 or price <= 0:
            return
        slipped = price * (1 + self._ctx.slippage)
        gross = slipped * qty
        commission = max(gross * self._ctx.commission, 0.0)
        cost = gross + commission
        if cost > self._cash + 1e-6:
            # Cap qty downward to lot multiple that fits
            max_qty = int(self._cash // (slipped * (1 + self._ctx.commission)))
            qty = (max_qty // LOT_SIZE) * LOT_SIZE
            if qty <= 0:
                return
            gross = slipped * qty
            commission = max(gross * self._ctx.commission, 0.0)
            cost = gross + commission
        self._cash -= cost
        h = self._holdings.setdefault(symbol, _Holding(symbol=symbol))
        h.lots.append(_Lot(qty=qty, cost=cost, bought_on=today))
        h.total_qty += qty
        h.total_cost += cost
        h.last_price = price
        h.reason = reason or h.reason
        self._trades.append(
            TradeRecord(
                date=today.strftime("%Y-%m-%d"),
                symbol=symbol,
                direction="BUY",
                price=slipped,
                qty=qty,
                reason=reason,
                detail=dict(detail),
            )
        )

    def _execute_sell(
        self,
        symbol: str,
        qty: int,
        price: float,
        today: pd.Timestamp,
        reason: str,
        detail: dict[str, Any],
    ) -> None:
        h = self._holdings.get(symbol)
        if h is None or h.total_qty <= 0 or qty <= 0 or price <= 0:
            return
        sellable = h.sellable_qty(today)
        qty = min(qty, sellable)
        if qty <= 0:
            return
        slipped = price * (1 - self._ctx.slippage)
        gross = slipped * qty
        commission = max(gross * self._ctx.commission, 0.0)
        tax = gross * self._ctx.tax_sell
        transfer = gross * self._ctx.transfer_fee
        proceeds = gross - commission - tax - transfer
        # FIFO consume lots, but only those bought before today (T+1)
        remaining = qty
        cost_basis_consumed = 0.0
        new_lots: list[_Lot] = []
        for lot in h.lots:
            if remaining <= 0 or lot.bought_on >= today:
                new_lots.append(lot)
                continue
            take = min(lot.qty, remaining)
            cost_basis_consumed += (lot.cost / lot.qty) * take if lot.qty > 0 else 0.0
            remaining -= take
            if take < lot.qty:
                new_lots.append(
                    _Lot(qty=lot.qty - take, cost=lot.cost - (lot.cost / lot.qty) * take, bought_on=lot.bought_on)
                )
        h.lots = new_lots
        h.total_qty -= qty
        h.total_cost -= cost_basis_consumed
        if h.total_qty <= 0:
            self._holdings.pop(symbol, None)
        self._cash += proceeds
        pnl = proceeds - cost_basis_consumed
        self._trades.append(
            TradeRecord(
                date=today.strftime("%Y-%m-%d"),
                symbol=symbol,
                direction="SELL",
                price=slipped,
                qty=qty,
                reason=reason,
                detail=dict(detail),
                pnl=pnl,
            )
        )

    # ------------------------------------------------------------------
    # Per-day pipeline
    # ------------------------------------------------------------------
    def _equity_now(self, today: pd.Timestamp) -> float:
        mv = 0.0
        for h in self._holdings.values():
            p = self._close(h.symbol, today)
            if p is not None:
                h.last_price = p
            mv += h.market_value()
        return self._cash + mv

    def _resolve_orders(
        self,
        orders: list[OrderIntent],
        today: pd.Timestamp,
    ) -> list[tuple[str, str, int, float, str, dict[str, Any]]]:
        """Translate OrderIntent objects into concrete (side, symbol, qty, price, reason, detail) tuples."""
        equity = self._equity_now(today)
        resolved: list[tuple[str, str, int, float, str, dict[str, Any]]] = []
        for o in orders:
            if o.side == "set_target_holdings":
                if not o.targets:
                    continue
                weight = 1.0 / len(o.targets)
                # Sell anything not in target list
                for sym in list(self._holdings.keys()):
                    if sym not in o.targets:
                        h = self._holdings[sym]
                        sellable = h.sellable_qty(today)
                        if sellable > 0:
                            price = self._close(sym, today)
                            if price is not None:
                                resolved.append(
                                    ("sell", sym, sellable, price, o.reason or "rebalance", dict(o.detail))
                                )
                # Then buy missing targets
                for sym in o.targets:
                    price = self._close(sym, today)
                    if price is None:
                        continue
                    cur = self._holdings.get(sym)
                    cur_value = cur.market_value() if cur else 0.0
                    target_value = equity * weight
                    delta = target_value - cur_value
                    lot_size = self._lot_size(sym)
                    if delta > price * lot_size:
                        raw_qty = int(delta // price)
                        qty = (raw_qty // lot_size) * lot_size
                        if qty > 0:
                            resolved.append(
                                ("buy", sym, qty, price, o.reason or "rebalance", dict(o.detail))
                            )
                continue
            if o.side == "set_position":
                price = self._close(o.symbol, today)
                if price is None:
                    continue
                target_qty = self._qty_for_weight(
                    o.weight or 0.0, price, equity, symbol=o.symbol
                )
                cur_qty = self._holdings[o.symbol].total_qty if o.symbol in self._holdings else 0
                delta = target_qty - cur_qty
                if delta > 0:
                    resolved.append(("buy", o.symbol, delta, price, o.reason, dict(o.detail)))
                elif delta < 0:
                    resolved.append(("sell", o.symbol, -delta, price, o.reason, dict(o.detail)))
                continue
            if o.side == "buy":
                price = self._close(o.symbol, today)
                if price is None:
                    continue
                if o.qty is not None:
                    lot_size = self._lot_size(o.symbol)
                    qty = (int(o.qty) // lot_size) * lot_size
                else:
                    qty = self._qty_for_weight(
                        o.weight or 0.0, price, equity, symbol=o.symbol
                    )
                if qty > 0:
                    resolved.append(("buy", o.symbol, qty, price, o.reason, dict(o.detail)))
                continue
            if o.side == "sell":
                price = self._close(o.symbol, today)
                if price is None:
                    continue
                h = self._holdings.get(o.symbol)
                if h is None:
                    continue
                if o.all:
                    qty = h.sellable_qty(today)
                elif o.qty is not None:
                    qty = min(int(o.qty), h.sellable_qty(today))
                elif o.weight is not None:
                    qty = int(h.total_qty * o.weight)
                    lot_size = self._lot_size(o.symbol)
                    qty = (qty // lot_size) * lot_size
                    qty = min(qty, h.sellable_qty(today))
                else:
                    qty = 0
                if qty > 0:
                    resolved.append(("sell", o.symbol, qty, price, o.reason, dict(o.detail)))
        return resolved

    # ------------------------------------------------------------------
    # Risk rules
    # ------------------------------------------------------------------
    def register_risk_rules(self, rules: list[Any]) -> None:
        """Absorb RiskRule objects drained from ctx for the day.

        Stores them on the broker; auto-sells trigger at the start of the
        next ``process_day`` call before user orders.
        """
        for rule in rules:
            kind = getattr(rule, "kind", None)
            sym = getattr(rule, "symbol", None)
            value = getattr(rule, "value", None)
            if kind == "stop_loss" and sym is not None:
                self._stop_loss[sym] = float(value)
            elif kind == "take_profit" and sym is not None:
                self._take_profit[sym] = float(value)
            elif kind == "max_holding_days" and sym is not None:
                self._max_hold_days[sym] = int(value)
            elif kind == "account_stop_loss":
                self._account_stop_loss = float(value)

    def _enforce_risk(self, today: pd.Timestamp) -> list[tuple[str, str, int, float, str, dict[str, Any]]]:
        """Return forced-sell orders for any holding that breached a rule.

        Sells use today's close as the trigger price; subject to T+1 (sellable_qty).
        """
        if self._account_halted:
            return []
        forced: list[tuple[str, str, int, float, str, dict[str, Any]]] = []

        # Account-level stop loss check first
        if self._account_stop_loss is not None and self._initial_cash > 0:
            equity = self._equity_now(today)
            ret = equity / self._initial_cash - 1
            if ret <= self._account_stop_loss:
                self._account_halted = True
                for sym, h in list(self._holdings.items()):
                    sellable = h.sellable_qty(today)
                    if sellable <= 0:
                        continue
                    price = self._close(sym, today)
                    if price is None:
                        continue
                    forced.append(
                        ("sell", sym, sellable, price, "account_stop_loss",
                         {"account_ret": ret, "threshold": self._account_stop_loss})
                    )
                return forced

        for sym, h in list(self._holdings.items()):
            sellable = h.sellable_qty(today)
            if sellable <= 0:
                continue
            price = self._close(sym, today)
            if price is None or h.total_qty <= 0:
                continue
            avg_cost = h.total_cost / h.total_qty if h.total_qty > 0 else 0.0
            if avg_cost <= 0:
                continue
            ret = price / avg_cost - 1

            sl = self._stop_loss.get(sym)
            tp = self._take_profit.get(sym)
            mhd = self._max_hold_days.get(sym)

            if sl is not None and ret <= sl:
                forced.append(
                    ("sell", sym, sellable, price, "stop_loss",
                     {"ret": ret, "threshold": sl, "avg_cost": avg_cost})
                )
                continue
            if tp is not None and ret >= tp:
                forced.append(
                    ("sell", sym, sellable, price, "take_profit",
                     {"ret": ret, "threshold": tp, "avg_cost": avg_cost})
                )
                continue
            if mhd is not None and h.holding_days >= mhd:
                forced.append(
                    ("sell", sym, sellable, price, "max_holding_days",
                     {"holding_days": h.holding_days, "threshold": mhd})
                )
        return forced

    def process_day(
        self,
        today: pd.Timestamp,
        orders: list[OrderIntent],
        *,
        execute_orders: Callable[[], None] | None = None,
    ) -> None:
        # Increment holding_days for everything held entering today
        for h in self._holdings.values():
            h.holding_days += 1

        # 1) Enforce risk rules first (forced sells take precedence over user orders)
        forced = self._enforce_risk(today)
        forced_symbols = {order[1] for order in forced if order[0] == "sell"}
        for order in forced:
            if order[0] == "sell":
                self._execute_resolved_order(order, today)
        # If a holding was fully closed by risk, drop its rules
        for sym in list(self._stop_loss.keys()):
            if sym not in self._holdings:
                self._stop_loss.pop(sym, None)
        for sym in list(self._take_profit.keys()):
            if sym not in self._holdings:
                self._take_profit.pop(sym, None)
        for sym in list(self._max_hold_days.keys()):
            if sym not in self._holdings:
                self._max_hold_days.pop(sym, None)

        # 2) Resolve and execute user orders (skip if account-halted)
        if not self._account_halted:
            if execute_orders is not None:
                execute_orders()
            else:
                resolved = self._resolve_orders(orders, today)
                # Sells before buys to free up cash
                for side in ("sell", "buy"):
                    for order in resolved:
                        if order[0] == side and order[1] not in forced_symbols:
                            self._execute_resolved_order(order, today)

        # Mark once, after all executions. Include any short collateral and liability.
        equity = self._equity_now(today)
        bench = self._benchmark_close(today)
        self._equity_curve.append(
            EquityPoint(
                date=today.strftime("%Y-%m-%d"),
                value=float(equity),
                benchmark=float(bench) if bench is not None else None,
            )
        )

        # Sync ctx-side positions for next bar
        self._ctx._update_cash_equity(self._cash, equity)
        # Clear ctx positions and re-emit current ones
        for sym in list(self._ctx._positions.keys()):
            if sym not in self._holdings:
                self._ctx._set_position(Position(symbol=sym, qty=0))
        for h in self._holdings.values():
            self._ctx._set_position(
                Position(
                    symbol=h.symbol,
                    qty=h.total_qty,
                    cost=h.total_cost,
                    market_value=h.market_value(),
                    last_price=h.last_price,
                    holding_days=h.holding_days,
                    reason=h.reason,
                )
            )

    def _execute_resolved_order(
        self,
        order: tuple[str, str, int, float, str, dict[str, Any]],
        today: pd.Timestamp,
    ) -> None:
        side, symbol, quantity, price, reason, detail = order
        execute = self._execute_sell if side == "sell" else self._execute_buy
        execute(symbol, quantity, price, today, reason, detail)

    # ------------------------------------------------------------------
    # Result accessors
    # ------------------------------------------------------------------
    @property
    def cash(self) -> float:
        return self._cash

    @property
    def equity(self) -> float:
        return self._cash + sum(h.market_value() for h in self._holdings.values())

    @property
    def trades(self) -> list[TradeRecord]:
        return list(self._trades)

    @property
    def equity_curve(self) -> list[EquityPoint]:
        return list(self._equity_curve)

    def positions_snapshot(self, date: pd.Timestamp) -> list[PositionSnapshot]:
        rows: list[PositionSnapshot] = []
        for h in self._holdings.values():
            mv = h.market_value()
            pnl_pct = 0.0
            if h.total_cost > 0:
                pnl_pct = (mv - h.total_cost) / h.total_cost
            rows.append(
                PositionSnapshot(
                    date=date.strftime("%Y-%m-%d"),
                    symbol=h.symbol,
                    qty=h.total_qty,
                    cost=h.total_cost,
                    market_value=mv,
                    pnl_pct=pnl_pct,
                )
            )
        return rows


class BacktestBroker(SimpleBroker):
    """A-share event broker that delegates fills and fees to ashare_matcher."""

    def __init__(
        self,
        ctx: Context,
        provider: Any,
        cash: float,
        *,
        price_mode: str = "open",
        slippage_bps: float = 5.0,
        commission_rate: float = 0.0003,
        commission_min: float = 5.0,
        stamp_duty_rate: float = 0.0005,
        transfer_fee_rate: float = 0.00001,
        rights_auto_subscribe: bool = True,
    ) -> None:
        super().__init__(ctx=ctx, provider=provider, cash=cash)
        from backend.services.simulation.services.ashare_matcher import MatchConfig

        self._match_config = MatchConfig(
            price_mode=price_mode,
            slippage_bps=slippage_bps,
            commission_rate=commission_rate,
            commission_min=commission_min,
            stamp_duty_rate=stamp_duty_rate,
            transfer_fee_rate=transfer_fee_rate,
        )
        self.rejections: list[dict[str, Any]] = []
        self.order_results: list[dict[str, Any]] = []
        self._reference_date: pd.Timestamp | None = None
        self._ex_references: dict[str, float] = {}
        self._rights_auto_subscribe = bool(rights_auto_subscribe)
        snapshot = getattr(provider, "corporate_action_snapshot", None)
        self._corporate_action_events = tuple(getattr(snapshot, "events", ()) or ())
        self.corporate_action_audit: list[dict[str, Any]] = []
        self._applied_action_ids: set[str] = set()
        self._hfq_cash = float(cash)
        self._hfq_units: dict[str, float] = {}
        self._nav_hfq_curve: list[EquityPoint] = []
        self._nav_hfq_available = True
        self._nav_hfq_unavailable_reason: str | None = None
        self._margin_ledger: Any = None

    def _equity_now(self, today: pd.Timestamp) -> float:
        base_equity = super()._equity_now(today)
        if self._margin_ledger is None:
            return base_equity
        prices = {}
        for sym, pos in self._margin_ledger.positions.items():
            pos.last_price = self._close(sym, today) or pos.last_price
            prices[sym] = pos.last_price
        return self._margin_ledger.total_equity(
            free_cash=self._cash,
            long_mv=base_equity - self._cash,
            prices=prices,
        )

    @property
    def equity(self) -> float:
        value = super().equity
        if self._margin_ledger is not None:
            value += self._margin_ledger.frozen_total() - self._margin_ledger.short_market_value()
        return value

    def margin_snapshot(self) -> dict[str, Any]:
        ledger = self._margin_ledger
        if ledger is None:
            return {}
        return {
            "short_positions": {sym: pos.qty for sym, pos in ledger.positions.items()},
            "long_market_value": sum(h.market_value() for h in self._holdings.values()),
            "frozen_proceeds": ledger.frozen_total(),
            "short_market_value": ledger.short_market_value(),
            "borrow_fee": ledger.total_borrow_fee,
            "financing_fee": ledger.total_financing_fee,
        }

    def enable_margin_ledger(
        self,
        *,
        borrow_rate: float = 0.08,
        financing_rate: float = 0.08,
        maintenance_ratio_threshold: float = 1.30,
    ) -> None:
        from backend.services.engine.strategy_lab.engine.margin_ledger import (
            MarginLedger,
        )

        if self._margin_ledger is None:
            self._disable_analysis_nav("HFQ shadow ledger does not model short liabilities")
            self._margin_ledger = MarginLedger(
                borrow_rate=borrow_rate,
                financing_rate=financing_rate,
                maintenance_ratio_threshold=maintenance_ratio_threshold,
            )

    def process_long_short_topk_day(
        self,
        today: pd.Timestamp,
        ranked: list[str],
        *,
        topk: int,
        short_topk: int,
        n_drop_ratio: float = 0.2,
        rebalance: bool = True,
        max_leverage: float = 2.0,
        max_short_exposure: float = 1.0,
        eligible_shorts: set[str] | None = None,
        long_exposure: float = 1.0,
        short_exposure: float = 1.0,
        borrow_rate: float = 0.08,
        financing_rate: float = 0.08,
    ) -> dict[str, Any]:
        """Execute one A-share long/short TopK rebalance with real margin ledger."""
        from backend.services.simulation.services.ashare_matcher import match_order

        self.enable_margin_ledger(
            borrow_rate=borrow_rate, financing_rate=financing_rate
        )
        ledger = self._margin_ledger
        today_dt = today.date()
        decisions: dict[str, Any] = {
            "ranked_count": len(ranked),
            "long_sell": [],
            "long_buy": [],
            "short_cover": [],
            "short_open": [],
            "forced_cover": [],
        }

        def _try_short_leg(side: str, symbol: str, qty: int, reason: str) -> None:
            order_id = f"ls:{today_dt}:{side}:{symbol}"
            bar = self._execution_bar(symbol, today)
            matched = None
            if bar is None:
                rejection = "MISSING_EXECUTION_BAR"
            elif not bar.suspended and not self._valid_execution_price(bar):
                rejection = "INVALID_PRICE"
            else:
                match_side = "sell" if side == "short_sell" else "buy"
                matched = match_order(match_side, qty, bar, self._match_config)
                rejection = matched.reason
            if not matched or not matched.success:
                self._reject(side, symbol, qty, today, rejection, order_id=order_id, order_reason=reason)
                return
            qty, fill_price, fee = matched.fill_quantity, matched.fill_price, matched.total_fee
            details = {
                "commission": matched.commission, "stamp_duty": matched.stamp_duty,
                "transfer_fee": matched.transfer_fee, "total_fee": fee, "margin_leg": True,
            }
            if side == "short_sell":
                self._cash += ledger.open_short(
                    symbol=symbol, qty=qty, fill_price=fill_price, fee=fee, trade_date=today_dt
                )
                self._trades.append(
                    TradeRecord(
                        date=today.strftime("%Y-%m-%d"),
                        symbol=symbol,
                        direction="SHORT_SELL",
                        price=fill_price,
                        qty=qty,
                        reason=reason,
                        detail=details,
                    )
                )
                decisions["short_open"].append(symbol)
            else:
                cash_delta, pnl = ledger.cover_short(
                    symbol=symbol, qty=qty, fill_price=fill_price, fee=fee
                )
                self._cash += cash_delta
                self._trades.append(
                    TradeRecord(
                        date=today.strftime("%Y-%m-%d"),
                        symbol=symbol,
                        direction="BUY_COVER",
                        price=fill_price,
                        qty=qty,
                        reason=reason,
                        detail=details,
                        pnl=pnl,
                    )
                )
                decisions["short_cover"].append(symbol)
            self._record_order_result(
                order_id, side, symbol, qty, today, reason,
                trade=self._trades[-1],
            )

        def execute_ls() -> None:
            # 1. Daily ACT/365 borrow fee accrual
            short_prices = {
                sym: self._reference_price(sym) or pos.last_price
                for sym, pos in ledger.positions.items()
            }
            debit = abs(self._cash) if self._cash < 0 else 0.0
            fee_deducted = ledger.accrue_daily(
                prices=short_prices, trade_date=today_dt, debit_cash=debit
            )
            self._cash -= fee_deducted

            # 2. Maintenance ratio forced cover check
            long_mv = sum(
                (self._reference_price(sym) or h.last_price) * h.total_qty
                for sym, h in self._holdings.items()
            )
            forced = ledger.symbols_for_forced_cover(
                free_cash=self._cash,
                long_mv=long_mv,
                prices=short_prices,
                trade_date=today_dt,
            )
            for sym in forced:
                pos = ledger.positions.get(sym)
                if pos is not None:
                    decisions["forced_cover"].append(sym)
                    _try_short_leg("buy_cover", sym, pos.qty, "forced_cover")

            # A margin call takes precedence over rotation, even if a cover was blocked.
            if forced or not rebalance:
                return
            from .topk_policies import rotation_targets

            def target_names(names, held, count):
                limit = math.floor(count * n_drop_ratio)
                return rotation_targets(names, held, count, limit, zero_means_full=False)

            longs = target_names(ranked, list(self._holdings), topk)
            shorts = target_names(
                [s for s in reversed(ranked)
                 if s not in longs and (eligible_shorts is None or s in eligible_shorts)],
                list(ledger.positions), short_topk,
            )
            equity = max(0.0, self._reference_equity())
            long_cap = min(0.95, long_exposure)
            short_cap = min(short_exposure, max_short_exposure)
            scale = min(1.0, max_leverage / (long_cap + short_cap)) if long_cap + short_cap else 1.0
            long_cap *= scale
            short_cap *= scale
            single_cap = float(self._ctx.max_position_per_stock)
            long_weight = min(single_cap, long_cap / topk) if topk else 0.0
            short_weight = min(single_cap, short_cap / short_topk) if short_topk else 0.0
            # Cover first. A failed cover must never create opposing positions.
            for sym, pos in list(ledger.positions.items()):
                if sym not in shorts or not short_weight:
                    _try_short_leg("buy_cover", sym, pos.qty, "long_short_topk")
            targets = {sym: long_weight for sym in longs if sym not in ledger.positions}
            sells, buys = self._trade_to_weights(today, targets, equity, "long_short_topk")
            decisions.update(long_sell=sells, long_buy=buys)

            # Limit additional exposure by both gross leverage and outstanding shorts.
            long_mv = sum(
                self._sizing_price(sym, today, h.last_price) * h.total_qty
                for sym, h in self._holdings.items()
            )
            capacity = max(0.0, min(short_cap * equity, max_leverage * equity - long_mv))
            prices = {s: self._sizing_price(s, today, short_prices.get(s, 0.0)) for s in shorts}
            for sym in shorts:
                pos = ledger.positions.get(sym)
                px = prices[sym]
                if pos and px > 0:
                    excess = pos.qty - self._target_lots(sym, equity * short_weight, px)
                    if excess > 0:
                        _try_short_leg("buy_cover", sym, excess, "long_short_topk")
            remaining = capacity - ledger.short_market_value({**short_prices, **prices})
            for sym in shorts:
                px = prices[sym]
                if sym in self._holdings or px <= 0 or remaining <= 0:
                    continue
                if sym not in ledger.positions and len(ledger.positions) >= short_topk:
                    continue
                pos = ledger.positions.get(sym)
                need = equity * short_weight - (pos.qty * px if pos else 0.0)
                qty = self._target_lots(sym, min(remaining, need), px)
                if qty > 0:
                    _try_short_leg("short_sell", sym, qty, "long_short_topk")
                    if sym in decisions["short_open"]:
                        remaining -= qty * px

        self.process_day(today, [], execute_orders=execute_ls)
        return decisions

    def _benchmark_close(self, today: pd.Timestamp) -> float | None:
        exact_close = getattr(self._provider, "benchmark_close_on", None)
        if exact_close is not None:
            return exact_close(today)
        return super()._benchmark_close(today)

    def process_day(
        self,
        today: pd.Timestamp,
        orders: list[OrderIntent],
        *,
        execute_orders: Callable[[], None] | None = None,
    ) -> None:
        today = pd.Timestamp(today)
        if self._margin_ledger is not None and execute_orders is None:
            if orders:
                raise ValueError("Margin accounts require the long_short_topk execution path")
            self.process_long_short_topk_day(today, [], topk=0, short_topk=0, rebalance=False)
            return
        first_trade = len(self._trades)
        self._apply_corporate_actions(today)
        super().process_day(today, orders, execute_orders=execute_orders)
        self._capture_analysis_nav(today, self._trades[first_trade:])

    def _valid_execution_price(self, bar) -> bool:
        from backend.services.simulation.services.ashare_matcher import execution_base_price

        price = execution_base_price(bar, self._match_config.price_mode, fallback_to_close=False)
        return math.isfinite(price) and price > 0

    def _sizing_price(self, symbol: str, today: pd.Timestamp, fallback: float) -> float:
        from backend.services.simulation.services.ashare_matcher import execution_base_price

        bar = self._execution_bar(symbol, today)
        if bar is None:
            return fallback
        px = execution_base_price(bar, self._match_config.price_mode, fallback_to_close=False)
        return px if math.isfinite(px) and px > 0 else fallback

    def _target_lots(self, symbol: str, amount: float, price: float) -> int:
        lot = self._lot_size(symbol)
        return int(max(0.0, amount) / price // lot) * lot

    def _trade_to_weights(
        self, today: pd.Timestamp, weights: dict[str, float], equity: float, reason: str
    ) -> tuple[list[str], list[str]]:
        """Rebalance the entire book, including incumbents. Never rescale capped weights."""
        sells, buys = [], []
        for sym in dict.fromkeys([*self._holdings, *weights]):
            holding = self._holdings.get(sym)
            weight = weights.get(sym, 0.0)
            qty = 0
            if weight > 0:
                price = self._sizing_price(sym, today, 0.0)
                if price <= 0:
                    self._reject("buy", sym, 0, today, "MISSING_EXECUTION_BAR", order_reason=reason)
                    continue
                qty = self._target_lots(sym, equity * weight, price)
            delta = qty - (holding.total_qty if holding else 0)
            if delta < 0 and holding:
                amount = min(int(-delta), holding.sellable_qty(today))
                if amount:
                    sells.append((sym, amount))
            elif delta >= 1:
                buys.append((sym, int(delta)))
        for side, changes in (("sell", sells), ("buy", buys)):
            for sym, qty in changes:
                order_id = f"target:{today.date()}:{side}:{sym}"
                self._execute_resolved_order(
                    (side, sym, qty, 0.0, reason, {"order_id": order_id}), today
                )
        return [s for s, _ in sells], [s for s, _ in buys]

    def process_topk_day(
        self,
        today: pd.Timestamp,
        ranked: list[str],
        *,
        topk: int,
        n_drop: int,
        target_weights: dict[str, float] | None = None,
        gross_exposure: float | None = None,
        rebalance: bool = True,
        filtered_universe: bool = False,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> dict[str, Any]:
        """Rotate a fixed pool using last-close ranks and actual sell proceeds.

        Optional policy kwargs (``target_weights``, ``gross_exposure``,
        ``stop_loss``, ``take_profit``) remain disabled by default so the
        baseline TopK parity contract with Qlib is unchanged.
        """
        from backend.services.simulation.services.ashare_matcher import execution_base_price
        from backend.shared.strategy_runtime.quantdb_topk import topk_rotation

        if len(ranked) > 200:
            cap = max(int(topk) + int(n_drop) * 2, 100)
            decisions: dict[str, Any] = {
                "ranked": ranked[:cap],
                "ranked_total": len(ranked),
                "sell": [],
                "buy": [],
            }
        else:
            decisions = {"ranked": ranked, "sell": [], "buy": []}
        exposure = 1.0 if gross_exposure is None else max(0.0, min(1.0, gross_exposure))

        def execute_rotation() -> None:
            forced_exits: list[tuple[str, str]] = []
            if stop_loss is not None or take_profit is not None:
                from backend.services.engine.strategy_lab.engine.topk_policies import (
                    find_stoploss_takeprofit_exits,
                )

                prices_now = {
                    sym: self._reference_price(sym) or 0.0
                    for sym in self._holdings
                }
                holdings_cost = {
                    sym: (h.total_qty, h.total_cost)
                    for sym, h in self._holdings.items()
                }
                forced_exits = find_stoploss_takeprofit_exits(
                    holdings_cost,
                    prices_now,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                )
            forced_syms = {sym for sym, _ in forced_exits}
            remaining_held = [sym for sym in self._holdings if sym not in forced_syms]
            eligible = [sym for sym in ranked if sym not in forced_syms]
            if rebalance and (target_weights is not None or gross_exposure is not None):
                from .topk_policies import rotation_targets

                weights = target_weights
                if weights is None:
                    targets = rotation_targets(eligible, remaining_held, topk, n_drop)
                    weight = min(float(self._ctx.max_position_per_stock), 0.95 * exposure / topk)
                    weights = dict.fromkeys(targets, weight)
                sells, buys = self._trade_to_weights(
                    today, {s: 0.95 * w if target_weights is not None else w
                            for s, w in weights.items() if s not in forced_syms},
                    self._reference_equity(), "topk",
                )
                decisions.update(sell=sells, buy=buys, gross_exposure=exposure)
                return
            rot_exits, entries = [], []
            if rebalance:
                if filtered_universe or forced_syms:
                    from .topk_policies import rotation_targets

                    targets = rotation_targets(eligible, remaining_held, topk, n_drop)
                    rot_exits = [s for s in remaining_held if s not in targets]
                    entries = [s for s in targets if s not in remaining_held]
                else:
                    rot_exits, entries = topk_rotation(eligible, remaining_held, topk, n_drop)
            exits_with_reason: list[tuple[str, str]] = [
                *forced_exits,
                *((sym, "topk") for sym in rot_exits),
            ]
            decisions.update(
                sell=[sym for sym, _ in exits_with_reason],
                buy=entries,
            )
            if stop_loss is not None or take_profit is not None:
                decisions["forced_sell"] = [sym for sym, _ in forced_exits]
            for symbol, sell_reason in exits_with_reason:
                qty = self._holdings[symbol].sellable_qty(today)
                order_id = f"topk:{today.date()}:sell:{symbol}"
                if qty <= 0:
                    self._reject(
                        "sell",
                        symbol,
                        0,
                        today,
                        "T_PLUS_ONE",
                        order_id=order_id,
                        order_reason=sell_reason,
                    )
                    continue
                self._execute_resolved_order(
                    ("sell", symbol, qty, 0.0, sell_reason, {"order_id": order_id}),
                    today,
                )

            if not entries:
                return
            per_budget = self._cash * 0.95 / len(entries)
            for symbol in entries:
                order_id = f"topk:{today.date()}:buy:{symbol}"
                bar = self._execution_bar(symbol, today)
                price = (
                    execution_base_price(bar, self._match_config.price_mode, fallback_to_close=False)
                    if bar is not None else 0.0
                )
                if not math.isfinite(price) or price <= 0:
                    self._reject(
                        "buy",
                        symbol,
                        0,
                        today,
                        "MISSING_EXECUTION_BAR",
                        order_id=order_id,
                        order_reason="topk",
                    )
                    continue
                lot = self._lot_size(symbol)
                qty = int(per_budget / price // lot) * lot
                if qty <= 0:
                    self._reject(
                        "buy",
                        symbol,
                        0,
                        today,
                        "BELOW_LOT_SIZE",
                        order_id=order_id,
                        order_reason="topk",
                    )
                    continue
                self._execute_resolved_order(
                    ("buy", symbol, qty, 0.0, "topk", {"order_id": order_id}), today
                )

        self.process_day(today, [], execute_orders=execute_rotation)
        return decisions

    def _execute_resolved_order(
        self,
        order: tuple[str, str, int, float, str, dict[str, Any]],
        today: pd.Timestamp,
    ) -> None:
        side, symbol, quantity, _, order_reason, detail = order
        trades_before = len(self._trades)
        rejections_before = len(self.rejections)
        super()._execute_resolved_order(order, today)
        order_id = detail.get("order_id")
        if order_id is None:
            return
        trade = self._trades[-1] if len(self._trades) > trades_before else None
        rejection = self.rejections[-1] if len(self.rejections) > rejections_before else None
        reason = rejection["reason"] if rejection else None
        self._record_order_result(
            order_id, side, symbol, quantity, today, order_reason,
            reason=reason if trade or reason else "NO_FILL",
            trade=trade,
        )

    def _record_order_result(
        self, order_id: str, side: str, symbol: str, quantity: int,
        today: pd.Timestamp, order_reason: str, *, reason: str | None = None,
        trade: TradeRecord | None = None,
    ) -> None:
        self.order_results.append({
            "order_id": order_id,
            "date": today.strftime("%Y-%m-%d"),
            "symbol": symbol,
            "side": side.upper(),
            "status": "filled" if trade else "rejected",
            "reason": reason,
            "order_reason": order_reason,
            "quantity": quantity,
            "filled_quantity": trade.qty if trade else 0,
            "price": trade.price if trade else None,
            "fee": trade.detail["total_fee"] if trade else 0.0,
        })

    def _apply_corporate_actions(self, today: pd.Timestamp) -> None:
        trade_date = today.date()
        self._ex_references.clear()
        for action in self._corporate_action_events:
            if action.effective_date != trade_date:
                continue
            # Put yesterday's quote on today's share basis before changing lots.
            holding = self._holdings.get(action.symbol)
            previous = self._reference_price(action.symbol)
            if previous is None and holding is not None:
                previous = holding.last_price
            if previous and previous > 0:
                self._ex_references[action.symbol] = previous / theoretical_factor_multiplier(
                    previous, action
                )
            if action.action_id in self._applied_action_ids:
                continue
            if self._margin_ledger is not None and action.symbol in self._margin_ledger.positions:
                raise ValueError(f"Unsupported corporate action on short position {action.symbol}")
            eligible_quantity = (
                max(0.0, float(holding.total_qty)) if holding is not None else 0.0
            )
            if holding is None or eligible_quantity <= 0:
                self._applied_action_ids.add(action.action_id)
                self.corporate_action_audit.append(
                    {
                        "action_id": action.action_id,
                        "symbol": action.symbol,
                        "effective_date": trade_date.isoformat(),
                        "status": "no_eligible_position",
                        "eligible_quantity": 0.0,
                    }
                )
                continue

            effects = calculate_corporate_action_effects(
                eligible_quantity=eligible_quantity,
                cash_dividend_per_share=action.cash_dividend_per_share,
                bonus_ratio=action.bonus_ratio,
                rights_ratio=action.rights_ratio,
                rights_price=action.rights_price,
                available_cash=self._cash,
                rights_auto_subscribe=self._rights_auto_subscribe,
            )
            updated_lots: list[_Lot] = []
            for lot in holding.lots:
                quantity = max(0.0, float(lot.qty))
                if quantity <= 0:
                    continue
                cost_amount = max(0.0, float(lot.cost))
                if action.cash_dividend_per_share > 0:
                    cost_price = cost_amount / quantity
                    _new_price, cost_amount = adjust_lot_cost_for_dividend(
                        quantity_open=quantity,
                        cost_price=cost_price,
                        cash_dividend_per_share=action.cash_dividend_per_share,
                    )
                new_open, _new_remaining, _new_cost_price = adjust_lot_for_share_action(
                    quantity_open=quantity,
                    quantity_remaining=quantity,
                    cost_amount=cost_amount,
                    multiplier=effects.share_multiplier,
                )
                updated_lots.append(
                    _Lot(qty=new_open, cost=cost_amount, bought_on=lot.bought_on)
                )

            if effects.rights_subscribed:
                updated_lots.append(
                    _Lot(
                        qty=effects.rights_quantity,
                        cost=effects.rights_cost,
                        bought_on=today,
                    )
                )
            # Keep the mark on the same share basis when the ex-date has no bar.
            if action.symbol in self._ex_references:
                holding.last_price = self._ex_references[action.symbol]
            holding.lots = updated_lots
            holding.total_qty = sum(lot.qty for lot in updated_lots)
            holding.total_cost = sum(lot.cost for lot in updated_lots)
            self._cash += effects.dividend_cash - effects.rights_cost
            if holding.total_qty <= 1e-9:
                self._holdings.pop(action.symbol, None)
            self.corporate_action_audit.append(
                {
                    "action_id": action.action_id,
                    "symbol": action.symbol,
                    "effective_date": trade_date.isoformat(),
                    "status": "applied",
                    "eligible_quantity": effects.eligible_quantity,
                    "dividend_cash": effects.dividend_cash,
                    "share_multiplier": effects.share_multiplier,
                    "bonus_quantity_delta": effects.bonus_quantity_delta,
                    "rights_quantity": effects.rights_quantity,
                    "rights_cost": effects.rights_cost,
                    "rights_skip_reason": effects.rights_skip_reason,
                }
            )
            self._applied_action_ids.add(action.action_id)

    def _capture_analysis_nav(
        self, today: pd.Timestamp, trades: list[TradeRecord]
    ) -> None:
        """Track an HFQ shadow book without changing the executable raw book."""
        if not self._nav_hfq_available:
            return
        price_loader = getattr(self._provider, "analysis_hfq_prices", None)
        if not callable(price_loader):
            self._disable_analysis_nav("provider does not expose matched HFQ prices")
            return

        for trade in trades:
            prices = price_loader(trade.symbol, today.date())
            if prices is None:
                self._disable_analysis_nav(
                    f"missing matched raw/HFQ close for {trade.symbol} on {today.date()}"
                )
                return
            raw_close, hfq_close = (float(prices[0]), float(prices[1]))
            if (
                not math.isfinite(raw_close)
                or not math.isfinite(hfq_close)
                or raw_close <= 0
                or hfq_close <= 0
            ):
                self._disable_analysis_nav(
                    f"invalid matched raw/HFQ close for {trade.symbol} on {today.date()}"
                )
                return
            factor = hfq_close / raw_close
            adjusted_delta = float(trade.qty) / factor
            gross = float(trade.price) * float(trade.qty)
            fees = float(trade.detail.get("total_fee") or 0.0)
            if trade.direction == "BUY":
                self._hfq_cash -= gross + fees
                self._hfq_units[trade.symbol] = (
                    self._hfq_units.get(trade.symbol, 0.0) + adjusted_delta
                )
            else:
                units = self._hfq_units.get(trade.symbol, 0.0)
                if adjusted_delta > units + 1e-6:
                    self._disable_analysis_nav(
                        f"HFQ shadow position underflow for {trade.symbol} on {today.date()}"
                    )
                    return
                self._hfq_cash += gross - fees
                remaining = max(0.0, units - adjusted_delta)
                if remaining <= 1e-9:
                    self._hfq_units.pop(trade.symbol, None)
                else:
                    self._hfq_units[trade.symbol] = remaining

        market_value = 0.0
        for symbol, quantity in self._hfq_units.items():
            prices = price_loader(symbol, today.date())
            if prices is None:
                self._disable_analysis_nav(
                    f"missing HFQ mark for {symbol} on {today.date()}"
                )
                return
            hfq_close = float(prices[1])
            if not math.isfinite(hfq_close) or hfq_close <= 0:
                self._disable_analysis_nav(
                    f"invalid HFQ mark for {symbol} on {today.date()}"
                )
                return
            market_value += quantity * hfq_close

        benchmark = self._benchmark_close(today)
        self._nav_hfq_curve.append(
            EquityPoint(
                date=today.strftime("%Y-%m-%d"),
                value=float(self._hfq_cash + market_value),
                benchmark=float(benchmark) if benchmark is not None else None,
            )
        )

    def _disable_analysis_nav(self, reason: str) -> None:
        self._nav_hfq_available = False
        self._nav_hfq_unavailable_reason = reason
        self._nav_hfq_curve.clear()

    @property
    def nav_hfq_curve(self) -> list[EquityPoint] | None:
        return list(self._nav_hfq_curve) if self._nav_hfq_available else None

    @property
    def nav_hfq_status(self) -> dict[str, str]:
        if self._nav_hfq_available:
            return {"status": "available", "basis": "HFQ shadow ledger"}
        return {
            "status": "unavailable",
            "reason": self._nav_hfq_unavailable_reason or "HFQ shadow ledger unavailable",
        }

    def _lot_size(self, symbol: str) -> int:
        from backend.services.simulation.services.market_rules import lot_size_for_symbol

        return int(lot_size_for_symbol(symbol) or LOT_SIZE)

    def _execution_bar(self, symbol: str, today: pd.Timestamp):
        getter = getattr(self._provider, "execution_bar", None)
        if not callable(getter):
            raise RuntimeError("execution provider does not expose execution_bar")
        return getter(symbol, today.date())

    def _close(self, symbol: str, today: pd.Timestamp) -> float | None:
        try:
            bar = self._execution_bar(symbol, today)
            price = float(bar.close) if bar is not None else 0.0
        except Exception as exc:
            logger.debug("execution bar fetch failed %s @ %s: %s", symbol, today, exc)
            return None
        return price if math.isfinite(price) and price > 0 else None

    def set_reference_date(self, value: pd.Timestamp | None) -> None:
        """Set the last fully observed close used to size next-day orders."""
        self._ex_references.clear()
        self._reference_date = pd.Timestamp(value) if value is not None else None

    def _reference_price(self, symbol: str) -> float | None:
        if symbol in self._ex_references:
            return self._ex_references[symbol]
        if self._reference_date is None:
            return None
        try:
            bar = self._execution_bar(symbol, self._reference_date)
            price = float(bar.close) if bar is not None else 0.0
        except Exception:
            return None
        return price if math.isfinite(price) and price > 0 else None

    def _reference_equity(self) -> float:
        value = self._cash
        for symbol, holding in self._holdings.items():
            price = self._reference_price(symbol)
            value += holding.total_qty * (price or holding.last_price)
        if self._margin_ledger is not None:
            prices = {
                sym: self._reference_price(sym) or pos.last_price
                for sym, pos in self._margin_ledger.positions.items()
            }
            value += self._margin_ledger.frozen_total() - self._margin_ledger.short_market_value(prices)
        return value

    def _resolve_orders(
        self,
        orders: list[OrderIntent],
        today: pd.Timestamp,
    ) -> list[tuple[str, str, int, float, str, dict[str, Any]]]:
        """Size orders from the prior close; never use execution-day close."""
        equity = self._reference_equity()
        resolved: list[tuple[str, str, int, float, str, dict[str, Any]]] = []
        for index, order in enumerate(orders, start=1):
            order_id = f"{today:%Y%m%d}:{index}"
            detail = {**order.detail, "order_id": order_id}
            if order.side == "set_target_holdings":
                targets = list(order.targets)
                weight = 1.0 / len(targets) if targets else 0.0
                desired = dict.fromkeys(targets, weight)
                for symbol in sorted(set(self._holdings) | set(desired)):
                    self._resolve_target_weight(
                        resolved,
                        symbol,
                        desired.get(symbol, 0.0),
                        equity,
                        today,
                        order.reason,
                        {**detail, "order_id": f"{order_id}:{symbol}"},
                    )
                continue
            if order.side == "set_position":
                self._resolve_target_weight(
                    resolved,
                    order.symbol,
                    order.weight or 0.0,
                    equity,
                    today,
                    order.reason,
                    detail,
                )
                continue
            reference_price = self._reference_price(order.symbol)
            if reference_price is None:
                self._reject(
                    order.side,
                    order.symbol,
                    order.qty or 0,
                    today,
                    "MISSING_REFERENCE_PRICE",
                    order_id=order_id,
                    order_reason=order.reason,
                )
                continue
            if order.side == "buy":
                qty = (
                    (int(order.qty) // self._lot_size(order.symbol))
                    * self._lot_size(order.symbol)
                    if order.qty is not None
                    else self._qty_for_weight(
                        order.weight or 0.0,
                        reference_price,
                        equity,
                        symbol=order.symbol,
                    )
                )
                if qty > 0:
                    resolved.append(
                        ("buy", order.symbol, qty, reference_price, order.reason, detail)
                    )
                else:
                    self._record_order_result(
                        order_id, "buy", order.symbol, order.qty or 0, today,
                        order.reason, reason="BELOW_LOT_SIZE",
                    )
                continue
            if order.side == "sell":
                holding = self._holdings.get(order.symbol)
                if holding is None:
                    self._record_order_result(
                        order_id, "sell", order.symbol, order.qty or 0, today,
                        order.reason, reason="NO_POSITION",
                    )
                    continue
                sellable = holding.sellable_qty(today)
                if order.all:
                    qty = sellable
                elif order.qty is not None:
                    qty = min(int(order.qty), sellable)
                elif order.weight is not None:
                    qty = min(int(holding.total_qty * order.weight), sellable)
                else:
                    qty = 0
                if qty > 0:
                    resolved.append(
                        ("sell", order.symbol, qty, reference_price, order.reason, detail)
                    )
                elif sellable <= 0:
                    self._record_order_result(
                        order_id, "sell", order.symbol, order.qty or 0, today,
                        order.reason, reason="T_PLUS_ONE",
                    )
        return resolved

    def _resolve_target_weight(
        self,
        resolved: list[tuple[str, str, int, float, str, dict[str, Any]]],
        symbol: str,
        weight: float,
        equity: float,
        today: pd.Timestamp,
        reason: str,
        detail: dict[str, Any],
    ) -> None:
        if weight > float(self._ctx.max_position_per_stock) + 1e-8:
            self._reject(
                "set_position",
                symbol,
                0,
                today,
                "MAX_POSITION_PER_STOCK",
                order_id=detail.get("order_id"),
                order_reason=reason,
            )
            return
        reference_price = self._reference_price(symbol)
        if reference_price is None:
            if weight > 0 or symbol in self._holdings:
                self._reject(
                    "set_position", symbol, 0, today,
                    "MISSING_REFERENCE_PRICE",
                    order_id=detail.get("order_id"), order_reason=reason,
                )
            return
        target_qty = self._qty_for_weight(
            weight, reference_price, equity, symbol=symbol
        )
        holding = self._holdings.get(symbol)
        current_qty = holding.total_qty if holding is not None else 0
        delta = target_qty - current_qty
        if delta > 0:
            resolved.append(("buy", symbol, delta, reference_price, reason, detail))
        elif delta < 0:
            sellable = holding.sellable_qty(today) if holding is not None else 0
            if sellable > 0:
                resolved.append(
                    ("sell", symbol, min(-delta, sellable), reference_price, reason, detail)
                )

    def _enforce_risk(
        self, today: pd.Timestamp
    ) -> list[tuple[str, str, int, float, str, dict[str, Any]]]:
        """Evaluate registered rules on the last fully observed close."""
        if self._account_halted:
            return []
        forced: list[tuple[str, str, int, float, str, dict[str, Any]]] = []
        if self._account_stop_loss is not None and self._initial_cash > 0:
            account_return = self._reference_equity() / self._initial_cash - 1.0
            if account_return <= self._account_stop_loss:
                self._account_halted = True
                for symbol, holding in self._holdings.items():
                    qty = holding.sellable_qty(today)
                    price = self._reference_price(symbol)
                    if qty > 0 and price is not None:
                        forced.append(
                            ("sell", symbol, qty, price, "account_stop_loss", {
                                "account_ret": account_return,
                                "threshold": self._account_stop_loss,
                            })
                        )
                return forced
        for symbol, holding in self._holdings.items():
            sellable = holding.sellable_qty(today)
            price = self._reference_price(symbol)
            if sellable <= 0 or price is None or holding.total_cost <= 0:
                continue
            avg_cost = holding.total_cost / holding.total_qty
            position_return = price / avg_cost - 1.0
            stop = self._stop_loss.get(symbol)
            take = self._take_profit.get(symbol)
            max_days = self._max_hold_days.get(symbol)
            if stop is not None and position_return <= stop:
                reason, detail = "stop_loss", {"ret": position_return, "threshold": stop}
            elif take is not None and position_return >= take:
                reason, detail = "take_profit", {"ret": position_return, "threshold": take}
            elif max_days is not None and holding.holding_days >= max_days:
                reason = "max_holding_days"
                detail = {"holding_days": holding.holding_days, "threshold": max_days}
            else:
                continue
            forced.append(("sell", symbol, sellable, price, reason, detail))
        return forced

    def _reject(
        self,
        side: str,
        symbol: str,
        qty: int,
        today: pd.Timestamp,
        reason: str,
        *,
        order_id: str | None = None,
        order_reason: str = "",
    ) -> None:
        rejection = {
            "date": today.strftime("%Y-%m-%d"),
            "side": side.upper(),
            "symbol": symbol,
            "qty": int(qty),
            "reason": reason,
        }
        if order_id is not None:
            self._record_order_result(order_id, side, symbol, int(qty), today, order_reason, reason=reason)
        self.rejections.append(rejection)

    def _execute_buy(
        self,
        symbol: str,
        qty: int,
        price: float,
        today: pd.Timestamp,
        reason: str,
        detail: dict[str, Any],
    ) -> None:
        del price  # A strategy or order resolver never supplies a fill price.
        if qty <= 0:
            return
        try:
            bar = self._execution_bar(symbol, today)
        except Exception as exc:
            self._reject("buy", symbol, qty, today, f"MISSING_EXECUTION_BAR:{exc}")
            return
        if bar is None:
            self._reject("buy", symbol, qty, today, "MISSING_EXECUTION_BAR")
            return
        if not bar.suspended and not self._valid_execution_price(bar):
            self._reject("buy", symbol, qty, today, "INVALID_PRICE")
            return

        from backend.services.simulation.services.ashare_matcher import match_order

        lot_size = self._lot_size(symbol)
        candidate = (int(qty) // lot_size) * lot_size
        matched = None
        while candidate > 0:
            matched = match_order("buy", candidate, bar, self._match_config)
            if not matched.success:
                self._reject("buy", symbol, candidate, today, matched.reason)
                return
            gross = matched.fill_quantity * matched.fill_price
            total_cost = gross + matched.total_fee
            if total_cost <= self._cash + 1e-6:
                break
            candidate = matched.fill_quantity - lot_size
        if candidate <= 0 or matched is None or not matched.success:
            self._reject("buy", symbol, qty, today, "INSUFFICIENT_CASH")
            return

        fill_qty = matched.fill_quantity
        total_cost = fill_qty * matched.fill_price + matched.total_fee
        if total_cost > self._cash + 1e-6:
            self._reject("buy", symbol, qty, today, "INSUFFICIENT_CASH")
            return
        if symbol not in self._holdings and len(self._holdings) >= int(self._ctx.max_positions):
            self._reject("buy", symbol, fill_qty, today, "MAX_POSITIONS")
            return
        reference_equity = self._reference_equity()
        current_gross = 0.0
        for held_symbol, holding in self._holdings.items():
            reference_price = self._reference_price(held_symbol)
            if reference_price is None:
                self._reject(
                    "buy", symbol, fill_qty, today, "MISSING_REFERENCE_PRICE"
                )
                return
            current_gross += holding.total_qty * reference_price
        projected_value = current_gross + fill_qty * matched.fill_price
        if reference_equity <= 0:
            self._reject("buy", symbol, fill_qty, today, "INVALID_REFERENCE_EQUITY")
            return
        holding = self._holdings.get(symbol)
        existing_qty = holding.total_qty if holding is not None else 0
        existing_reference = self._reference_price(symbol) if existing_qty else 0.0
        if existing_qty and existing_reference is None:
            self._reject("buy", symbol, fill_qty, today, "MISSING_REFERENCE_PRICE")
            return
        position_value = existing_qty * float(existing_reference or 0.0) + fill_qty * matched.fill_price
        max_position_value = reference_equity * float(self._ctx.max_position_per_stock)
        if position_value > max_position_value + 1e-6:
            self._reject("buy", symbol, fill_qty, today, "MAX_POSITION_PER_STOCK")
            return
        max_gross_value = reference_equity * float(self._ctx.max_gross)
        if projected_value > max_gross_value + 1e-6:
            self._reject("buy", symbol, fill_qty, today, "MAX_GROSS")
            return
        self._cash -= total_cost
        holding = self._holdings.setdefault(symbol, _Holding(symbol=symbol))
        holding.lots.append(_Lot(qty=fill_qty, cost=total_cost, bought_on=today))
        holding.total_qty += fill_qty
        holding.total_cost += total_cost
        holding.last_price = float(bar.close)
        holding.reason = reason or holding.reason
        fee_detail = {
            **detail,
            "commission": matched.commission,
            "stamp_duty": matched.stamp_duty,
            "transfer_fee": matched.transfer_fee,
            "total_fee": matched.total_fee,
        }
        self._trades.append(
            TradeRecord(
                date=today.strftime("%Y-%m-%d"),
                symbol=symbol,
                direction="BUY",
                price=matched.fill_price,
                qty=fill_qty,
                reason=reason,
                detail=fee_detail,
            )
        )

    def _execute_sell(
        self,
        symbol: str,
        qty: int,
        price: float,
        today: pd.Timestamp,
        reason: str,
        detail: dict[str, Any],
    ) -> None:
        del price  # The authoritative matcher always reprices from its own bar.
        holding = self._holdings.get(symbol)
        if holding is None or holding.total_qty <= 0 or qty <= 0:
            return
        sellable = holding.sellable_qty(today)
        if sellable <= 0:
            self._reject("sell", symbol, qty, today, "T_PLUS_ONE")
            return
        try:
            bar = self._execution_bar(symbol, today)
        except Exception as exc:
            self._reject("sell", symbol, qty, today, f"MISSING_EXECUTION_BAR:{exc}")
            return
        if bar is None:
            self._reject("sell", symbol, qty, today, "MISSING_EXECUTION_BAR")
            return
        if not bar.suspended and not self._valid_execution_price(bar):
            self._reject("sell", symbol, qty, today, "INVALID_PRICE")
            return

        from backend.services.simulation.services.ashare_matcher import match_order

        matched = match_order(
            "sell",
            int(qty),
            bar,
            self._match_config,
            available_volume=sellable,
        )
        if not matched.success:
            self._reject("sell", symbol, qty, today, matched.reason)
            return

        fill_qty = matched.fill_quantity
        gross = fill_qty * matched.fill_price
        proceeds = gross - matched.total_fee
        remaining = fill_qty
        cost_basis_consumed = 0.0
        new_lots: list[_Lot] = []
        for lot in holding.lots:
            if remaining <= 0 or lot.bought_on >= today:
                new_lots.append(lot)
                continue
            take = min(lot.qty, remaining)
            lot_cost = lot.cost / lot.qty * take if lot.qty > 0 else 0.0
            cost_basis_consumed += lot_cost
            remaining -= take
            if take < lot.qty:
                new_lots.append(
                    _Lot(
                        qty=lot.qty - take,
                        cost=lot.cost - lot_cost,
                        bought_on=lot.bought_on,
                    )
                )
        holding.lots = new_lots
        holding.total_qty -= fill_qty
        holding.total_cost = max(0.0, holding.total_cost - cost_basis_consumed)
        if holding.total_qty <= 0:
            self._holdings.pop(symbol, None)
        self._cash += proceeds
        fee_detail = {
            **detail,
            "commission": matched.commission,
            "stamp_duty": matched.stamp_duty,
            "transfer_fee": matched.transfer_fee,
            "total_fee": matched.total_fee,
        }
        self._trades.append(
            TradeRecord(
                date=today.strftime("%Y-%m-%d"),
                symbol=symbol,
                direction="SELL",
                price=matched.fill_price,
                qty=fill_qty,
                reason=reason,
                detail=fee_detail,
                pnl=proceeds - cost_basis_consumed,
            )
        )
