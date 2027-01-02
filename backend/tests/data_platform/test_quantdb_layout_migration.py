"""QuantDB 远端布局迁移回归测试（P0 + P1）。

覆盖：
1. etf_adjust_factors / etf_factors 规范目录迁移至 4_bond_etf（category_id=4）；
2. quantdb_hub / quantdb_factor_reader / qlib_data_builder 优先读新路径、无数据时回退旧路径；
3. minimal 同步策略仍裁剪 etf_factors（不因 group 变更而失效）；
4. min1_kline / min5_kline 规范布局为 partition，fetch_minute_kline 与 stock_minute_kline
   优先读 dt= 分区并兼容旧版单标的文件。
"""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

import pandas as pd

from backend.scripts import quantdb_daily_sync
from backend.services.engine.data_platform.quantdb_factor_reader import (
    FACTOR_SOURCE_DIRS,
    QuantDBFactorReader,
)
from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
from backend.shared.quantdb_datasets import get_dataset_spec
from backend.shared.quantdb_sync_policy import ml_trimmed_dataset_names


def _write_etf_kline(root: Path) -> None:
    d = root / "4_bond_etf" / "etf_kline" / "dt=20261231"
    d.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {
                "symbol": "510300.SH",
                "time": "2026-12-31",
                "open": 4.0,
                "high": 4.1,
                "low": 3.9,
                "close": 4.05,
                "volume": 1000,
                "amount": 4050.0,
            }
        ]
    ).to_parquet(d / "data.parquet", index=False)


def test_dataset_specs_and_sync_registry_migrated():
    adj = get_dataset_spec("etf_adjust_factors")
    assert adj.category_id == "4"
    assert adj.group == "bond_etf"
    assert adj.rel_dir == "4_bond_etf/etf_adjust_factors"

    fac = get_dataset_spec("etf_factors")
    assert fac.category_id == "4"
    assert fac.group == "bond_etf"
    assert fac.rel_dir == "4_bond_etf/etf_factors"
    assert fac.layout == "partition"

    assert get_dataset_spec("min1_kline").layout == "partition"
    assert get_dataset_spec("min5_kline").layout == "partition"

    v2_by_name = {d["sub_category"]: d for d in quantdb_daily_sync.V2_DATASETS}
    v1_by_name = {d["sub_category"]: d for d in quantdb_daily_sync.V1_DATASETS}
    assert v2_by_name["etf_factors"]["category_id"] == "4"
    assert v2_by_name["etf_factors"]["dir"] == "4_bond_etf"
    assert v1_by_name["etf_adjust_factors"]["category_id"] == "4"
    assert v1_by_name["etf_adjust_factors"]["dir"] == "4_bond_etf"


def test_minimal_sync_policy_still_trims_etf_factors():
    trimmed = ml_trimmed_dataset_names()
    assert "etf_factors" in trimmed
    assert "features_daily" not in trimmed


def test_etf_adjust_factors_prefers_new_path_and_falls_back(tmp_path: Path):
    _write_etf_kline(tmp_path)

    # 仅旧路径存在 -> 回退旧路径
    legacy_dir = tmp_path / "3_financial_data" / "etf_adjust_factors"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {"time": ["2026-12-31"], "Symbol": ["510300.SH"], "adj_factor": [1.5]}
    ).to_parquet(legacy_dir / "510300.SH.parquet", index=False)

    hub = QuantDBDataHub(data_dir=tmp_path)
    df_legacy = hub.fetch_daily_kline(
        "510300.SH", date(2026, 12, 1), date(2026, 12, 31), adjust="hfq"
    )
    assert round(float(df_legacy["close"].iloc[0]), 4) == round(4.05 * 1.5, 4)

    # 新路径也存在 -> 优先新路径
    new_dir = tmp_path / "4_bond_etf" / "etf_adjust_factors"
    new_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {"time": ["2026-12-31"], "Symbol": ["510300.SH"], "adj_factor": [2.0]}
    ).to_parquet(new_dir / "510300.SH.parquet", index=False)

    df_new = hub.fetch_daily_kline(
        "510300.SH", date(2026, 12, 1), date(2026, 12, 31), adjust="hfq"
    )
    assert round(float(df_new["close"].iloc[0]), 4) == round(4.05 * 2.0, 4)


def test_etf_factors_paths_prefer_new_and_fall_back(tmp_path: Path):
    assert FACTOR_SOURCE_DIRS["etf_factors"] == "4_bond_etf/etf_factors"
    reader = QuantDBFactorReader(data_dir=tmp_path)
    hub = QuantDBDataHub(data_dir=tmp_path)

    # 均不存在时默认指向新路径
    assert reader.source_path("etf_factors") == tmp_path / "4_bond_etf" / "etf_factors"
    assert hub._resolve_etf_factors_rel() == "4_bond_etf/etf_factors"

    # 仅旧路径存在 -> 回退旧路径
    legacy = tmp_path / "6_ml_datasets" / "etf_factors" / "dt=20261231"
    legacy.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"symbol": "510300.SH", "f1": 1.0}]).to_parquet(
        legacy / "data.parquet", index=False
    )
    assert reader.source_path("etf_factors") == tmp_path / "6_ml_datasets" / "etf_factors"
    assert hub._resolve_etf_factors_rel() == "6_ml_datasets/etf_factors"
    assert hub.fetch_etf_universe()["symbol"].tolist() == ["510300.SH"]

    # 新路径存在 -> 优先新路径
    new_dir = tmp_path / "4_bond_etf" / "etf_factors" / "dt=20261231"
    new_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"symbol": "159915.SZ", "f1": 2.0}]).to_parquet(
        new_dir / "data.parquet", index=False
    )
    assert reader.source_path("etf_factors") == tmp_path / "4_bond_etf" / "etf_factors"
    assert hub._resolve_etf_factors_rel() == "4_bond_etf/etf_factors"
    assert hub.fetch_etf_universe()["symbol"].tolist() == ["159915.SZ"]


