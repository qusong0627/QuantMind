from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from backend.services.engine.strategy_lab.engine.pandas_engine import (
    run_pandas_backtest,
)
from backend.services.engine.strategy_lab.sdk.context import Context
from backend.services.simulation.services.local_market_data import DailyBar


class _Provider:
    def __init__(self, symbols=("600036.SH",)) -> None:
        self.calendar = [
            pd.Timestamp("2024-01-02"),
            pd.Timestamp("2024-01-03"),
            pd.Timestamp("2024-01-04"),
        ]
        self.symbols = tuple(symbols)
        self._rows = {
            pd.Timestamp("2024-01-02"): {
                "open": 10.0,
                "high": 10.5,
                "low": 9.5,
                "close": 10.0,
                "volume": 100_000,
            },
            pd.Timestamp("2024-01-03"): {
                "open": 11.0,
                "high": 30.0,
                "low": 10.5,
                "close": 30.0,
                "volume": 100_000,
            },
            pd.Timestamp("2024-01-04"): {
                "open": 12.0,
                "high": 12.5,
                "low": 11.5,
                "close": 12.0,
                "volume": 100_000,
            },
        }

    def history(
        self, symbol=None, n=20, field="close", fields=None, symbols=None, today=None
    ):
        if symbols:
            return pd.DataFrame(
                {
                    symbol: pd.Series(
                        [row[field] for day, row in self._rows.items() if day <= today],
                        index=[day for day in self._rows if day <= today],
                    ).tail(n)
                    for symbol in symbols
                }
            )
        days = [day for day in self._rows if day <= today]
        rows = [self._rows[day] for day in days]
        frame = pd.DataFrame(rows, index=days).tail(n)
        if fields:
            return frame[list(fields)]
        return frame[field]

    def snapshot(self, date=None, symbols=None):
        if date is None:
            return pd.DataFrame()
        row = self._rows.get(pd.Timestamp(date))
        chosen = list(symbols or self.symbols)
        if not row:
            return pd.DataFrame()
        frame = pd.DataFrame([dict(row) for _ in chosen], index=chosen)
        frame.index.name = "symbol"
        return frame

    def signal_panel(self, signal_dates):
        rows = []
        for day in signal_dates:
            normalized = pd.Timestamp(day).normalize()
            available = [
                candidate for candidate in self._rows if candidate <= normalized
            ]
            if not available:
                continue
            row = self._rows[max(available)]
            for symbol in self.symbols:
                rows.append(
                    {
                        "trade_date": normalized,
                        "symbol": symbol,
                        **row,
                    }
                )
        return pd.DataFrame(rows)

    def benchmark_history(self, symbol, n, today):
        return pd.Series([100.0], index=[today]).tail(n)

    def execution_bar(self, symbol: str, trade_date: date):
        day = pd.Timestamp(trade_date)
        row = self._rows.get(day)
        if row is None:
            return None
        return DailyBar(
            symbol=symbol,
            trade_date=trade_date,
            open=row["open"],
            high=row["high"],
            low=row["low"],
            close=row["close"],
            volume=row["volume"],
            amount=row["close"] * row["volume"],
            vwap=row["close"],
            pre_close=10.0,
            limit_up=100.0,
            limit_down=1.0,
            is_st=False,
            suspended=False,
            lot_size=100,
        )


def _context() -> Context:
    ctx = Context()
    ctx.universe = ["600036.SH"]
    ctx.start = "2024-01-02"
    ctx.end = "2024-01-04"
    ctx.cash = 100_000
    # A 10% overnight price gap puts the filled weight above the 50% signal
    # target, so leave room for the broker's execution-price risk guard.
    ctx.max_gross = 0.6
    ctx.max_position_per_stock = 0.6
    return ctx


def test_event_order_feedback_can_retry_and_is_delivered_on_final_day():
    symbol = "600036.SH"
    delivered = []

    def setup(ctx):
        ctx.state["retry"] = False

    def on_universe(ctx, day, snapshot):
        if day.day == 2:
            ctx.buy(symbol, qty=50, reason="first")
        elif ctx.state["retry"]:
            ctx.buy(symbol, qty=100, reason="retry")

    def on_order_result(ctx, result):
        delivered.append(dict(result))
        ctx.state["retry"] = result["reason"] == "BELOW_LOT_SIZE"

    result = run_pandas_backtest(
        ctx=_context(),
        user_globals={
            "setup": setup,
            "on_universe": on_universe,
            "on_order_result": on_order_result,
        },
        protocol="pandas_event",
        provider=_Provider(),
    )

    assert result.order_results == delivered
    assert [(event["date"], event["status"], event["filled_quantity"]) for event in delivered] == [
        ("2024-01-03", "rejected", 0),
        ("2024-01-04", "filled", 100),
    ]
    assert result.account_curve[-1]["positions"] == {symbol: 100}


