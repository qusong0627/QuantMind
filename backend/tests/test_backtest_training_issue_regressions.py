from pathlib import Path
from unittest.mock import mock_open, patch

import pandas as pd
import pytest

from backend.services.engine.data_platform.quantdb_factor_reader import (
    QuantDBFactorReader,
    sources_for_market,
)
from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestResult
from backend.services.engine.training.local_docker_orchestrator import (
    _host_mem_limit_gb,
)
from backend.shared.stock_pool.materializer import materialize_snapshot
from backend.shared.stock_pool.schemas import PoolSnapshot


def test_named_pool_materializes_independent_owner_snapshots(tmp_path, monkeypatch):
    monkeypatch.setenv("QLIB_PROVIDER_URI", str(tmp_path))
    snapshot = PoolSnapshot(pool_id="pool-1", code="watchlist", symbols=["600036.SH"])
    params = {
        "tenant_id": "tenant-1",
        "user_id": "user-1",
        "start_date": "2026-01-05",
        "end_date": "2026-06-30",
    }
    first = materialize_snapshot(snapshot, **params)
    assert first is not None
    assert materialize_snapshot(snapshot, **params) == first
    assert materialize_snapshot(snapshot, **{**params, "user_id": "user-2"}) != first
    assert (
        materialize_snapshot(snapshot, **{**params, "end_date": "2026-07-31"}) != first
    )
    updated = snapshot.model_copy(update={"symbols": ["600000.SH"]})
    assert materialize_snapshot(updated, **params) != first
    assert (
        Path(first).read_text(encoding="utf-8") == "sh600036\t2026-01-05\t2026-06-30\n"
    )


def test_backtest_history_accepts_legacy_auto_engine():
    result = QlibBacktestResult(backtest_id="historical-run", engine="auto")
    assert result.model_dump()["engine"] == "auto"


@pytest.mark.parametrize(
    ("host_gib", "limit"), [(16, "13g"), (64, "54g"), (123, "104g"), (256, "104g")]
)
def test_training_memory_budget_scales_with_host(host_gib, limit):
    meminfo = f"MemTotal: {host_gib * 1024 * 1024} kB\n"
    with patch("builtins.open", mock_open(read_data=meminfo)):
        assert _host_mem_limit_gb() == limit


def test_alpha_library_uses_same_day_post_adjusted_bars(tmp_path):
    day = pd.Timestamp("2026-01-05")
    factor_dir = tmp_path / "6_ml_datasets/alpha_library/dt=20260105"
    quote_dir = tmp_path / "1_kline_data/daily_backward/dt=20260105"
    factor_dir.mkdir(parents=True)
    quote_dir.mkdir(parents=True)
    pd.DataFrame(
        {"symbol": ["600036.SH"], "time": [day], "a158_example": [1.5]}
    ).to_parquet(factor_dir / "data.parquet", index=False)
    pd.DataFrame(
        {
            "symbol": ["600036.SH"],
            "time": [day],
            "open": [10.0],
            "high": [11.0],
            "low": [9.0],
            "close": [10.5],
            "volume": [1_000],
            "amount": [10_500],
        }
    ).to_parquet(quote_dir / "data.parquet", index=False)
    reader = QuantDBFactorReader(data_dir=tmp_path, market="CN")
    assert "alpha_library" in sources_for_market("CN")
    assert "alpha_library" not in sources_for_market("HK")
    assert reader.describe("alpha_library").ready
    assert reader.factor_columns("alpha_library") == ["a158_example"]
    rows = reader.read_day(
        "alpha_library", features=["a158_example"], trade_date=day.date()
    )
    assert rows[["a158_example", "close"]].values.tolist() == [[1.5, 10.5]]
