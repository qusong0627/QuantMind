"""回归测试：V1 指数权重文件含多年历史时，读取方只取最新 Enddt 截面。"""

from __future__ import annotations

import pandas as pd

from backend.services.api.routers import stock_terminal
from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub


def _write_multi_date_weights(iw_dir, index_code: str = "000300.SH") -> None:
    iw_dir.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(
        [
            {
                "IndexCode": index_code,
                "IndexName": "沪深300",
                "Enddt": "20160104",
                "Symbol": "600001.SH",
                "Name": "旧成分",
                "Weight": 1.23,
            },
            {
                "IndexCode": index_code,
                "IndexName": "沪深300",
                "Enddt": "20160104",
                "Symbol": "600000.SH",
                "Name": "保留成分",
                "Weight": 0.50,
            },
            {
                "IndexCode": index_code,
                "IndexName": "沪深300",
                "Enddt": "20261225",
                "Symbol": "600000.SH",
                "Name": "保留成分",
                "Weight": 2.34,
            },
            {
                "IndexCode": index_code,
                "IndexName": "沪深300",
                "Enddt": "20261225",
                "Symbol": "600002.SH",
                "Name": "新成分",
                "Weight": 1.11,
            },
        ]
    )
    df.to_parquet(iw_dir / f"{index_code}.parquet", index=False)


def test_fetch_index_weights_returns_only_latest_enddt(tmp_path):
    _write_multi_date_weights(tmp_path / "2_base_sector" / "index_weights")
    hub = QuantDBDataHub(data_dir=tmp_path)

    res = hub.fetch_index_weights("000300.SH")

    assert set(res["Symbol"]) == {"600000.SH", "600002.SH"}
    assert "600001.SH" not in set(res["Symbol"])
    w = dict(zip(res["Symbol"], res["Weight"], strict=False))
    assert w["600000.SH"] == 2.34
    assert w["600002.SH"] == 1.11


def test_stock_terminal_index_helpers_return_only_latest_enddt(tmp_path, monkeypatch):
    _write_multi_date_weights(tmp_path / "2_base_sector" / "index_weights")
    monkeypatch.setattr(stock_terminal, "_quantdb_dir", lambda: tmp_path)
    stock_terminal._index_membership_cache["ts"] = 0.0
    stock_terminal._index_membership_cache["map"] = {}

    members = stock_terminal._index_members("000300.SH")
    assert members == {"600000.SH", "600002.SH"}

    assert stock_terminal._index_membership("600001.SH") == []
    kept = stock_terminal._index_membership("600000.SH")
    assert len(kept) == 1
    assert kept[0]["index_code"] == "000300.SH"
    assert kept[0]["weight"] == 2.34