def test_generate_executes_next_session_with_authoritative_matcher(monkeypatch):
    monkeypatch.delenv("SIM_RIGHTS_AUTO_SUBSCRIBE", raising=False)
    calls = []
    ctx = _context()
    ctx.deal_price = "open"

    def generate(ctx, data):
        calls.append(data.signal_date.date())
        if data.signal_date.date() == date(2024, 1, 2):
            history = data.history("600036.SH", n=1, fields=["close"])
            assert history.iloc[-1]["close"] == 10.0
            return pd.DataFrame({"symbol": ["600036.SH"], "target_weight": [0.5]})
        return pd.DataFrame(columns=["symbol", "target_weight"])

    result = run_pandas_backtest(
        ctx=ctx,
        user_globals={"generate": generate},
        protocol="pandas_signal",
        provider=_Provider(),
    )

    assert calls == [date(2024, 1, 2), date(2024, 1, 3)]
    assert [trade.direction for trade in result.trades] == ["BUY", "SELL"]
    assert [trade.date for trade in result.trades] == ["2024-01-03", "2024-01-04"]
    assert result.trades[0].price == pytest.approx(11.01)
    assert result.trades[0].detail["commission"] >= 5.0
    assert result.trades[1].detail["stamp_duty"] > 0
    assert result.config["engine"] == "pandas"
    assert result.config["price_basis"] == "unadjusted"
    assert result.nav_unadjusted == result.equity
    assert result.nav_hfq is None
    assert result.config["nav_hfq_status"]["status"] == "unavailable"
    assert result.config["rights_auto_subscribe"] is True


def test_generate_and_batch_targets_share_the_same_broker_results(monkeypatch):
    monkeypatch.delenv("SIM_RIGHTS_AUTO_SUBSCRIBE", raising=False)
    monkeypatch.setenv("PANDAS_BACKTEST_VECTORIZED_ENABLED", "true")
    source = """
def generate(ctx, data):
    pass

def generate_batch(data, config):
    pass
"""

    def generate(ctx, data):
        bars = data.bars
        if bars.empty or float(bars.iloc[0]["close"]) <= 20:
            return pd.DataFrame(columns=["symbol", "target_weight"])
        return pd.DataFrame({"symbol": [bars.index[0]], "target_weight": [0.5]})

    def generate_batch(data, config):
        chosen = data.loc[data["close"] > 20, ["trade_date", "symbol"]].copy()
        chosen["target_weight"] = 0.5
        return chosen

    daily = run_pandas_backtest(
        ctx=_context(),
        user_globals={"generate": generate, "generate_batch": generate_batch},
        protocol="pandas_signal",
        source=source,
        provider=_Provider(),
        use_vectorized=False,
    )
    batch = run_pandas_backtest(
        ctx=_context(),
        user_globals={"generate": generate, "generate_batch": generate_batch},
        protocol="pandas_signal",
        source=source,
        provider=_Provider(),
        use_vectorized=None,
    )

    assert batch.config["execution_mode"] == "vectorized"
    assert batch.config["protocol"] == "pandas_signal"
    assert batch.config["requested_execution_mode"] == "auto"
    assert daily.config["execution_mode"] == "daily_generate"
    assert daily.config["requested_execution_mode"] == "daily_generate"
    assert [trade.__dict__ for trade in batch.trades] == [
        trade.__dict__ for trade in daily.trades
    ]
    assert [point.__dict__ for point in batch.equity] == [
        point.__dict__ for point in daily.equity
    ]
    assert [position.__dict__ for position in batch.positions] == [
        position.__dict__ for position in daily.positions
    ]
    assert batch.rejections == daily.rejections
    assert batch.nav_hfq == daily.nav_hfq


