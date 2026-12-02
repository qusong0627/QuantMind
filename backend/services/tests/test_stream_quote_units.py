"""远程行情 Redis / QuantDB 兜底的行情单位口径回归（next 分支键格式）。

上游口径（实测，与 master 9aaf8869d 同一桥/席位）：
- ``market:snapshot:*``：price=元，Volume=手，Amount=万元。
- QuantDB 日线经 local_market_data 归一后：volume=股，amount=元。

本服务对外（WS/REST/PG quotes）统一：price=元、volume=手、amount=元。
"""

import time
from datetime import date

import pytest

from backend.services.stream.market_app.services.quantdb_source import (
    QuantDBDataSource,
    _is_cn_symbol,
)
from backend.services.stream.market_app.services.remote_redis_source import (
    RemoteRedisDataSource,
    _is_cn_prefix,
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
        self.last_pipe: _FakePipe | None = None

    def pipeline(self, transaction: bool = False) -> _FakePipe:
        self.last_pipe = _FakePipe(self.mapping)
        return self.last_pipe


def _snapshot(**overrides) -> dict:
    now = int(time.time())
    data = {
        "Now": "12.19",
        "Open": "12.10",
        "High": "12.25",
        "Low": "12.05",
        "PreClose": "12.00",
        "Volume": "1643789",   # 手
        "Amount": "200777.83",  # 万元
        "timestamp": str(now),
    }
    data.update(overrides)
    return data


def test_cn_symbol_predicates():
    assert _is_cn_prefix("SH600000") and _is_cn_prefix("sz000001")
    assert not _is_cn_prefix("AAPL") and not _is_cn_prefix("0700.HK")
    assert _is_cn_symbol("600000.SH") and _is_cn_symbol("000001.SZ")
    assert not _is_cn_symbol("AAPL") and not _is_cn_symbol("0700.HK")


@pytest.mark.asyncio
async def test_remote_snapshot_units_normalized_to_yuan_and_lots():
    source = RemoteRedisDataSource()
    client = _FakeAsyncClient({"market:snapshot:sz000001": _snapshot()})
    source._get_client = lambda: client  # type: ignore[method-assign]

    quotes = await source.fetch_quotes(["000001.SZ"])

    assert len(quotes) == 1
    quote = quotes[0]
    assert quote["current_price"] == 12.19
    assert quote["volume"] == 1_643_789  # 手，原样
    assert quote["amount"] == 2_007_778_300.0  # 万元 -> 元
    # A 股保留三种候选键（小写前缀/大写前缀/legacy）
    assert client.last_pipe is not None
    assert client.last_pipe.keys == [
        "market:snapshot:sz000001",
        "market:snapshot:SZ000001",
        "stock:000001.SZ",
    ]


@pytest.mark.asyncio
async def test_remote_snapshot_non_cn_amount_kept_and_clean_key():
    source = RemoteRedisDataSource()
    client = _FakeAsyncClient({"market:snapshot:AAPL": _snapshot(Now="380.0", PreClose="375.0")})
    source._get_client = lambda: client  # type: ignore[method-assign]

    quotes = await source.fetch_quotes(["AAPL"])

    assert len(quotes) == 1
    assert quotes[0]["amount"] == 200777.83  # 非 A 股不换算
    assert quotes[0]["volume"] == 1_643_789
    # 港股/美股只发原样键，不再拆 aaPL / stock:PL.AA 之类脏键
    assert client.last_pipe is not None
    assert client.last_pipe.keys == ["market:snapshot:AAPL"]


class _Bar:
    trade_date = date(2026, 12, 1)
    close = 12.19
    open = 12.10
    high = 12.25
    low = 12.05
    pre_close = 12.00
    volume = 1_643_789  # 股
    amount = 2_007_778_300.0  # 元
    vwap = 12.19
    limit_up = 13.2
    limit_down = 10.8
    is_st = False
    suspended = False


class _FakeMarketData:
    def latest_trade_date(self):
        return date(2026, 12, 1)

    def load_date(self, trade_date, symbols=None):
        return {"000001.SZ": _Bar()}


@pytest.mark.asyncio
async def test_quantdb_fallback_volume_converted_to_lots():
    source = QuantDBDataSource()
    source._get_market_data = lambda: _FakeMarketData()  # type: ignore[method-assign]

    quotes = await source.fetch_quotes(["000001.SZ"])

    assert len(quotes) == 1
    assert quotes[0]["volume"] == 16_438  # 股 -> 手（÷100，四舍五入）
    assert quotes[0]["amount"] == 2_007_778_300.0  # 元，原样
