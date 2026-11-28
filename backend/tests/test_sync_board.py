"""数据同步看板 / 各市场数据日 单测（移动端「数据同步」后端）。

背景（2026-11-29）：移动端「数据同步」改成三页——市场数据日 / 数据集云端比对 / 个股字段。
本测锁定三条最容易错的口径：

1. ``query_meta`` 的列口径：``dataset`` 是云端**大类**（kline/ml/...），``dimension`` 才是
   数据集名（daily_forward/valuation/...）；按 dataset 建索引会让 31 个数据集全部「无元信息」。
2. 有/无更新的判据：分区数据集比**日期**，非分区数据集比**文件数**；本地没落盘一律 not_synced；
   云端没元信息一律 no_meta（不冒充「最新」）。
3. 各市场数据日扫的是 ``1_kline_data/daily_forward`` 的 dt= 分区名，五个市场都要有（含期货）。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from backend.services.api.routers.admin import data_platform as dp
from backend.services.api.routers.admin import quantdb_console as qc
from backend.shared.quantdb_datasets import get_dataset_spec


def _item(**kw):
    base = {"synced": True, "files": 10, "size_mb": 1.0, "end_date": "20261127"}
    base.update(kw)
    return base


def _remote(max_date="2026-11-27", file_count=2648):
    return {
        "category": "kline",
        "min_date": "2016-01-04",
        "max_date": max_date,
        "file_count": file_count,
        "file_size": 1024,
        "updated_at": "2026-11-28T19:17:39Z",
    }


def test_local_unsynced_is_not_synced():
    spec = get_dataset_spec("daily_forward")
    v = qc._classify_sync(spec, _item(synced=False), _remote())
    assert v["status"] == "not_synced"


def test_missing_remote_meta_is_no_meta_not_up_to_date():
    spec = get_dataset_spec("daily_forward")
    v = qc._classify_sync(spec, _item(), None)
    assert v["status"] == "no_meta"


def test_partition_remote_newer_reports_day_gap():
    spec = get_dataset_spec("daily_forward")
    v = qc._classify_sync(spec, _item(end_date="20261120"), _remote(max_date="2026-11-27"))
    assert v["status"] == "updates_available"
    assert v["new_days"] == 7


def test_partition_same_day_is_up_to_date():
    spec = get_dataset_spec("daily_forward")
    v = qc._classify_sync(spec, _item(end_date="20261127"), _remote(max_date="2026-11-27"))
    assert v["status"] == "up_to_date"


def test_symbol_layout_compares_file_count():
    """symbol 布局没有本地日期，只能比文件数：云端更多 → 有更新。"""
    spec = get_dataset_spec("min5_kline")
    assert spec.layout == "symbol"
    v = qc._classify_sync(spec, _item(files=10, end_date=None), _remote(file_count=12))
    assert v["status"] == "updates_available"
    assert v["new_files"] == 2

    v2 = qc._classify_sync(spec, _item(files=12, end_date=None), _remote(file_count=12))
    assert v2["status"] == "up_to_date"


def test_remote_meta_map_keys_by_dimension(monkeypatch):
    """query_meta 的 dataset 列是分类名，必须按 dimension 建索引。"""
    pd = pytest.importorskip("pandas")

    class _Client:
        def query_meta(self):
            return pd.DataFrame(
                [
                    {
                        "dataset": "kline",
                        "dimension": "daily_forward",
                        "min_date": "2016-01-04T00:00:00Z",
                        "max_date": "2026-11-27T00:00:00Z",
                        "file_count": 2648,
                        "file_size": 999,
                        "updated_at": "2026-11-28T19:17:39Z",
                    }
                ]
            )

    import backend.services.engine.data_platform.adapters.quantdb_adapter as qdb

    monkeypatch.setattr(qdb, "_get_client", lambda: _Client())
    m = qc._remote_meta_map()
    assert "daily_forward" in m
    assert "kline" not in m
    assert m["daily_forward"]["max_date"] == "2026-11-27"
    assert m["daily_forward"]["category"] == "kline"


def test_market_dates_covers_five_markets_and_reads_partitions(monkeypatch, tmp_path):
    """五个市场全覆盖（含期货）；数据日取 dt= 分区名最后两个。"""
    roots = {}
    for market in ("CN", "HK", "US", "FUTURES", "CRYPTO"):
        root = tmp_path / market.lower()
        fwd = root / "1_kline_data" / "daily_forward"
        for day in ("20261125", "20261126", "20261127"):
            (fwd / f"dt={day}").mkdir(parents=True)
        roots[market] = root

    monkeypatch.setattr(
        dp,
        "_MARKET_DATA_DIRS",
        (
            ("CN", "QM_T_CN", str(roots["CN"]), "A股"),
            ("HK", "QM_T_HK", str(roots["HK"]), "港股"),
            ("US", "QM_T_US", str(roots["US"]), "美股"),
            ("FUTURES", "QM_T_FUTURES", str(roots["FUTURES"]), "期货"),
            ("CRYPTO", "QM_T_CRYPTO", str(roots["CRYPTO"]), "加密"),
        ),
    )
    import asyncio

    out = asyncio.run(dp.get_market_dates(current_user={"role": "admin"}))
    markets = out["data"]["markets"]
    assert [m["market"] for m in markets] == ["CN", "HK", "US", "FUTURES", "CRYPTO"]
    for m in markets:
        assert m["latest"] == "20261127"
        assert m["prev"] == "20261126"
        assert m["partitions"] == 3
        assert m["exists"] is True


def test_scan_kline_partitions_missing_dir(tmp_path):
    info = dp._scan_kline_partitions(tmp_path / "nope")
    assert info == {"exists": False, "latest": "", "prev": "", "partitions": 0}


def test_stock_sections_cover_expected_datasets():
    """个股字段快照至少要覆盖 基础信息 + 行情 + 估值 + 技术指标 + ML 特征。"""
    ids = [d for d, _ in qc._STOCK_FIELD_DATASETS]
    assert ids == ["daily_forward", "valuation", "technical_indicators", "features_daily"]
