"""WP3 样本权重：可交易 mask / ST PIT / 时间衰减（纯函数 + 临时目录）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "docker" / "training" / "sample_weights.py"
)
_spec = importlib.util.spec_from_file_location("qm_sample_weights", _MODULE_PATH)
sw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sw)


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": ["SH600000", "SH600000", "SZ000001"],
            "trade_date": pd.to_datetime(["2024-01-02", "2024-06-03", "2024-01-02"]),
        }
    )


def test_to_suffix_converts_prefix():
    out = sw.to_suffix(pd.Series(["SH600000", "000001.SZ"]))
    assert list(out) == ["600000.SH", "000001.SZ"]


def test_time_decay_only_when_requested():
    frame = _frame()
    w = sw.build_weights(
        frame, quantdb_dir=None, config={"time_decay_half_life_days": 365}, with_decay=True
    )
    assert w[1] == pytest.approx(1.0)
    assert 0.6 < w[0] < 0.8  # 153 天半衰一年
    w_val = sw.build_weights(
        frame, quantdb_dir=None, config={"time_decay_half_life_days": 365}, with_decay=False
    )
    assert list(w_val) == [1.0, 1.0, 1.0]


def test_tradeable_mask_zeroes_blocked(tmp_path: Path):
    mask_dir = tmp_path / "5_technical_derived" / "trade_mask"
    mask_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "dt": [20240102, 20240102],
            "symbol": ["600000.SH", "000001.SZ"],
            "blocked_long": [True, False],
            "blocked_short": [False, False],
        }
    ).to_parquet(mask_dir / "trade_mask.parquet")

    w = sw.build_weights(
        _frame(), quantdb_dir=tmp_path, config={"tradeable_mask": True}, with_decay=False
    )
    assert w[0] == 0.0
    assert w[1] == 1.0
    assert w[2] == 1.0


def test_st_cache_zeroes_rows(tmp_path: Path):
    cache = tmp_path / "factor_research" / "st_pit_cache"
    cache.mkdir(parents=True)
    pd.DataFrame(
        {"time": ["20240102", "20240103"], "is_st": [True, False]}
    ).to_parquet(cache / "000001.SZ.parquet")

    w = sw.build_weights(
        _frame(), quantdb_dir=tmp_path, config={"st": True}, with_decay=False
    )
    assert w[2] == 0.0
    assert w[0] == 1.0


def test_missing_mask_fails_closed(tmp_path: Path):
    with pytest.raises(RuntimeError):
        sw.build_weights(
            _frame(), quantdb_dir=tmp_path, config={"tradeable_mask": True}, with_decay=False
        )


def test_non_cn_rejected(tmp_path: Path):
    with pytest.raises(RuntimeError):
        sw.build_weights(
            _frame(),
            quantdb_dir=tmp_path,
            config={"tradeable_mask": True},
            market="HK",
            with_decay=False,
        )


def test_date_equal_equalizes_date_totals():
    frame = pd.DataFrame({
        "symbol": ["SH600000", "SH600001", "SH600002", "SZ000001"],
        "trade_date": pd.to_datetime(
            ["2024-01-02", "2024-01-02", "2024-01-02", "2024-06-03"]
        ),
    })
    w = sw.build_weights(
        frame, quantdb_dir=None, config={"date_equal": True}, with_decay=True
    )
    d = pd.Series(w).groupby(frame["trade_date"]).sum()
    assert d.iloc[0] == pytest.approx(d.iloc[1])
    assert sum(w) == pytest.approx(len(frame))

    # 验证集不应用日等权（with_decay=False）
    w_val = sw.build_weights(
        frame, quantdb_dir=None, config={"date_equal": True}, with_decay=False
    )
    assert list(w_val) == [1.0, 1.0, 1.0, 1.0]


def test_new_listing_days_zeroes_recent(tmp_path: Path):
    detail_dir = tmp_path / "2_base_sector" / "instrument_detail"
    detail_dir.mkdir(parents=True)
    pd.DataFrame({
        "Symbol": ["600000.SH", "000001.SZ"],
        "J_start": ["20231201", "20230101"],
    }).to_parquet(detail_dir / "instrument_detail.parquet")
    frame = pd.DataFrame({
        "symbol": ["SH600000", "SZ000001"],
        "trade_date": pd.to_datetime(["2024-01-02", "2024-06-03"]),
    })
    w = sw.build_weights(
        frame, quantdb_dir=tmp_path, config={"new_listing_days": 120}, with_decay=False
    )
    assert w[0] == 0.0   # 上市约 32 天，120 天内
    assert w[1] == 1.0   # 上市约 520 天


def test_new_listing_missing_detail_fails_closed(tmp_path: Path):
    with pytest.raises(RuntimeError):
        sw.build_weights(
            _frame(), quantdb_dir=tmp_path, config={"new_listing_days": 120},
            with_decay=False,
        )


def test_summarize_weights_audit():
    frame = pd.DataFrame({
        "symbol": ["A", "B", "C", "D"],
        "trade_date": pd.to_datetime(["2024-01-02", "2024-01-02", "2024-01-02", "2024-06-03"]),
    })
    out = sw.summarize_weights(np.array([0.0, 1.0, 1.0, 2.0]), frame)
    assert out["rows"] == 4
    assert out["zero_rows"] == 1
    assert out["zero_pct"] == 25.0
    assert out["mean"] == 1.0
    assert out["date_count"] == 2


def test_capacity_and_lot_zero_weights(tmp_path):
    pit_dir = tmp_path / "5_technical_derived" / "pit_universe"
    pit_dir.mkdir(parents=True)
    pd.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ"],
        "trade_date": pd.to_datetime(["2024-01-02"] * 3),
        "amount20": [1000.0, 1.0, 1000.0],
    }).to_parquet(pit_dir / "pit_universe.parquet")
    frame = pd.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ"],
        "trade_date": pd.to_datetime(["2024-01-02"] * 3),
        "close": [10.0, 10.0, 1000.0],
    })
    w = sw.build_weights(
        frame,
        quantdb_dir=tmp_path,
        config={
            "capacity": True,
            "capital_per_name": 50_000,
            "max_participation": 0.10,
            "min_lot": 100,
        },
        market="CN",
        with_decay=False,
    )
    assert w.tolist() == [1.0, 0.0, 0.0]
