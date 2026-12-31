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


def test_completed_celery_backtest_verifies_only_owned_strategy(monkeypatch, caplog):
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from backend.services.engine.qlib_app import cache_manager, tasks
    from backend.shared import strategy_storage

    db = create_engine("sqlite://")
    with db.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE strategies (id INTEGER PRIMARY KEY, user_id INTEGER, "
                "is_verified BOOLEAN, updated_at TIMESTAMP)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO strategies (id, user_id, is_verified) "
                "VALUES (134, 1, FALSE), (135, 2, FALSE)"
            )
        )
    sessions = sessionmaker(bind=db)
    monkeypatch.setattr(strategy_storage, "_get_sync_session_factory", lambda: sessions)
    storage = strategy_storage.StrategyStorageService.__new__(
        strategy_storage.StrategyStorageService
    )
    monkeypatch.setattr(
        strategy_storage, "get_strategy_storage_service", lambda: storage
    )
    task = tasks.run_backtest_async
    service = SimpleNamespace(
        initialize=Mock(), run_backtest=AsyncMock(return_value={"status": "completed"})
    )
    monkeypatch.setattr(task, "update_state", Mock())
    monkeypatch.setattr(tasks, "_send_progress_update", Mock())
    monkeypatch.setattr(tasks, "_get_qlib_service_instance", lambda: service)
    monkeypatch.setattr(tasks, "begin_execution", lambda *_: nullcontext())
    monkeypatch.setattr(tasks, "TaskLogCapture", lambda *_, **__: nullcontext())
    monkeypatch.setattr(tasks, "_run_async", asyncio.run)
    monkeypatch.setattr(cache_manager, "get_cache_manager", Mock())

    for strategy_id in ("134", "135"):
        result = task.run(
            {
                "engine": "qlib",
                "strategy_id": strategy_id,
                "user_id": "1",
                "tenant_id": "default",
            }
        )
        assert result["status"] == "completed"
    with db.connect() as connection:
        rows = connection.execute(
            text("SELECT id, is_verified FROM strategies ORDER BY id")
        ).all()
    assert rows == [(134, True), (135, False)]
    assert "未找到当前用户拥有的策略记录" in caplog.text


@pytest.mark.asyncio
async def test_pandas_pool_preflight_keeps_builtin_resolution_read_only(
    monkeypatch, tmp_path
):
    from contextlib import nullcontext
    from importlib import import_module
    from unittest.mock import Mock

    from backend.services.engine.qlib_app.api.backtest import _preflight_pandas_pool
    from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest
    from backend.shared import database_pool

    pool_module = import_module("backend.shared.stock_pool.resolver")
    db = Mock()
    db.execute.return_value.mappings.return_value.first.return_value = None
    monkeypatch.setattr(database_pool, "get_db", lambda: nullcontext(db))
    monkeypatch.setattr(pool_module, "_fetch_builtin_symbols", lambda _: ["600036.SH"])
    monkeypatch.setenv("QM_STOCK_POOL_TXT_DIR", str(tmp_path))
    request = QlibBacktestRequest(
        engine="pandas",
        strategy_type="CustomStrategy",
        strategy_content="def setup(ctx):\n    ctx.stock_pool = 'pool:csi300'\n"
        "def on_bar(ctx, bar):\n    pass\n",
        start_date="2026-08-03",
        end_date="2026-08-05",
        pool_id="pool:csi300",
        tenant_id="default",
        user_id="1",
    )

    await _preflight_pandas_pool(request)

    assert request._trusted_pandas_pool_snapshot["symbols"] == ["600036.SH"]
    assert request.pool_checksum
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_topk_preflight_resolves_fixed_custom_pool_read_only(
    monkeypatch, tmp_path
):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from backend.services.engine.qlib_app.api.backtest import _resolve_topk_fixed_pool
    from backend.shared import database_pool
    from backend.shared.stock_pool.resolver import resolver

    db = Mock()
    db.execute.return_value.mappings.return_value.first.return_value = {
        "pool_id": "test-fixed-id",
        "code": "watch",
        "market": "CN",
        "scope": "global",
    }
    monkeypatch.setattr(database_pool, "get_db", lambda: nullcontext(db))
    monkeypatch.setenv("QM_STOCK_POOL_TXT_DIR", str(tmp_path))
    (tmp_path / "watch.txt").write_text("SH600036\n", encoding="utf-8")
    resolve_row = Mock(wraps=resolver._snapshot_for_row)
    monkeypatch.setattr(resolver, "_snapshot_for_row", resolve_row)
    request = SimpleNamespace(
        quantdb_topk=SimpleNamespace(universe="pool_id:test-fixed-id"),
        tenant_id="default",
        user_id="1",
    )

    snapshot = await _resolve_topk_fixed_pool(request)

    assert snapshot.pool_id == "test-fixed-id"
    assert snapshot.symbols == ["600036.SH"]
    assert resolve_row.call_args.args[2].persist is False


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
