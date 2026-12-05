"""news_feature_materialize：parquet 列型/原子写/侧车口径。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from backend.scripts.news_feature_materialize import _write_partition
from backend.shared.news_features import COUNT_COLUMNS, FEATURE_COLUMNS


def _row(symbol: str = "600519.SH") -> dict:
    row = {
        "market": "CN",
        "symbol": symbol,
        "trade_date": date(2026, 12, 4),
        "feature_version": "news_stock_daily.v1",
        "event_tag_counts": {"业绩预增": 1},
        "payload": {"n_scores": 1},
    }
    for col in FEATURE_COLUMNS:
        row[col] = 1 if col in COUNT_COLUMNS else 0.5
    return row


def test_write_partition_roundtrip_and_sidecar(tmp_path: Path):
    out = tmp_path / "dt=20261204"

    _write_partition([_row()], out, "CN")

    df = pd.read_parquet(out / "data.parquet")
    assert len(df) == 1
    assert df["symbol"].iloc[0] == "600519.SH"
    assert list(df.columns) == ["symbol", *FEATURE_COLUMNS]
    for col in COUNT_COLUMNS:
        assert df[col].dtype == np.int32
    assert df["bullishness"].dtype == np.float32
    meta = (out / "_feature_meta.json").read_text(encoding="utf-8")
    assert '"feature_version": "news_stock_daily.v1"' in meta
    assert '"market": "CN"' in meta
    assert '"rows": 1' in meta
    assert not (out / ".tmp-data.parquet").exists()


def test_write_partition_preserves_nan_for_missing_features(tmp_path: Path):
    row = _row()
    row["bullishness"] = None
    row["n_risk"] = None
    out = tmp_path / "dt=20261204"

    _write_partition([row], out, "CN")

    df = pd.read_parquet(out / "data.parquet")
    assert np.isnan(df["bullishness"].iloc[0])
    assert pd.isna(df["n_risk"].iloc[0])
