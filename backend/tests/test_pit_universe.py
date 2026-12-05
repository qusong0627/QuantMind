"""P1.1 PIT universe 构建/过滤的机构验证。"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

import importlib.util

_PATH = _REPO / "backend" / "shared" / "training" / "pit_universe.py"
_spec = importlib.util.spec_from_file_location("qm_pit_universe", _PATH)
pit = importlib.util.module_from_spec(_spec)
sys.modules["qm_pit_universe"] = pit
_spec.loader.exec_module(pit)
apply_pit_universe = pit.apply_pit_universe
build_pit_universe = pit.build_pit_universe
load_pit_universe = pit.load_pit_universe


def _write_day(root: Path, sub: str, day: str, rows: list[dict]) -> None:
    d = root / "1_kline_data" / sub / f"dt={day}"
    d.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(d / "data.parquet")


def test_build_and_apply_pit_universe(tmp_path: Path):
    root = tmp_path / "quantdb"
    for day in ("20240102", "20240103"):
        _write_day(root, "daily_forward", day, [
            {"symbol": "000001.SZ", "time": day, "open": 10, "high": 10, "low": 10, "close": 10, "volume": 1000, "amount": 1e7},
            {"symbol": "000002.SZ", "time": day, "open": 10, "high": 10, "low": 10, "close": 10, "volume": 1000, "amount": 1e7},
        ])
        _write_day(root, "daily_forward_delisted", day, [
            {"symbol": "000003.SZ", "time": day, "open": 8, "high": 8, "low": 8, "close": 8, "volume": 500, "amount": 4e6},
        ])
    det = root / "2_base_sector" / "instrument_detail"
    det.mkdir(parents=True)
    pd.DataFrame({
        "Symbol": ["000001.SZ", "000002.SZ"],
        "J_start": ["20200101", "20231231"],
    }).to_parquet(det / "instrument_detail.parquet")
    mask = root / "5_technical_derived" / "trade_mask"
    mask.mkdir(parents=True)
    pd.DataFrame({
        "dt": [20240102, 20240102],
        "symbol": ["000001.SZ", "000002.SZ"],
        "blocked_long": [False, True],
        "blocked_short": [False, False],
    }).to_parquet(mask / "trade_mask.parquet")
    st = root / "factor_research" / "st_pit_cache"
    st.mkdir(parents=True)
    pd.DataFrame({
        "symbol": ["000003.SZ"], "time": ["20240102"], "is_st": [True]
    }).to_parquet(st / "000003.SZ.parquet")

    audit = build_pit_universe(root, tmp_path / "out", liquid_amount20=5e6, new_listing_days=120)
    assert audit["rows"] == 6
    assert audit["symbols"] == 3
    assert audit["delisted_symbols"] == 1

    uni = load_pit_universe(audit["path"])
    c = uni[uni["symbol"] == "000003.SZ"].iloc[0]
    assert bool(c["delisted"]) is True
    b = uni[(uni["symbol"] == "000002.SZ") & (uni["trade_date"] == pd.Timestamp("2024-01-02"))].iloc[0]
    assert bool(b["is_new"]) is True
    assert bool(b["blocked_long"]) is True
    assert bool(b["in_liquid_a"]) is False

    frame = pd.DataFrame({
        "symbol": ["SH600000", "SZ000001", "SZ000003"],
        "trade_date": pd.to_datetime(["2024-01-02", "2024-01-02", "2024-01-02"]),
        "x": [1, 2, 3],
    })
    out = apply_pit_universe(frame, uni, mode="all_a")
    assert set(out["symbol"]) == {"SZ000001", "SZ000003"}
    liquid = apply_pit_universe(frame, uni, mode="liquid_a")
    assert "SZ000001" in set(liquid["symbol"])


def test_pool_binding_resolves_all_a_pit(tmp_path: Path):
    root = tmp_path / "quantdb"
    for day in ("20240102",):
        _write_day(root, "daily_forward", day, [
            {"symbol": "000001.SZ", "time": day, "open": 10, "high": 10, "low": 10, "close": 10, "volume": 1000, "amount": 1e7},
        ])
        _write_day(root, "daily_forward_delisted", day, [
            {"symbol": "000001.SZ", "time": day, "open": 10, "high": 10, "low": 10, "close": 10, "volume": 1000, "amount": 1e7},
        ])
    det = root / "2_base_sector" / "instrument_detail"
    det.mkdir(parents=True)
    pd.DataFrame({"Symbol": ["000001.SZ"], "J_start": ["20200101"]}).to_parquet(det / "instrument_detail.parquet")
    mask = root / "5_technical_derived" / "trade_mask"
    mask.mkdir(parents=True)
    pd.DataFrame({"dt": [20240102], "symbol": ["000001.SZ"], "blocked_long": [False], "blocked_short": [False]}).to_parquet(mask / "trade_mask.parquet")
    st = root / "factor_research" / "st_pit_cache"
    st.mkdir(parents=True)
    pd.DataFrame({"symbol": ["000001.SZ"], "time": ["20240102"], "is_st": [False]}).to_parquet(st / "000001.SZ.parquet")
    build_pit_universe(root, tmp_path / "out")
    from backend.services.engine.training.pool_binding import resolve_training_pool
    out = resolve_training_pool({"pool_id": "pool:all_a_pit", "quantdb_dir": str(root), "pit_universe_path": str(tmp_path / "out" / "pit_universe.parquet")})
    assert out["pit_universe_mode"] == "all_a"
    assert out["pool_symbols"] == ["000001.SZ"]
    assert out["pit_universe_path"] == "5_technical_derived/pit_universe/pit_universe.parquet"


@pytest.mark.integration
def test_real_pit_universe_audit():
    path = Path("/data/quantdb/5_technical_derived/pit_universe/pit_universe.parquet")
    if not path.is_file():
        pytest.skip("PIT universe 未构建")
    uni = load_pit_universe(path, start="2024-01-02", end="2024-01-02")
    assert len(uni) > 2000
    assert uni["symbol"].nunique() > 2000
    # 退市股 000004.SZ 在 2016 年后应仍存在（PIT 宇宙不能只剩当前成分）
    hist = load_pit_universe(path, start="2016-01-04", end="2016-01-04")
    assert "000004.SZ" in set(hist["symbol"])
    assert bool(hist[hist["symbol"] == "000004.SZ"].iloc[0]["delisted"]) is True
