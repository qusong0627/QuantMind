import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest


def test_backtest_router_and_celery_task_can_import_without_qlib():
    repo = Path(__file__).resolve().parents[2]
    code = """
import sys
from importlib.abc import MetaPathFinder

class BlockQlib(MetaPathFinder):
    def find_spec(self, fullname, *args):
        if fullname == "qlib" or fullname.startswith("qlib."):
            raise AssertionError(f"unexpected import: {fullname}")

sys.meta_path.insert(0, BlockQlib())
from backend.services.engine.qlib_app.api.backtest import router
from backend.services.engine.qlib_app.tasks import run_backtest_async

assert router.routes
assert run_backtest_async.name == "qlib_app.tasks.run_backtest_async"
assert not any(name == "qlib" or name.startswith("qlib.") for name in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=repo, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("legacy_buy", [False, True])
def test_trade_statistics_match_pandas_fills(legacy_buy):
    from backend.services.engine.qlib_app.services.risk_analyzer import RiskAnalyzer
    from backend.services.engine.qlib_app.services.trade_metrics_utils import (
        summarize_trade_matching,
    )
    from backend.services.engine.qlib_app.services.trade_stats_service import (
        TradeStatsService,
    )

    buy_fields = (
        {"action": "buy", "quantity": 100}
        if legacy_buy
        else {"direction": "BUY", "qty": 100}
    )
    trades = pd.DataFrame(
        [
            {"date": "2026-11-03", "symbol": "600036.SH", "price": 30, **buy_fields},
            {
                "date": "2026-11-04",
                "symbol": "600036.SH",
                "price": 31,
                "direction": "BUY",
                "qty": 300,
            },
            {
                "date": "2026-11-06",
                "symbol": "600036.SH",
                "price": 32,
                "direction": "SELL",
                "qty": 400,
            },
        ],
        index=[0, 0, 1],
    )

    summary = summarize_trade_matching(trades)
    assert summary["open_buy_trades"] == 0
    assert summary["closed_trades"]["quantity"].tolist() == [100, 300]
    assert summary["closed_trades"]["pnl"].tolist() == [200, 300]
    assert RiskAnalyzer._derive_holding_days_from_trades_for_stats(
        trades, "date"
    ).tolist() == [2.25]
    assert TradeStatsService()._derive_holding_days_from_trades(trades).tolist() == [2.25]


@pytest.mark.asyncio
async def test_qlib_preflight_resolves_owned_pool_file(monkeypatch, tmp_path):
    from fastapi import HTTPException

    from backend.services.engine.qlib_app.api.backtest import _preflight_qlib_pool
    from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest

    monkeypatch.setenv("QM_STOCK_POOL_TXT_DIR", str(tmp_path))
    pool = tmp_path / "u00000001"
    pool.mkdir()
    members = pool / "watch.txt"
    members.write_text("600036.SH\n", encoding="utf-8")
    request = QlibBacktestRequest(
        engine="qlib", universe=str(members), user_id="00000001", tenant_id="default"
    )
    await _preflight_qlib_pool(request)
    assert request.pool_checksum

    request.user_id = "00000002"
    with pytest.raises(HTTPException) as caught:
        await _preflight_qlib_pool(request)
    assert "another user or tenant" in caught.value.detail["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model_source", ["explicit_system_model", "user_default"])
async def test_only_exact_system_model_can_supply_public_offline_scores(
    monkeypatch, tmp_path, model_source
):
    from datetime import date
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from backend.services.engine.qlib_app.api.backtest import _preflight_backtest_engine
    from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest
    from backend.services.engine.qlib_app.services import topk_model_input

    root = tmp_path / "production"
    model_dir = root / "test"
    model_dir.mkdir(parents=True)
    monkeypatch.setenv("MODELS_PRODUCTION", str(root))
    days = [date(2026, 8, day) for day in (3, 4, 5)]
    symbols = ["000001.SZ", "000002.SZ", "000333.SZ", "600036.SH", "600519.SH"]
    pd.DataFrame(
        [
            {"trade_date": pd.Timestamp(day), "symbol": symbol, "pred": float(rank)}
            for day in days[:-1]
            for rank, symbol in enumerate(symbols)
        ]
    ).to_parquet(model_dir / "pred.parquet", index=False)
    registry = topk_model_input.model_registry_service
    monkeypatch.setattr(registry, "get_model", AsyncMock(return_value=None))
    monkeypatch.setattr(
        registry,
        "resolve_effective_model",
        AsyncMock(
            return_value=SimpleNamespace(
                effective_model_id="sys-test",
                model_source=model_source,
                storage_path=str(model_dir),
                status="active",
            )
        ),
    )
    monkeypatch.setattr(topk_model_input.QDB, "trading_days", lambda *_: days)
    monkeypatch.setenv("PANDAS_BACKTEST_ENABLED", "true")
    monkeypatch.setenv("PANDAS_BACKTEST_AUTO_ROUTE", "true")
    request = QlibBacktestRequest(
        engine="auto",
        strategy_type="TopkDropout",
        strategy_params={"topk": 5, "n_drop": 1},
        start_date="2026-08-03",
        end_date="2026-08-05",
        deal_price="open",
        initial_capital=1_000_000,
        commission=0.00025,
        min_commission=5,
        stamp_duty=0.0005,
        transfer_fee=0.00001,
        min_transfer_fee=0,
        transfer_fee_all_markets=True,
        impact_cost_coefficient=0,
        execution_slippage_bps=0,
        quantdb_topk={
            "symbols": symbols,
            "model_id": "sys-test",
            "prediction_source": "offline",
        },
    )
    _preflight_backtest_engine(request)
    assert request.engine == "pandas"
    if model_source == "user_default":
        with pytest.raises(ValueError, match="模型不可用"):
            await topk_model_input.admit_topk_prediction(request)
        return

    await topk_model_input.admit_topk_prediction(request)
    scores = topk_model_input.read_topk_prediction(request)
    assert scores.digest == request.quantdb_topk.expected_signal_digest
    assert set(scores.scores[days[0]]) == set(symbols)
