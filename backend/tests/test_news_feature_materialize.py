"""news_feature_materialize：parquet 列型/原子写/侧车/事件特征并入。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from backend.scripts.news_feature_materialize import (
    _OHLCV,
    _write_partition,
    attach_context_features,
    attach_event_features,
)
from backend.shared.news_features import (
    ALL_FEATURE_COLUMNS,
    COUNT_COLUMNS,
)


def _row(symbol: str = "600519.SH") -> dict:
    row = {
        "market": "CN",
        "symbol": symbol,
        "date": date(2026, 12, 4),
        "trade_date": date(2026, 12, 4),
        "feature_version": "news_stock_daily.v1",
        "event_tag_counts": {"业绩预增": 1},
        "payload": {"n_scores": 1},
    }
    for col in _OHLCV:
        row[col] = 10.0
    for col in ALL_FEATURE_COLUMNS:
        row[col] = 1 if col in COUNT_COLUMNS else 0.5
    return row


def test_write_partition_roundtrip_and_sidecar(tmp_path: Path):
    out = tmp_path / "dt=20261204"

    _write_partition([_row()], out, "CN")

    df = pd.read_parquet(out / "data.parquet")
    assert len(df) == 1
    assert df["symbol"].iloc[0] == "600519.SH"
    assert list(df.columns) == ["symbol", "date", *_OHLCV, *ALL_FEATURE_COLUMNS]
    for col in COUNT_COLUMNS:
        assert df[col].dtype == np.int32
    assert df["bullishness"].dtype == np.float32
    meta = (out / "_feature_meta.json").read_text(encoding="utf-8")
    assert '"feature_version": "news_factors.v3"' in meta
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


def test_attach_context_features_maps_industry_and_market():
    rows = [_row("600519.SH"), _row("000001.SZ")]
    industry_map = {"600519.SH": "白酒"}
    industry_rows = [
        {
            "industry": "白酒",
            "trade_date": date(2026, 12, 4),
            "n_articles": 7,
            "sentiment_mean": 0.3,
            "bullishness": 1.2,
            "n_risk": 0,
            "n_pos_strong": 2,
            "n_sources": 4,
            "risk_ratio": 0.0,
        }
    ]
    market_rows = [
        {
            "trade_date": date(2026, 12, 4),
            "n_articles": 100,
            "sentiment_mean": 0.01,
            "bullishness": 0.05,
            "n_risk": 3,
            "n_pos_strong": 10,
            "n_sources": 50,
        }
    ]

    attach_context_features(rows, industry_map, industry_rows, market_rows)

    assert rows[0]["ind_news_n"] == 7
    assert rows[0]["mkt_news_n"] == 100
    assert rows[1]["ind_news_n"] is None
    assert rows[1]["mkt_news_n"] == 100


def test_attach_event_features_pivots_horizons_and_reads_components():
    rows = [_row("600519.SH"), _row("000001.SZ")]
    signals = [
        {
            "instrument": "600519.SH",
            "trade_date": date(2026, 12, 4),
            "horizon": "T+1",
            "risk_score": 0.4,
            "opp_score": 0.1,
            "confidence": 0.7,
            "components": {
                "n_events": 2,
                "events": [
                    {"novelty": 1.0, "n_independent": 2},
                    {"novelty": 0.5, "n_independent": 3},
                ],
            },
        },
        {
            "instrument": "600519.SH",
            "trade_date": date(2026, 12, 4),
            "horizon": "T+5",
            "risk_score": 0.6,
            "opp_score": 0.2,
            "confidence": 0.8,
            "components": {"n_events": 2, "events": []},
        },
    ]

    attach_event_features(rows, signals)

    hit = rows[0]
    assert hit["risk_t1"] == 0.4
    assert hit["risk_t5"] == 0.6
    assert hit["signal_conf"] == 0.8
    assert hit["n_events"] == 2
    assert hit["novelty_mean"] == 0.75
    assert hit["novelty_max"] == 1.0
    assert hit["n_independent_sources"] == 3

    miss = rows[1]
    assert miss["n_events"] == 0
    assert miss["risk_t1"] is None
    assert miss["novelty_mean"] is None
