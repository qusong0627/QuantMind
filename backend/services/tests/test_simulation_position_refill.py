from contextlib import asynccontextmanager
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.services.live_trading.services.risk_lock import RiskLocks
from backend.services.simulation import engine as engine_module
from backend.services.simulation.engine import SimulationEngine
from backend.services.simulation.services.execution_engine import ExecutionResult
from backend.services.simulation.services.rebalance_calculator import (
    Quote,
    RebalanceCalculator,
    SimulationAccount,
    StrategyConfig,
)
from backend.services.simulation.services import rebalance_job_service
from backend.services.simulation.services.signal_loader import SignalScore

TRADE_DAY = date(2026, 12, 31)
SYMBOLS = [f"{600000 + index}.SH" for index in range(1, 13)]


def _signals(symbols):
    return [
        SignalScore(symbol, 100 - rank, TRADE_DAY, "model", "default", "10000001")
        for rank, symbol in enumerate(symbols)
    ]


def _positions(symbols):
    return {symbol: {"volume": 2800, "available_volume": 2800} for symbol in symbols}


def test_round_lot_cost_funds_four_buys_with_cash_below_four_nominal_slots():
    strategy = StrategyConfig(topk=10, n_drop=2)
    account = SimulationAccount(399000, 1000000, _positions(SYMBOLS[:6]))
    orders = RebalanceCalculator().calculate(
        _signals(SYMBOLS),
        strategy,
        {symbol: Quote(symbol, 35.0) for symbol in SYMBOLS},
        account,
    )
    assert [(order.side, order.symbol) for order in orders] == [
        ("BUY", symbol) for symbol in SYMBOLS[6:10]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_gap", "action", "event_day", "expected"),
    [
        (0, "flatten_symbol", date(2026, 12, 30), {"600001.SH"}),
        (0, "flatten_symbol", TRADE_DAY, None),
        (2, "flatten_all", date(2026, 12, 30), None),
        (2, None, None, set()),
    ],
)
async def test_durable_refill_context_honors_risk_scope(
    monkeypatch,
    previous_gap,
    action,
    event_day,
    expected,
):
    previous = MagicMock()
    previous.one_or_none.return_value = (
        datetime(2026, 12, 30, 14, 50),
        {"eligible": True, "gap": previous_gap},
    )
    events = MagicMock()
    events.all.return_value = [(event_day, action, "600001.SH")] if action else []
    db = MagicMock(execute=AsyncMock(side_effect=[previous, events]))

    @asynccontextmanager
    async def fake_session():
        yield db

    monkeypatch.setattr(rebalance_job_service, "get_session", fake_session)
    result = await rebalance_job_service.SimulationRebalanceJobService.refill_context(
        tenant_id="default",
        user_id="10000001",
        strategy_id="7",
        started_at=datetime(2026, 12, 28, 9),
        trade_day=TRADE_DAY,
    )
    assert result == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "refill_only",
        "held",
        "first_rejected",
        "pending",
        "cap",
        "frozen",
        "fills",
        "gap",
    ),
    [
        (True, 6, True, False, 20, False, 4, 0),
        (True, 6, True, False, 3, False, 2, 2),
        (True, 6, False, True, 20, False, 3, 1),
        (True, 6, False, False, 20, True, 0, 4),
        (False, 10, False, False, 20, False, 0, 0),
    ],
)
async def test_hosted_refill_uses_actual_held_pending_and_order_outcomes(
    monkeypatch,
    refill_only,
    held,
    first_rejected,
    pending,
    cap,
    frozen,
    fills,
    gap,
):
    engine = SimulationEngine()
    db = MagicMock(commit=AsyncMock())

    @asynccontextmanager
    async def fake_session():
        yield db

    account = {
        "cash": 399000 if held == 6 else 0,
        "total_asset": 1_000_000,
        "positions": _positions(SYMBOLS[:held]),
    }
    submitted = []

    async def execute(**kwargs):
        order = kwargs["order"]
        if order.side == "BUY":
            assert kwargs["allow_real_mirror"] is False
        submitted.append(order)
        if order.side == "SELL" or (first_rejected and order.symbol == SYMBOLS[6]):
            return ExecutionResult(success=False, message="盘口状态变化")
        account["cash"] -= 98_100
        account["positions"][order.symbol] = {"volume": order.quantity}
        return ExecutionResult(success=True, quantity=order.quantity)

    ranked = SYMBOLS if held == 6 else SYMBOLS[-2:] + SYMBOLS[:10]
    quotes = {symbol: Quote(symbol, 35.0) for symbol in SYMBOLS}
    monkeypatch.setattr(engine_module, "get_session", fake_session)
    monkeypatch.setattr(engine_module, "load_risk_locks", lambda *_: RiskLocks(frozen))
    monkeypatch.setattr(
        engine_module,
        "pending_buy_reservations",
        AsyncMock(return_value=({SYMBOLS[6]}, 98_100) if pending else (set(), 0)),
    )
    monkeypatch.setattr(
        engine,
        "signal_loader",
        MagicMock(load_latest_signals=AsyncMock(return_value=_signals(ranked))),
    )
    monkeypatch.setattr(
        engine,
        "_load_strategy_config",
        AsyncMock(return_value=StrategyConfig(topk=10, n_drop=2)),
    )
    monkeypatch.setattr(
        engine,
        "_apply_universe_filters",
        AsyncMock(return_value=(_signals(ranked), 0, 0)),
    )
    monkeypatch.setattr(engine, "_ensure_redis", lambda: None)
    monkeypatch.setattr(
        engine.account_manager, "get_account", AsyncMock(return_value=account)
    )
    monkeypatch.setattr(
        engine, "_load_live_quotes", AsyncMock(return_value=(quotes, {}))
    )
    monkeypatch.setattr(engine, "_sim_gate_enabled", lambda: False)
    monkeypatch.setattr(engine, "_execute_order", execute)
    monkeypatch.setattr(engine, "_sync_snapshot", AsyncMock())

    report = await engine.run_cycle(
        "default",
        "10000001",
        "7",
        refill_only=refill_only,
        max_orders=cap,
    )

    assert report.error is None
    assert report.filled_count == fills
    assert report.position_summary["gap"] == gap
    assert report.position_summary["held_count"] == held + fills
    if refill_only:
        assert all(order.side == "BUY" for order in submitted)
    else:
        assert len(submitted) == 2
        assert all(order.side == "SELL" for order in submitted)
    if pending:
        assert SYMBOLS[6] not in [order.symbol for order in submitted]
        assert "pending_buys" in report.position_summary["reasons"]
    if frozen:
        assert not submitted
        assert not report.position_summary["eligible"]
    if gap == 2:
        assert "order_limit" in report.position_summary["reasons"]
        assert report.position_summary["rejections"] == [
            {"symbol": SYMBOLS[6], "reason": "盘口状态变化"}
        ]
