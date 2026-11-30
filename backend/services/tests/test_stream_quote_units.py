"""远程行情 Redis / QuantDB 兜底的行情单位口径回归。

上游口径（实测）：
- ``market:snapshot:*`` / ``market:series:*``：price=元，Volume=手，Amount=万元。
- QuantDB 日线经 local_market_data 归一后：volume=股，amount=元。

本服务对外（WS/REST/PG quotes）统一：price=元、volume=手、amount=元。
"""

import time
from datetime import date

import pytest

from backend.services.stream.market_app.services.quantdb_source import (
    QuantDBDataSource,
)
from backend.services.stream.market_app.services.remote_redis_source import (
    RemoteRedisDataSource,
)


class _FakePipe:
    def __init__(self, mapping: dict):
        self.mapping = mapping
        self.keys: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def hgetall(self, key: str) -> None:
        self.keys.append(key)

    async def execute(self) -> list[dict]:
        return [self.mapping.get(key) or {} for key in self.keys]


class _FakeAsyncClient:
    def __init__(self, mapping: dict):
        self.mapping = mapping

    def pipeline(self, transaction: bool = False) -> _FakePipe:
        return _FakePipe(self.mapping)


@pytest.mark.asyncio
async def test_remote_snapshot_units_normalized_to_yuan_and_lots():
    now = int(time.time())
    snapshot = {
        "Now": "12.19",
        "Open": "12.10",
        "High": "12.25",
        "Low": "12.05",
        "PreClose": "12.00",
        "Volume": "1643789",  # 手
        "Amount": "200777.83",  # 万元
        "timestamp": str(now),
    }
    source = RemoteRedisDataSource()
    source._get_client = lambda: _FakeAsyncClient(  # type: ignore[method-assign]
        {"market:snapshot:000001.SZ": snapshot}
    )

    quotes = await source.fetch_quotes(["000001.SZ"])

    assert len(quotes) == 1
    quote = quotes[0]
    assert quote["current_price"] == 12.19
    assert quote["volume"] == 1_643_789  # 手，原样
    assert quote["amount"] == 2_007_778_300.0  # 万元 -> 元


@pytest.mark.asyncio
async def test_remote_snapshot_non_cn_amount_kept_as_is():
    now = int(time.time())
    snapshot = {
        "Now": "380.0",
        "Open": "378.0",
        "High": "382.0",
        "Low": "377.0",
        "PreClose": "379.0",
        "Volume": "1200",
        "Amount": "4560.0",
        "timestamp": str(now),
    }
    source = RemoteRedisDataSource()
    source._get_client = lambda: _FakeAsyncClient(  # type: ignore[method-assign]
        {"market:snapshot:0700.HK": snapshot}
    )

    quotes = await source.fetch_quotes(["0700.HK"])

    assert quotes[0]["amount"] == 4560.0


def test_snapshot_candidates_keep_raw_key_for_non_a_share():
    source = RemoteRedisDataSource()

    assert source._snapshot_candidates("0700.HK") == ["market:snapshot:0700.HK"]
    assert source._snapshot_candidates("AAPL") == ["market:snapshot:AAPL"]
    assert source._snapshot_candidates("600036.SH")[0] == "market:snapshot:600036.SH"


class _FakeBar:
    trade_date = date(2026, 11, 27)
    close = 42.58
    open = 43.49
    high = 43.5
    low = 42.12
    pre_close = 43.38
    volume = 141_677_632.0  # 股
    amount = 6_048_918_800.0  # 元（local_market_data 已归一）
    vwap = 42.69
    limit_up = 47.72
    limit_down = 39.04
    is_st = False
    suspended = False


class _FakeMarketData:
    def latest_trade_date(self):
        return date(2026, 11, 27)

    def load_date(self, _trade_date, symbols=None):
        return {symbol: _FakeBar() for symbol in (symbols or [])}


@pytest.mark.asyncio
async def test_quantdb_fallback_volume_converted_from_shares_to_lots():
    source = QuantDBDataSource()
    source._get_market_data = lambda: _FakeMarketData()  # type: ignore[method-assign]

    quotes = await source.fetch_quotes(["600036.SH"])

    assert len(quotes) == 1
    quote = quotes[0]
    assert quote["current_price"] == 42.58
    assert quote["volume"] == 1_416_776  # 141,677,632 股 -> 手
    assert quote["amount"] == 6_048_918_800.0  # 已是元
    assert quote["pre_close"] == 43.38
