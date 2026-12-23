"""ETF 日线 K 线读取测试（4_bond_etf/etf_kline + 复权因子）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd

from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub


def _write_etf_partition(root: Path, dt: str, rows: list[dict]) -> None:
    d = root / "4_bond_etf" / "etf_kline" / f"dt={dt}"
    d.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(d / "data.parquet", index=False)


def _make_hub(tmp_path: Path) -> QuantDBDataHub:
    _write_etf_partition(
        tmp_path,
        "20260105",
        [{
            "symbol": "510300.SH", "time": "2026-01-05",
            "open": 4.0, "high": 4.1, "low": 3.9, "close": 4.05,
            "volume": 1000, "amount": 4050.0,
        }, {
            "symbol": "159915.SZ", "time": "2026-01-05",
            "open": 2.0, "high": 2.1, "low": 1.9, "close": 2.05,
            "volume": 500, "amount": 1025.0,
        }],
    )
    _write_etf_partition(
        tmp_path,
        "20260106",
        [{
            "symbol": "510300.SH", "time": "2026-01-06",
            "open": 4.1, "high": 4.2, "low": 4.0, "close": 4.15,
            "volume": 2000, "amount": 8300.0,
        }],
    )
    adj_dir = tmp_path / "3_financial_data" / "etf_adjust_factors"
    adj_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({
        "time": ["2026-01-05", "2026-01-06"],
        "Symbol": ["510300.SH", "510300.SH"],
        "adj_factor": [1.0, 1.1],
    }).to_parquet(adj_dir / "510300.SH.parquet", index=False)
    return QuantDBDataHub(data_dir=tmp_path)


def test_etf_kline_none_adjust(tmp_path):
    hub = _make_hub(tmp_path)
    df = hub.fetch_daily_kline(
        "510300.SH", date(2026, 1, 1), date(2026, 1, 31), adjust="none"
    )
    assert len(df) == 2
    assert list(df["trade_date"].dt.strftime("%Y-%m-%d")) == ["2026-01-05", "2026-01-06"]
    assert df["close"].tolist() == [4.05, 4.15]


def test_etf_kline_qfq_hfq_adjust(tmp_path):
    hub = _make_hub(tmp_path)
    hfq = hub.fetch_daily_kline(
        "510300.SH", date(2026, 1, 1), date(2026, 1, 31), adjust="hfq"
    )
    qfq = hub.fetch_daily_kline(
        "510300.SH", date(2026, 1, 1), date(2026, 1, 31), adjust="qfq"
    )
    assert hfq["close"].round(4).tolist() == [4.05, 4.565]
    assert qfq["close"].round(4).tolist() == [round(4.05 / 1.1, 4), 4.15]


def test_etf_kline_without_factor_file_falls_back_to_raw(tmp_path):
    hub = _make_hub(tmp_path)
    df = hub.fetch_daily_kline(
        "159915.SZ", date(2026, 1, 1), date(2026, 1, 31), adjust="qfq"
    )
    assert len(df) == 1
    assert df["close"].tolist() == [2.05]
