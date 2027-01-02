"""Tests for model prediction score injection into custom pandas_event callbacks."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from backend.services.engine.strategy_lab.engine.pandas_engine import (
    _load_model_scores_by_date,
    run_pandas_backtest,
)
from backend.services.engine.strategy_lab.sdk.context import Context


def test_load_model_scores_parquet_multiindex_and_prefix_normalization(tmp_path: Path):
    idx = pd.MultiIndex.from_tuples(
        [
            (pd.Timestamp("2026-01-02"), "SH600000"),
            (pd.Timestamp("2026-01-02"), "SZ000001"),
            (pd.Timestamp("2026-01-02"), "SH600519"),  # outside universe
            (pd.Timestamp("2026-01-05"), "SH600000"),
            (pd.Timestamp("2026-01-09"), "SH600000"),  # outside date range
        ],
        names=["datetime", "instrument"],
    )
    frame = pd.DataFrame({"score": [0.8, 0.2, 0.9, -0.5, 1.2]}, index=idx)
    pred_path = tmp_path / "pred.parquet"
    frame.to_parquet(pred_path)

    scores, meta = _load_model_scores_by_date(
        str(pred_path),
        start=date(2026, 1, 2),
        end=date(2026, 1, 5),
        symbols=["600000.SH", "000001.SZ"],
        model_id="mdl_test",
    )

    assert scores == {
        date(2026, 1, 2): {"600000.SH": 0.8, "000001.SZ": 0.2},
        date(2026, 1, 5): {"600000.SH": -0.5},
    }
    assert meta == {
        "source": "model_pred_file",
        "model_id": "mdl_test",
        "pit_verified": False,
        "artifact_file": "pred.parquet",
        "date_count": 2,
        "rows_in_range": 3,
    }


def test_load_model_scores_pkl_series_fallback(tmp_path: Path):
    idx = pd.MultiIndex.from_tuples(
        [
            (pd.Timestamp("2026-01-02"), "SZ000001"),
            (pd.Timestamp("2026-01-02"), "SH600000"),
        ],
        names=["datetime", "instrument"],
    )
    series = pd.Series([0.3, float("nan")], index=idx)
    pred_path = tmp_path / "pred.pkl"
    series.to_pickle(pred_path)

    scores, meta = _load_model_scores_by_date(
        str(pred_path),
        start=date(2026, 1, 2),
        end=date(2026, 1, 2),
        symbols=["000001.SZ", "600000.SH"],
        model_id="mdl_pkl",
    )
    assert scores == {date(2026, 1, 2): {"000001.SZ": 0.3}}
    assert meta["artifact_file"] == "pred.pkl"
    assert meta["pit_verified"] is False


class _MinimalProvider:
    def __init__(self):
        self.symbols = ["000001.SZ", "600000.SH"]
        self._days = [
            pd.Timestamp("2026-01-02"),
            pd.Timestamp("2026-01-05"),
            pd.Timestamp("2026-01-06"),
        ]

    def calendar(self, start, end):
        return [d for d in self._days if start <= d <= end]

    def trading_days(self, start, end):
        return [d.date() for d in self._days if start <= d.date() <= end]

    def snapshot(self, date=None, symbols=None):
        return pd.DataFrame(
            {"open": [10.0, 20.0], "high": [10.5, 20.5], "low": [9.8, 19.8], "close": [10.2, 20.1], "volume": [1000.0, 2000.0]},
            index=pd.Index(symbols or self.symbols, name="symbol"),
        )

    def execution_bar(self, symbol, trade_date):
        from backend.services.simulation.services.local_market_data import DailyBar

        px = 10.2 if symbol == "000001.SZ" else 20.1
        return DailyBar(
            symbol=symbol,
            trade_date=trade_date,
            open=px,
            high=px,
            low=px,
            close=px,
            volume=1_000_000.0,
            amount=px * 1_000_000.0,
            vwap=px,
            pre_close=px,
            limit_up=px * 1.1,
            limit_down=px * 0.9,
            is_st=False,
            suspended=False,
            lot_size=100,
        )

    def benchmark_close_on(self, today):
        return 4000.0

    def data_version(self):
        return {"digest": "test-digest"}


def test_pandas_event_receives_model_scores_in_snapshot(tmp_path: Path):
    idx = pd.MultiIndex.from_tuples(
        [
            (pd.Timestamp("2026-01-02"), "000001.SZ"),
            (pd.Timestamp("2026-01-02"), "600000.SH"),
            (pd.Timestamp("2026-01-05"), "000001.SZ"),
            (pd.Timestamp("2026-01-05"), "600000.SH"),
            (pd.Timestamp("2026-01-06"), "000001.SZ"),  # execution boundary day
        ],
        names=["datetime", "instrument"],
    )
    pred_path = tmp_path / "pred.parquet"
    pd.DataFrame({"score": [0.91, 0.12, -0.3, 0.77, 9.99]}, index=idx).to_parquet(
        pred_path
    )

    seen: dict[str, dict[str, float]] = {}
    code = """