def test_minute_kline_partition_and_legacy_fallback(tmp_path: Path):
    # 1) 新版 dt= 分区（8 列，无 volinstock/forwardfactor，volume 为 int64）
    part_dir = tmp_path / "1_kline_data" / "min5_kline" / "dt=20261231"
    part_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {
                "symbol": "000001.SZ",
                "time": pd.Timestamp("2026-12-31 09:35:00"),
                "open": 12.30,
                "high": 12.33,
                "low": 12.28,
                "close": 12.29,
                "volume": 5022789,
                "amount": 6176.63,
            },
            {
                "symbol": "000002.SZ",
                "time": pd.Timestamp("2026-12-31 09:35:00"),
                "open": 8.0,
                "high": 8.1,
                "low": 7.9,
                "close": 8.05,
                "volume": 100000,
                "amount": 80.5,
            },
        ]
    ).to_parquet(part_dir / "data.parquet", index=False)

    # 同时放置过期单标的文件，确认已存在 dt= 分区时不会误回退
    pd.DataFrame(
        [
            {
                "time": pd.Timestamp("2026-07-31 15:00:00"),
                "open": 11.6,
                "high": 11.6,
                "low": 11.6,
                "close": 11.6,
                "volume": 100.0,
                "amount": 1.0,
                "volinstock": 0.0,
                "forwardfactor": 1.0,
            }
        ]
    ).to_parquet(tmp_path / "1_kline_data" / "min5_kline" / "000001.SZ.parquet", index=False)

    hub = QuantDBDataHub(data_dir=tmp_path)
    df = hub.fetch_minute_kline(
        "000001.SZ", date(2026, 12, 1), date(2026, 12, 31), freq="5min"
    )
    assert len(df) == 1
    assert df["symbol"].iloc[0] == "000001.SZ"
    assert float(df["close"].iloc[0]) == 12.29
    assert "trade_date" in df.columns

    # 查询区间内无分区，且目录已切到新布局 -> 返回空，不回退到旧单标的文件
    df_empty = hub.fetch_minute_kline(
        "000001.SZ", date(2026, 7, 1), date(2026, 7, 31), freq="5min"
    )
    assert df_empty.empty

    # 2) start/end 均为 None -> 全量分区读取
    df_all = hub.fetch_minute_kline("000001.SZ", None, None, freq="5min")
    assert len(df_all) == 1

    # 3) 仅旧单标的文件存在（min1_kline）-> 正常回退兼容
    min1_dir = tmp_path / "1_kline_data" / "min1_kline"
    min1_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {
                "time": pd.Timestamp("2026-07-31 15:00:00"),
                "open": 11.6,
                "high": 11.7,
                "low": 11.5,
                "close": 11.63,
                "volume": 4123000.0,
                "amount": 4795.049,
                "volinstock": 0.0,
                "forwardfactor": 1.0,
            }
        ]
    ).to_parquet(min1_dir / "000001.SZ.parquet", index=False)
    df_legacy = hub.fetch_minute_kline("000001.SZ", None, None, freq="1min")
    assert len(df_legacy) == 1
    assert float(df_legacy["close"].iloc[0]) == 11.63
    assert "volinstock" not in df_legacy.columns


def test_stock_terminal_minute_kline_supports_partition(tmp_path: Path, monkeypatch):
    from backend.services.api.routers import stock_terminal

    part_dir = tmp_path / "1_kline_data" / "min5_kline" / "dt=20261231"
    part_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {
                "symbol": "000001.SZ",
                "time": pd.Timestamp("2026-12-31 09:35:00"),
                "open": 12.30,
                "high": 12.33,
                "low": 12.28,
                "close": 12.29,
                "volume": 5022789,
                "amount": 6176.63,
            }
        ]
    ).to_parquet(part_dir / "data.parquet", index=False)

    monkeypatch.setattr(stock_terminal, "_quantdb_dir", lambda: tmp_path)
    res = asyncio.run(
        stock_terminal.stock_minute_kline(
            symbol="000001.SZ", freq="min5", days=5, current_user={"id": "u1"}
        )
    )
    assert res["success"] is True
    assert res["data"]["available"] is True
    assert len(res["data"]["items"]) == 1
    assert res["data"]["items"][0]["date"] == "2026-12-31 09:35"
    assert res["data"]["items"][0]["close"] == 12.29
