"""Unit tests for real margin/short-selling ledger and long_short_topk."""

from __future__ import annotations

import math
from datetime import date

import pytest

from backend.services.engine.strategy_lab.engine.margin_ledger import MarginLedger


def test_short_open_conserves_equity_and_freezes_collateral() -> None:
    ledger = MarginLedger(borrow_rate=0.08)
    free_cash = 1_000_000.0
    free_cash += ledger.open_short(
        symbol="000001.SZ", qty=1000, fill_price=10.0, fee=0.0, trade_date=date(2026, 1, 5)
    )
    assert free_cash == pytest.approx(1_000_000.0)
    assert ledger.frozen_total() == pytest.approx(10_000.0)
    eq = ledger.total_equity(
        free_cash=free_cash, long_mv=0.0, prices={"000001.SZ": 10.0}
    )
    assert eq == pytest.approx(1_000_000.0)


def test_short_cover_realized_pnl_and_act365_borrow_accrual() -> None:
    ledger = MarginLedger(borrow_rate=0.08)
    free_cash = 100_000.0
    free_cash += ledger.open_short(
        symbol="000001.SZ", qty=1000, fill_price=20.0, fee=5.0, trade_date=date(2026, 1, 1)
    )
    # Initialize accrual baseline, then advance 365 days
    assert ledger.accrue_daily(prices={"000001.SZ": 20.0}, trade_date=date(2026, 1, 1)) == 0.0
    deducted = ledger.accrue_daily(prices={"000001.SZ": 20.0}, trade_date=date(2027, 1, 1))
    assert deducted == pytest.approx(20_000.0 * 0.08, rel=1e-6)
    free_cash -= deducted

    # Cover at lower price (15.0) -> +5,000 gross profit minus fees & borrow fee
    cash_delta, realized = ledger.cover_short(
        symbol="000001.SZ", qty=1000, fill_price=15.0, fee=5.0
    )
    free_cash += cash_delta
    assert realized == pytest.approx(5_000.0 - 10.0 - deducted, rel=1e-6)
    assert free_cash == pytest.approx(100_000.0 + realized, rel=1e-6)
    assert ledger.positions == {}


def test_maintenance_ratio_triggers_forced_cover() -> None:
    ledger = MarginLedger(maintenance_ratio_threshold=1.30)
    ledger.open_short(
        symbol="000001.SZ", qty=10_000, fill_price=10.0, fee=0.0, trade_date=date(2026, 1, 5)
    )
    # Short MV doubles to 200,000 while collateral = 50,000 + 100,000 = 150,000 => ratio 0.75 < 1.30
    forced = ledger.symbols_for_forced_cover(
        free_cash=50_000.0,
        long_mv=0.0,
        prices={"000001.SZ": 20.0},
        trade_date=date(2026, 1, 6),
    )
    assert forced == ["000001.SZ"]
    assert len(ledger.forced_cover_events) == 1
    assert math.isclose(ledger.forced_cover_events[0]["maintenance_ratio"], 0.75)
