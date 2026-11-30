"""``tdx_full_market_feed`` 单测：pricevol 行映射与批量写契约。

背景（2026-11-30 实测）：get_pricevol 全市场一次 ~3-5s、Redis 批量写 ~160ms，
10 秒一轮的「全市场热快照」替代 QMT 全推（后者把 QMT 单线程主线程压到 92%）。
本文件钉住 ①映射边界（缺字段/零价不写假数据）②series 载荷与 tdx_quote_feed 同构
③批量写命令形状（snapshot/snapshot:tdx/series 三键 + TTL/裁剪）。
"""

from __future__ import annotations

import json

import pytest

from backend.services.live_trading.services import tdx_full_market_feed as fmf


def test_map_pricevol_row_normal():
    row = fmf.map_pricevol_row(
        "600036.SH",
        {"LastClose": "42.58", "Now": "42.19", "Volume": "738136", "Zaf": "-0.92"},
        ts=1796021134,
    )
    assert row is not None
    prefix, snap = row
    assert prefix == "SH600036"
    assert snap["Now"] == pytest.approx(42.19)
    assert snap["PreClose"] == pytest.approx(42.58)
    assert snap["Volume"] == 738136
    assert snap["Zaf"] == pytest.approx(-0.92)
    assert snap["timestamp"] == 1796021134


def test_map_pricevol_row_missing_fields_returns_none():
    assert fmf.map_pricevol_row("600036.SH", {"Now": "42.19"}, 1) is None
    assert fmf.map_pricevol_row("600036.SH", {"LastClose": "42.58"}, 1) is None
    assert fmf.map_pricevol_row("600036.SH", {}, 1) is None
    assert fmf.map_pricevol_row("600036.SH", "not-a-dict", 1) is None  # type: ignore[arg-type]


def test_map_pricevol_row_zero_or_negative_price_returns_none():
    assert (
        fmf.map_pricevol_row("600036.SH", {"LastClose": "0", "Now": "42.19"}, 1) is None
    )
    assert (
        fmf.map_pricevol_row("600036.SH", {"LastClose": "42.58", "Now": "0"}, 1) is None
    )


def test_map_pricevol_row_bad_code_returns_none():
    assert fmf.map_pricevol_row("", {"LastClose": "1", "Now": "1"}, 1) is None


def test_series_payload_shape_matches_quote_feed():
    """series 载荷字段必须与 tdx_quote_feed._write_snapshot 同构（消费方共用）。"""
    snap = {"Now": 42.19, "PreClose": 42.58, "Volume": 100, "timestamp": 1796021134}
    payload = json.loads(fmf.series_payload("SH600036", snap))
    assert set(payload) == {
        "symbol",
        "normalized_symbol",
        "timestamp",
        "datetime",
        "price",
        "open",
        "high",
        "low",
        "volume",
        "amount",
        "is_stale",
        "source",
    }
    assert payload["symbol"] == "SH600036"
    assert payload["price"] == pytest.approx(42.19)
    assert payload["source"] == "tdx_bridge"
    assert payload["is_stale"] is False


class _FakePipe:
    def __init__(self, sink: list) -> None:
        self.sink = sink

    def hset(self, key, mapping=None, **kw):
        self.sink.append(("hset", key, dict(mapping or {})))

    def expire(self, key, ttl):
        self.sink.append(("expire", key, ttl))

    def zadd(self, key, mapping):
        self.sink.append(("zadd", key, dict(mapping)))

    def zremrangebyrank(self, key, start, end):
        self.sink.append(("zremrangebyrank", key, start, end))

    def execute(self):
        self.sink.append(("execute",))


class _FakeClient:
    def __init__(self) -> None:
        self.sink: list = []

    def pipeline(self, transaction=False):
        return _FakePipe(self.sink)


def test_write_batch_writes_three_keys_per_symbol(monkeypatch):
    fake = _FakeClient()
    monkeypatch.setattr(
        "backend.services.live_trading.routers.real_trading_utils._get_stream_series_redis_client",
        lambda: (fake, None, None),
    )
    pairs = [
        ("SH600036", {"Now": 42.19, "PreClose": 42.58, "Volume": 1, "timestamp": 7}),
        ("SZ002851", {"Now": 72.44, "PreClose": 66.14, "Volume": 2, "timestamp": 7}),
    ]
    n = fmf.write_batch(pairs, ts=7)
    assert n == 2
    commands = [c[0] for c in fake.sink]
    # 每只 7 条命令：hset×2 + expire×2 + zadd + zremrangebyrank + expire(series)
    assert commands.count("hset") == 4
    assert commands.count("zadd") == 2
    assert commands.count("execute") == 1
    hset_keys = [c[1] for c in fake.sink if c[0] == "hset"]
    assert "market:snapshot:sh600036" in hset_keys
    assert "market:snapshot:tdx:sh600036" in hset_keys
    zadd_keys = [c[1] for c in fake.sink if c[0] == "zadd"]
    assert zadd_keys == ["market:series:SH600036", "market:series:SZ002851"]
