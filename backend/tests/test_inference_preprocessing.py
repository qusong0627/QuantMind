"""推理端与训练端截面预处理口径（P5.1）回归。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from backend.services.engine.inference.preprocessing import preprocess_features  # noqa: E402


def _frame():
    dt = pd.to_datetime(["2024-01-02"] * 10 + ["2024-01-03"] * 10)
    return pd.DataFrame({
        "trade_date": dt,
        "f1": [1, 2, 3, 4, 5, 6, 7, 8, 9, np.nan] * 2,
        "f2": np.arange(20, dtype=float),
        "ind_code_l1": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9] * 2,
    })


def test_sentinel_and_median_fill_before_zscore():
    df = _frame()
    df.loc[0, "f1"] = -1
    meta = {"preprocessing": {
        "enabled": True, "winsor": True, "fill": "median",
        "standardize": "zscore", "missing_sentinels": [-1],
    }}
    out = preprocess_features(df, ["f1", "f2", "ind_code_l1"], meta)
    assert out["ind_code_l1"].tolist() == df["ind_code_l1"].tolist()
    assert np.isfinite(out.loc[0, "f1"])
    # 每日截面 zscore 均值约 0
    assert abs(float(out.loc[:9, "f1"].mean())) < 1e-6


def test_rank_and_robust_modes():
    df = _frame()
    rank = preprocess_features(
        df, ["f1", "f2"],
        {"preprocessing": {"enabled": True, "fill": "median", "standardize": "rank"}},
    )
    assert float(rank["f1"].min()) >= -0.5 and float(rank["f1"].max()) <= 0.5
    robust = preprocess_features(
        df, ["f1", "f2"],
        {"preprocessing": {"enabled": True, "fill": "zero", "standardize": "robust"}},
    )
    assert np.isfinite(robust[["f1", "f2"]].to_numpy()).all()