def setup(ctx):
    ctx.universe = ["000001.SZ", "600000.SH"]
    ctx.start = "2026-01-02"
    ctx.end = "2026-01-06"
    ctx.cash = 1000000.0
    ctx.max_positions = 2
    ctx.max_position_per_stock = 0.5

def on_universe(ctx, date, snapshot):
    if "score" in snapshot.columns:
        ctx.state[date.strftime("%Y-%m-%d")] = {
            str(k): float(v) for k, v in snapshot["score"].dropna().items()
        }
"""
    ns: dict = {}
    exec(compile(code, "<test>", "exec"), ns)
    ctx = Context()
    ctx._configure_engine("pandas")
    result = run_pandas_backtest(
        ctx=ctx,
        user_globals=ns,
        protocol="pandas_event",
        source=code,
        provider=_MinimalProvider(),
        model_pred_path=str(pred_path),
        model_id="mdl_event_test",
    )
    seen.update(ctx.state)
    assert result.status == "success"
    assert seen == {
        "2026-01-02": {"000001.SZ": 0.91, "600000.SH": 0.12},
        "2026-01-05": {"000001.SZ": -0.3, "600000.SH": 0.77},
    }
    assert result.config["model_id"] == "mdl_event_test"
    assert result.config["signal_meta"]["source"] == "model_pred_file"
    assert result.config["signal_meta"]["pit_verified"] is False
    assert result.config["signal_meta"]["rows_in_range"] == 5


def test_skip_missing_filters_model_ranking_after_digest_check(tmp_path):
    from backend.shared.stock_pool.normalize import checksum_symbols
    from backend.shared.strategy_runtime.quantdb_topk import (
        TOPK_EVENT_SOURCE, QuantDBTopKSpec, load_model_pred_scores,
    )

    provider = _MinimalProvider()
    requested = list(provider.symbols)
    provider.symbols = requested[:1]
    provider.skipped_symbols = {requested[1]: "missing_features_daily.is_st"}
    days = [day.date() for day in provider._days]
    path = tmp_path / "pred.parquet"
    raw = pd.DataFrame(
        [(pd.Timestamp(day), sym, score) for day in days[:-1]
         for sym, score in zip(requested, [1.0, 9.0], strict=True)],
        columns=["trade_date", "symbol", "pred"],
    )
    raw.to_parquet(path)
    spec = QuantDBTopKSpec(symbols=requested, model_id="test", require_full_coverage=False)
    digest = load_model_pred_scores(spec, None, days, frame=raw).digest

    def run(**options):
        ctx = Context()
        ctx.universe = requested.copy()
        ctx.start, ctx.end = days[0].isoformat(), days[-1].isoformat()
        ctx.max_positions = 1
        ctx.cash = 1_000_000
        ctx.max_position_per_stock = 1
        return run_pandas_backtest(
            ctx=ctx, provider=provider, protocol="pandas_event", source=TOPK_EVENT_SOURCE,
            user_globals={"setup": lambda ctx: None, "on_universe": lambda *_: None},
            quantdb_topk={**spec.model_dump(), "expected_signal_digest": digest, **options},
            quantdb_topk_pred_path=str(path),
        )

    result = run()
    assert result.config["signal_meta"]["signal_digest"] == digest
    assert result.config["resolved_symbols"] == provider.symbols
    assert result.config["pool_checksum"] == checksum_symbols(provider.symbols)
    assert all(d["ranked"] == provider.symbols for d in result.config["topk_decisions"])
    with pytest.raises(ValueError, match="digest"):
        run(expected_signal_digest="0" * 64)
    with pytest.raises(ValueError, match="universe changed"):
        run(require_full_coverage=True)
    provider.skipped_symbols[requested[1]] = "skipped_flat_factor"
    assert run().config["resolved_symbols"] == provider.symbols
    for reason in ("corporate_action_unverified:later mismatch", "invalid_features_daily_is_st"):
        provider.skipped_symbols[requested[1]] = reason
        with pytest.raises(ValueError, match="Unverified") as error:
            run()
        assert f"{requested[1]}={reason}" in str(error.value)


def test_event_no_scores_on_signal_days_is_an_error(tmp_path):
    path = tmp_path / "pred.parquet"
    pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-06")],
                  "symbol": ["600000.SH"], "pred": [1.0]}).to_parquet(path)
    ctx = Context()
    ctx.universe = ["600000.SH"]
    ctx.start, ctx.end = "2026-01-02", "2026-01-06"
    ctx.cash = 100_000
    with pytest.raises(ValueError, match="No valid model predictions"):
        run_pandas_backtest(
            ctx=ctx, provider=_MinimalProvider(), protocol="pandas_event",
            user_globals={"setup": lambda ctx: None, "on_universe": lambda *_: None},
            model_pred_path=str(path), model_id="model",
        )
