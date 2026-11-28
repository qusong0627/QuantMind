"""指数行情条实时层单测（/api/v1/market/quotes 的 ``_apply_realtime_ticks``）。

背景（2026-11-29）：移动端首页「大盘」要求接实时数据。本地 parquet 是 EOD
（收盘后才回填），盘中的价要靠远端行情总线：``market:snapshot:{sh000001}``
（Hash，TTL 300s）与 ``market:series:{SH000001}``（ZSET，TTL 48h，末点=当日
最后 tick）。本测锁定叠加规则——**parquet 已覆盖的交易日永远以 parquet 为准**
（官方收盘），tick 更晚才覆盖；缺 ``PreClose`` 时用 parquet 最新收盘做前收。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from backend.services.api.routers import market_kline as mk

CST = timezone(timedelta(hours=8))


def _eod_quote(symbol: str = "000001.SH", trade_date: str = "2026-11-27", price: float = 3606.49) -> dict:
    return {
        "symbol": symbol,
        "name": "上证指数",
        "price": price,
        "change": 129.61,
        "change_percent": 3.7278,
        "pre_close": 3476.88,
        "trade_date": trade_date,
    }


def _tick(when: datetime, price: float = 3700.0, pre_close: float | None = None) -> dict:
    return {
        "price": price,
        "pre_close": pre_close,
        "open": 3610.0,
        "high": 3710.0,
        "low": 3600.0,
        "amount": 1e8,
        "ts": when,
        "source": "snapshot",
    }


@pytest.fixture(autouse=True)
def _clear_cache():
    mk._REALTIME_CACHE.clear()
    yield
    mk._REALTIME_CACHE.clear()


def test_parquet_wins_when_tick_is_same_day(monkeypatch):
    """tick 交易日 == parquet 交易日 → parquet 就是该日权威收盘，保持 EOD。"""
    same_day = datetime(2026, 11, 27, 15, 3, tzinfo=CST)
    monkeypatch.setattr(mk, "_read_market_bus_ticks", lambda prefixes: {"SH000001": _tick(same_day)})

    out, meta = mk._apply_realtime_ticks([_eod_quote()], "CN")

    assert out[0]["source"] == "eod"
    assert out[0]["price"] == pytest.approx(3606.49)
    assert meta["mode"] == "eod"


def test_live_tick_overrides_stale_parquet(monkeypatch):
    """tick 更晚（盘中 parquet 还没回填）→ 用 tick 价，前收取 parquet 最新收盘。"""
    live_at = datetime.now(tz=CST) - timedelta(seconds=5)
    monkeypatch.setattr(
        mk,
        "_read_market_bus_ticks",
        lambda prefixes: {"SH000001": _tick(live_at, price=3700.0, pre_close=None)},
    )

    out, meta = mk._apply_realtime_ticks([_eod_quote()], "CN")

    q = out[0]
    assert q["source"] == "realtime"
    assert q["price"] == pytest.approx(3700.0)
    # 前收 = parquet 最新收盘（11-27 的 3606.49），不是 parquet 的 pre_close 字段
    assert q["pre_close"] == pytest.approx(3606.49)
    assert q["change"] == pytest.approx(93.51)
    assert q["change_percent"] == pytest.approx(93.51 / 3606.49 * 100, rel=1e-3)
    assert q["open"] == pytest.approx(3610.0)
    assert meta["mode"] == "realtime"
    assert meta["realtime_count"] == 1
    assert meta["as_of"]


def test_old_tick_is_last_tick_not_realtime(monkeypatch):
    """tick 超出新鲜窗 → 记 last_tick（收盘 tick），仍比 parquet 新才用。"""
    stale_at = datetime.now(tz=CST) - timedelta(seconds=mk.QUOTE_REALTIME_FRESH_S + 60)
    monkeypatch.setattr(
        mk,
        "_read_market_bus_ticks",
        lambda prefixes: {"SH000001": _tick(stale_at, price=3700.0, pre_close=3606.49)},
    )

    out, meta = mk._apply_realtime_ticks([_eod_quote()], "CN")

    assert out[0]["source"] == "last_tick"
    assert out[0]["price"] == pytest.approx(3700.0)
    assert meta["mode"] == "last_tick"
    assert meta["realtime_count"] == 0


def test_no_ticks_returns_eod_copy(monkeypatch):
    """总线读不到 → 全 EOD；返回的是副本（不改缓存里的字典）。"""
    monkeypatch.setattr(mk, "_read_market_bus_ticks", lambda prefixes: {})
    original = _eod_quote()

    out, meta = mk._apply_realtime_ticks([original], "CN")
    out[0]["price"] = 1.0

    assert original["price"] == pytest.approx(3606.49)
    assert out[0]["source"] == "eod"
    assert meta == {"mode": "eod", "as_of": "", "realtime_count": 0}


def test_non_cn_market_is_untouched(monkeypatch):
    """非 CN 市场（写侧未接总线）不做叠加，也不去读远端。"""
    called = {"n": 0}

    def _boom(prefixes):
        called["n"] += 1
        return {}

    monkeypatch.setattr(mk, "_read_market_bus_ticks", _boom)

    out, meta = mk._apply_realtime_ticks([_eod_quote(symbol="HSI.HK")], "HK")

    assert called["n"] == 0
    assert out[0]["source"] == "eod"
    assert meta["mode"] == "eod"


def test_tick_from_snapshot_accepts_millisecond_timestamp():
    """快照 ``timestamp`` 契约是秒；毫秒值按契约折算，不产生 1970 年时间。"""
    sec = int(datetime(2026, 11, 27, 15, 3, tzinfo=CST).timestamp())
    tick = mk._tick_from_snapshot({"Now": "3606.5", "PreClose": "3476.88", "timestamp": str(sec * 1000)})

    assert tick is not None
    assert tick["ts"].year == 2026
    assert tick["price"] == pytest.approx(3606.5)
    assert tick["pre_close"] == pytest.approx(3476.88)


def test_tick_from_snapshot_rejects_bad_price():
    assert mk._tick_from_snapshot({"Now": "0", "PreClose": "1", "timestamp": "1"}) is None
    assert mk._tick_from_snapshot({"Now": "nan", "PreClose": "1", "timestamp": "1"}) is None
