"""事件回填纯逻辑测试（不触网）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from event_backfill import delisted_supplement, limit_up, lhb, plates_proxy, store  # noqa: E402


def test_board_of():
    assert limit_up.board_of("600000.SH") == "SH"
    assert limit_up.board_of("688001.SH") == "STAR"
    assert limit_up.board_of("300001.SZ") == "GEM"
    assert limit_up.board_of("301001.SZ") == "GEM"
    assert limit_up.board_of("000001.SZ") == "SZ"
    assert limit_up.board_of("830799.BJ") == "BJ"
    assert limit_up.board_of("430047.BJ") == "BJ"


def test_candidate_ratios():
    assert limit_up.candidate_ratios("600000.SH", 20150105) == [10]
    assert limit_up.candidate_ratios("600000.SH", 20150105, is_st=True) == [10, 5]
    assert limit_up.candidate_ratios("300001.SZ", 20150105) == [10]
    assert limit_up.candidate_ratios("300001.SZ", 20150105, is_st=True) == [10, 5]
    assert limit_up.candidate_ratios("300001.SZ", 20210104) == [
        20
    ]  # 创业板改革后 ST 也是 20%
    assert limit_up.candidate_ratios("688001.SH", 20210104) == [20]
    assert limit_up.candidate_ratios("830799.BJ", 20210104) == [30]


def test_limit_price_round_half_up():
    assert limit_up.limit_price(10.0, 10) == 11.0
    assert limit_up.limit_price(6.67, 10) == 7.34  # 7.337 → 7.34
    assert limit_up.limit_price(10.0, -10) == 9.0


def test_detect_limit_up_and_down():
    assert limit_up.detect_limit(10.0, 11.0, "600000.SH", 20150105) == (10, "up")
    # 非 ST 不认 5% 档（普通 +5% 波动不是涨停）
    assert limit_up.detect_limit(10.0, 10.5, "600000.SH", 20150105) is None
    assert limit_up.detect_limit(10.0, 10.5, "600000.SH", 20150105, is_st=True) == (
        5,
        "up",
    )
    # 创业板改革前后
    assert limit_up.detect_limit(10.0, 11.0, "300001.SZ", 20150105) == (10, "up")
    assert limit_up.detect_limit(10.0, 12.0, "300001.SZ", 20210104) == (20, "up")
    # 科创板 20%
    assert limit_up.detect_limit(10.0, 12.0, "688001.SH", 20210104) == (20, "up")
    # 北交所 30%
    assert limit_up.detect_limit(10.0, 13.0, "830799.BJ", 20210104) == (30, "up")
    # 跌停
    assert limit_up.detect_limit(10.0, 9.0, "600000.SH", 20150105) == (10, "down")
    # 未命中
    assert limit_up.detect_limit(10.0, 10.8, "600000.SH", 20150105) is None
    assert limit_up.detect_limit(0, 10.0, "600000.SH", 20150105) is None


def test_lhb_map_rows_units():
    raw = [
        {
            "TRADE_DATE": "2016-01-04 00:00:00",
            "SECUCODE": "600463.SH",
            "SECURITY_CODE": "600463",
            "SECURITY_NAME_ABBR": "空港股份",
            "CLOSE_PRICE": 19.98,
            "CHANGE_RATE": 7.0166,
            "BILLBOARD_NET_AMT": 196423803.35,
            "BILLBOARD_BUY_AMT": 268779641.25,
            "BILLBOARD_SELL_AMT": 72355837.9,
            "BILLBOARD_DEAL_AMT": 341135479.15,
            "TURNOVERRATE": 9.7137,
            "EXPLANATION": "连续三日涨幅偏离值累计达20%",
            "EXPLAIN": "4家机构买入",
            "TRADE_ID": 2237483,
        }
    ]
    df = lhb.map_rows(raw)
    row = df.iloc[0]
    assert row["trade_date"] == "20160104"
    assert row["symbol"] == "600463.SH"
    assert row["net_buy_wan"] == pytest.approx(19642.3803, rel=1e-6)
    assert row["buy_wan"] == pytest.approx(26877.9641, rel=1e-6)
    assert row["deal_wan"] == pytest.approx(34113.5479, rel=1e-6)
    assert "连续三日" in row["explanation"]


def test_checkpoint_and_partition(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "EVENT_DIR", tmp_path / "events")
    cp = store.Checkpoint()
    assert cp.status("job", "k") is None
    cp.mark("job", "k", "done", "x")
    assert cp.status("job", "k") == "done"
    assert cp.stats("job") == {"done": 1}
    cp.close()

    df = pd.DataFrame([{"a": 1, "b": "x"}])
    p = store.write_partition("demo", 20261202, df)
    assert p.exists()
    assert pd.read_parquet(p).iloc[0]["a"] == 1
    assert store.trading_days(20100101, 20100105) == [20100104, 20100105]


def test_plates_proxy_two_days(tmp_path, monkeypatch):
    qdb = tmp_path / "quantdb"
    events = tmp_path / "events"
    for day, closes in [(20200102, [10.0, 20.0]), (20200103, [11.0, 19.0])]:
        d = qdb / "1_kline_data" / "daily_unadjusted" / f"dt={day}"
        d.mkdir(parents=True)
        pd.DataFrame(
            {
                "symbol": ["600000.SH", "000001.SZ"],
                "time": [f"{day}", f"{day}"],
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [1.0, 1.0],
                "amount": [100.0, 200.0],
                "dt": [day, day],
            }
        ).to_parquet(d / "data.parquet", index=False)
    members = events / "ths_members"
    members.mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "plate_code": "801001",
                "plate_name": "测试板块",
                "kind": "concept",
                "symbol": "600000.SH",
                "time_in": "2000-01-01",
                "time_out": None,
            },
            {
                "plate_code": "801001",
                "plate_name": "测试板块",
                "kind": "concept",
                "symbol": "000001.SZ",
                "time_in": "2000-01-01",
                "time_out": None,
            },
        ]
    ).to_parquet(members / "intervals.parquet", index=False)

    monkeypatch.setattr(store, "EVENT_DIR", events)
    monkeypatch.setattr(store, "QUANTDB_DIR", qdb)
    stats = plates_proxy.run_plates_proxy(20200102, 20200103, resume=False)
    assert stats["days_done"] == 1  # 第一天没有昨收 → 空
    out = pd.read_parquet(events / "plates_rank_proxy/dt=20200103/data.parquet")
    row = out.iloc[0]
    assert row["plate_code"] == "801001"
    assert row["member_count"] == 2
    assert row["mean_pct"] == pytest.approx(2.5, abs=1e-9)  # (+10% -5%)/2
    assert row["rank_ret"] == 1


def test_delisted_derive_one():
    bars = pd.DataFrame(
        {
            "trade_date": ["20200102", "20200103", "20200106"],
            "close": [10.0, 11.0, 12.1],
            "amount": [1.0, 1.0, 1.0],
        }
    )
    prev_map = {20200103: 20200102, 20200106: 20200103}
    ev, br = delisted_supplement._derive_one("600001.SH", bars, prev_map)
    assert len(ev) == 2
    assert list(ev["streak"]) == [1, 2]
    assert set(ev["source"]) == {"tencent_delisted"}
    assert int(br["limit_up_count"].sum()) == 2
