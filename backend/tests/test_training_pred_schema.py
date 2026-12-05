"""pred.parquet 落盘列裁剪测试。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

_TRAINING_DIR = Path(__file__).resolve().parents[2] / "docker" / "training"
if str(_TRAINING_DIR) not in sys.path:
    sys.path.insert(0, str(_TRAINING_DIR))

from data.pred_schema import PRED_PARQUET_COLUMNS, compact_pred_frame  # noqa: E402


def test_compact_keeps_canonical_columns_only() -> None:
    df = pd.DataFrame({
        "symbol": ["SH600000", "SZ000001"],
        "trade_date": pd.to_datetime(["2024-01-02", "2024-01-02"]),
        "label": [0.01, -0.02],
        "pred": [0.5, -0.3],
        "split": ["test", "test"],
        "pred_vol": [0.02, 0.03],
        "open": [10.0, 20.0],
        "close": [10.1, 19.8],
        "label_return": [0.01, -0.02],
        "fun_total_mv": [1e10, 2e10],
    })
    out = compact_pred_frame(df)
    assert list(out.columns) == list(PRED_PARQUET_COLUMNS)
    assert len(out) == 2
    # 入参不被修改
    assert "open" in df.columns
    assert "close" in df.columns


def test_compact_handles_missing_optional_columns() -> None:
    df = pd.DataFrame({
        "symbol": ["A"],
        "trade_date": pd.to_datetime(["2024-01-02"]),
        "pred": [0.1],
    })
    out = compact_pred_frame(df)
    assert list(out.columns) == ["symbol", "trade_date", "pred"]


def test_compact_passthrough_empty_or_unknown() -> None:
    empty = pd.DataFrame()
    assert compact_pred_frame(empty) is empty
    odd = pd.DataFrame({"x": [1]})
    assert compact_pred_frame(odd) is odd
