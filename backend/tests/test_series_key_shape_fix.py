"""行情读侧键形修复回归（2026-12-03）。

远端行情服按后缀式写 ``market:series:600036.SH`` / ``market:snapshot:600036.SH``，
本机 TDX/QMT 写席按前缀式写。读侧只认一种形时，「只接远端服」的部署 L0 取价
会静默 miss（涨速/分钟特征恒空、撮合降级）。这里锁三条契约：
1. series 候选键覆盖前缀/后缀 × 大小写；
2. 快照审计候选键同样覆盖后缀；
3. 只有后缀键有数据时，批量取价仍能命中。
"""

from __future__ import annotations

import json
import time

import pytest

from backend.services.live_trading.services import quote_source_audit as audit
from backend.services.simulation.services import redis_series_quote as q


def test_series_candidates_cover_prefix_and_suffix():
    for symbol in ("SH600036", "600036.SH", "sh600036"):
        candidates = q.series_key_candidates(symbol)
        assert "market:series:SH600036" in candidates
        assert "market:series:sh600036" in candidates
        assert "market:series:600036.SH" in candidates
        assert "market:series:600036.sh" in candidates


def test_audit_snapshot_candidates_cover_suffix():
    candidates = audit.snapshot_key_candidates("SH600036")
    assert "market:snapshot:sh600036" in candidates
    assert "market:snapshot:600036.SH" in candidates
    assert "market:snapshot:600036.sh" in candidates


class _Pipe:
    def __init__(self, data):
        self._data = data
        self._ops: list[tuple[str, str]] = []

    def zrevrange(self, key, *args, **kwargs):
        self._ops.append(("latest", key))
        return self

    def zrangebyscore(self, key, *args, **kwargs):
        self._ops.append(("window", key))
        return self

    async def execute(self):
        return [self._data.get((op, key), []) for op, key in self._ops]


class _Client:
    def __init__(self, data):
        self._data = data

    def pipeline(self, transaction=False):
        return _Pipe(self._data)


@pytest.mark.asyncio
async def test_fetch_ticks_reads_suffix_only_writer(monkeypatch):
    now = time.time()
    member = json.dumps({"price": 10.5, "source": "remote", "volume": 120})
    data = {
        ("latest", "market:series:600036.SH"): [(member, now)],
        ("window", "market:series:600036.SH"): [(member, now)],
    }
    monkeypatch.setattr(q, "_get_client", lambda: _Client(data))

    ticks = await q.fetch_series_ticks(["SH600036"])

    assert ticks["SH600036"]["price"] == 10.5
    assert ticks["SH600036"]["source"] == "remote"


@pytest.mark.asyncio
async def test_fetch_single_tick_reads_suffix_only_writer(monkeypatch):
    now = time.time()
    member = json.dumps({"price": 9.8, "source": "remote"})
    data = {("latest", "market:series:600036.SH"): [(member, now)]}
    monkeypatch.setattr(q, "_get_client", lambda: _Client(data))

    tick = await q.fetch_series_tick("600036.SH")

    assert tick is not None and tick["price"] == 9.8
