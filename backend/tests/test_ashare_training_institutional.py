"""A股机构级训练验证：可交易/ST/新股/日等权/T+1/无前视/真实数据体检。"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_REPO = Path(__file__).resolve().parents[2]
_TRAINING_DIR = _REPO / "docker" / "training"
if str(_TRAINING_DIR) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(_TRAINING_DIR))

_sw_path = _TRAINING_DIR / "sample_weights.py"
_spec = importlib.util.spec_from_file_location("qm_sample_weights_inst", _sw_path)
sw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sw)

from preprocessing import cross_sectional_preprocess  # noqa: E402


def _quantdb(tmp_path: Path) -> Path:
    mask_dir = tmp_path / "5_technical_derived" / "trade_mask"
    mask_dir.mkdir(parents=True)
    pd.DataFrame({
        "dt": [20240603],
        "symbol": ["600001.SH"],
        "blocked_long": [True],
        "blocked_short": [False],
    }).to_parquet(mask_dir / "trade_mask.parquet")

    st_dir = tmp_path / "factor_research" / "st_pit_cache"
    st_dir.mkdir(parents=True)
    pd.DataFrame({"time": ["20240603"], "is_st": [True]}).to_parquet(
        st_dir / "600002.SH.parquet"
    )

    detail_dir = tmp_path / "2_base_sector" / "instrument_detail"
    detail_dir.mkdir(parents=True)
    pd.DataFrame({
        "Symbol": ["600000.SH", "600001.SH", "600002.SH", "600003.SH"],
        "J_start": ["20200101", "20200101", "20200101", "20240501"],
    }).to_parquet(detail_dir / "instrument_detail.parquet")
    return tmp_path


def test_ashare_sample_weight_composition(tmp_path: Path):
    q = _quantdb(tmp_path)
    frame = pd.DataFrame({
        "symbol": ["SH600000", "SH600001", "SH600002", "SH600003"],
        "trade_date": pd.to_datetime(["2024-06-03"] * 4),
    })
    cfg = {
        "tradeable_mask": True,
        "st": True,
        "new_listing_days": 120,
        "date_equal": True,
    }
    w = sw.build_weights(frame, quantdb_dir=q, config=cfg, market="CN", with_decay=True)
    # 600001 涨停买不进、600002 ST、600003 新股 <120 天 → 0
    assert list(w) == pytest.approx([4.0, 0.0, 0.0, 0.0])
    stats = sw.summarize_weights(w, frame)
    assert stats["zero_rows"] == 3
    assert stats["zero_pct"] == 75.0


def test_date_equal_then_time_decay_order(tmp_path: Path):
    frame = pd.DataFrame({
        "symbol": ["A", "B", "C", "D"],
        "trade_date": pd.to_datetime(
            ["2024-01-02", "2024-01-02", "2024-01-02", "2024-06-03"]
        ),
    })
    val = frame[["trade_date"]].copy()
    val["weight"] = sw.build_weights(
        frame, quantdb_dir=None, config={"date_equal": True}, with_decay=True
    )
    by_date = val.groupby("trade_date")["weight"].sum()
    decayed = sw.build_weights(
        frame,
        quantdb_dir=None,
        config={"date_equal": True, "time_decay_half_life_days": 365},
        with_decay=True,
    )
    by_date_decay = pd.Series(decayed).groupby(frame["trade_date"]).sum()
    # 新日期权重应高于旧日期；同日内每行等权
    assert by_date_decay.iloc[1] > by_date_decay.iloc[0]
    assert by_date.iloc[1] == pytest.approx(by_date.iloc[0])


def test_new_listing_missing_detail_fails_closed(tmp_path: Path):
    frame = pd.DataFrame({
        "symbol": ["SH600000"],
        "trade_date": pd.to_datetime(["2024-06-03"]),
    })
    with pytest.raises(RuntimeError):
        sw.build_weights(
            frame,
            quantdb_dir=tmp_path,
            config={"new_listing_days": 120},
            market="CN",
            with_decay=True,
        )


def test_target_open_t1_contract():
    from backend.shared.training.target_spec import spec_from_label_fields

    spec = spec_from_label_fields(
        {
            "target_horizon_days": 10,
            "target_mode": "return",
            "execution_price": "open",
            "label_transform": "rank",
        },
        market="CN",
    )
    assert spec.entry.price == "open"
    assert spec.entry.lag_days == 1
    assert spec.exit.price == "close"
    assert spec.horizon_days == 10


def test_preprocessing_never_reads_future_dates() -> None:
    day1 = {"trade_date": pd.to_datetime(["2020-01-06"] * 3), "f1": [1.0, 2.0, 3.0]}
    day2 = {"trade_date": pd.to_datetime(["2020-01-07"] * 3), "f1": [10.0, 20.0, 30.0]}
    base = pd.DataFrame({**day1, **day2})
    a = cross_sectional_preprocess(base.copy(), ["f1"], enabled=True).reset_index(drop=True)

    mutated = pd.DataFrame({
        "trade_date": pd.to_datetime(["2020-01-06"] * 3 + ["2020-01-07"] * 3),
        "f1": [1.0, 2.0, 3.0, -999.0, 999.0, 0.0],
    })
    b = cross_sectional_preprocess(mutated, ["f1"], enabled=True).reset_index(drop=True)
    pd.testing.assert_series_equal(a.loc[:2, "f1"], b.loc[:2, "f1"], check_exact=True)


@pytest.mark.integration
def test_real_quantdb_ashare_audit():
    root = Path(os.environ.get("QM_QUANTDB_DATA_DIR") or "/data/quantdb")
    mask = root / "5_technical_derived" / "trade_mask" / "trade_mask.parquet"
    if not mask.is_file():
        pytest.skip(f"QuantDB trade_mask 不存在: {mask}")

    df = pd.read_parquet(mask, columns=["dt", "symbol", "blocked_long"])
    assert len(df) > 100_000
    assert df["symbol"].nunique() > 1_000
    assert int(df["blocked_long"].sum()) > 0
    assert int(df["dt"].max()) >= 20250101

    st_dir = root / "factor_research" / "st_pit_cache"
    if st_dir.is_dir():
        assert len(list(st_dir.glob("*.parquet"))) > 100

    detail = root / "2_base_sector" / "instrument_detail" / "instrument_detail.parquet"
    if detail.is_file():
        d = pd.read_parquet(detail, columns=["Symbol", "J_start"])
        j = pd.to_datetime(d["J_start"].astype(str), format="%Y%m%d", errors="coerce")
        assert j.notna().sum() > 1_000


def test_industry_excess_target_contract():
    from backend.shared.training.target_spec import spec_from_label_fields

    spec = spec_from_label_fields(
        {
            "target_horizon_days": 10,
            "target_mode": "return",
            "execution_price": "open",
            "label_transform": "industry_excess_rank",
        },
        market="CN",
    )
    assert spec.transform.type == "industry_excess_rank"
    assert spec.entry.price == "open"


def test_top_tail_classification_target_contract():
    from backend.shared.training.target_spec import spec_from_label_fields

    spec = spec_from_label_fields(
        {
            "target_horizon_days": 10,
            "target_mode": "classification",
            "execution_price": "open",
            "label_transform": "top_tail",
            "label_top_pct": 0.2,
        },
        market="CN",
    )
    assert spec.family == "classification_binary"
    assert spec.transform.type == "top_tail"