def test_generate_rejects_target_qty_and_out_of_universe_symbols():
    code_with_qty = {
        "generate": lambda _ctx, _data: pd.DataFrame(
            {"symbol": ["600036.SH"], "target_weight": [0.5], "target_qty": [100]}
        )
    }
    with pytest.raises(ValueError, match="target_qty is not supported"):
        run_pandas_backtest(
            ctx=_context(),
            user_globals=code_with_qty,
            protocol="pandas_signal",
            provider=_Provider(),
        )

    outside_universe = {
        "generate": lambda _ctx, _data: pd.DataFrame(
            {"symbol": ["000001.SZ"], "target_weight": [0.5]}
        )
    }
    with pytest.raises(ValueError, match="outside the requested universe"):
        run_pandas_backtest(
            ctx=_context(),
            user_globals=outside_universe,
            protocol="pandas_signal",
            provider=_Provider(),
        )


def test_generate_rejects_single_name_over_configured_limit():
    ctx = _context()
    ctx.max_position_per_stock = 0.25
    with pytest.raises(ValueError, match="max_position_per_stock"):
        run_pandas_backtest(
            ctx=ctx,
            user_globals={
                "generate": lambda _ctx, _data: pd.DataFrame(
                    {"symbol": ["600036.SH"], "target_weight": [0.5]}
                )
            },
            protocol="pandas_signal",
            provider=_Provider(),
        )


def test_broker_rejects_fill_that_exceeds_position_cap_after_price_gap():
    ctx = _context()
    ctx.deal_price = "open"
    ctx.max_gross = 0.5
    ctx.max_position_per_stock = 0.5

    def generate(_ctx, data):
        if data.signal_date.date() != date(2024, 1, 2):
            return pd.DataFrame(columns=["symbol", "target_weight"])
        return pd.DataFrame({"symbol": ["600036.SH"], "target_weight": [0.5]})

    result = run_pandas_backtest(
        ctx=ctx,
        user_globals={"generate": generate},
        protocol="pandas_signal",
        provider=_Provider(),
    )

    assert result.trades == []
    assert result.rejections == [
        {
            "date": "2024-01-03",
            "side": "BUY",
            "symbol": "600036.SH",
            "qty": 5000,
            "reason": "MAX_POSITION_PER_STOCK",
        }
    ]


def test_event_strategy_cannot_exceed_configured_max_positions():
    def setup(ctx):
        ctx.universe = ["600036.SH", "000001.SZ"]
        ctx.start = "2024-01-02"
        ctx.end = "2024-01-04"
        ctx.cash = 100_000
        ctx.max_position_per_stock = 0.5
        ctx.max_positions = 1

    def on_bar(ctx, bar):
        if ctx.position(bar.symbol).qty == 0:
            ctx.buy(bar.symbol, weight=0.25)

    result = run_pandas_backtest(
        ctx=Context(),
        user_globals={"setup": setup, "on_bar": on_bar},
        protocol="pandas_event",
        provider=_Provider(symbols=("600036.SH", "000001.SZ")),
    )

    assert len(result.trades) == 1
    assert result.trades[0].symbol == "000001.SZ"
    assert any(
        row["symbol"] == "600036.SH" and row["reason"] == "MAX_POSITIONS"
        for row in result.rejections
    )


def test_worker_uses_prevalidated_stock_pool_snapshot_without_requery(monkeypatch):
    from backend.shared.stock_pool import strategy as pool_strategy

    def unexpected_resolve(*_args, **_kwargs):
        raise AssertionError("admitted task must use the frozen pool snapshot")

    monkeypatch.setattr(pool_strategy, "apply_pool_to_universe", unexpected_resolve)
    ctx = _context()
    ctx.stock_pool = "pool:trusted"

    result = run_pandas_backtest(
        ctx=ctx,
        user_globals={
            "generate": lambda _ctx, _data: pd.DataFrame(
                columns=["symbol", "target_weight"]
            )
        },
        protocol="pandas_signal",
        provider=_Provider(),
        source="def generate(ctx, data):\n    return None\n",
        tenant_id="tenant-a",
        user_id="user-a",
        pool_snapshot={
            "ref": "pool:trusted",
            "pool_id": "pool-123",
            "checksum": "0123456789abcdef",
            "symbols": ["600036.SH"],
            "unfiltered": False,
        },
    )

    assert result.config["pool_checksum"] == "0123456789abcdef"


def test_ctx_portfolio_is_a_read_only_position_snapshot():
    ctx = Context()
    portfolio = ctx.portfolio

    with pytest.raises(TypeError):
        portfolio.positions["600036.SH"] = object()
    with pytest.raises(AttributeError, match="read-only"):
        ctx.portfolio = portfolio
