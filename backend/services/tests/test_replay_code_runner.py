"""回放 code 模式执行器测试（DB-free：inline list 池 + stub 行情）."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from backend.services.simulation.replay import code_runner


def _bar(price: float) -> SimpleNamespace:
    return SimpleNamespace(
        open=price, high=price, low=price, close=price, volume=10000.0,
        pre_close=price, limit_up=price * 1.1, limit_down=price * 0.9,
        suspended=False,
    )


class _StubMD:
    def __init__(self) -> None:
        self.days = [date(2024, 1, d) for d in (2, 3, 4, 5, 8)]

    def _sessions(self) -> list[int]:
        return [d.year * 10000 + d.month * 100 + d.day for d in self.days]

    def load_date(self, trade_date, symbols=None):
        bars = {"600036.SH": _bar(10.0), "000001.SZ": _bar(20.0)}
        if symbols is None:
            return dict(bars)
        wanted = set(symbols)
        return {k: v for k, v in bars.items() if k in wanted}


_STRATEGY = """
def setup(ctx):
    ctx.universe = ['SH600036', 'SZ000001']
    ctx.start = '2024-01-02'
    ctx.end = '2024-01-08'
    ctx.cash = 1000000

def on_universe(ctx, date, snapshot):
    ctx.buy('SH600036', weight=0.5, reason='test')
"""


def _account(cash: float = 1_000_000.0) -> dict:
    return {"cash": cash, "positions": {}, "total_asset": cash}


def test_prepare_applies_session_pool():
    sid = uuid.uuid4()
    try:
        compiled = code_runner.prepare_session(
            sid, _STRATEGY,
            market_data=_StubMD(),
            start=date(2024, 1, 2), end=date(2024, 1, 8), cash=1_000_000.0,
            pool_ref="list:SH600036",
            tenant_id="default", user_id="0",
        )
    finally:
        pass
    try:
        assert compiled.symbols == ["SH600036"]
        assert compiled.pool_id == "inline"
    finally:
        code_runner.drop_session(sid)


def test_prepare_code_pool_wins_over_session_pool():
    code = _STRATEGY.replace(
        "ctx.cash = 1000000",
        "ctx.cash = 1000000\n    ctx.stock_pool = 'list:SZ000001'",
    )
    sid = uuid.uuid4()
    try:
        compiled = code_runner.prepare_session(
            sid, code,
            market_data=_StubMD(),
            start=date(2024, 1, 2), end=date(2024, 1, 8), cash=1_000_000.0,
            pool_ref="list:SH600036",
            tenant_id="default", user_id="0",
        )
        assert compiled.symbols == ["SZ000001"]
    finally:
        code_runner.drop_session(sid)


def test_prepare_rejects_unsafe_code():
    with pytest.raises(ValueError, match="安全检查"):
        code_runner.prepare_session(
            uuid.uuid4(), "import os\nos.system('x')",
            market_data=_StubMD(),
            start=date(2024, 1, 2), end=date(2024, 1, 8), cash=1_000_000.0,
        )


def test_run_code_day_emits_pool_scoped_orders():
    sid = uuid.uuid4()
    md = _StubMD()
    try:
        code_runner.prepare_session(
            sid, _STRATEGY,
            market_data=md,
            start=date(2024, 1, 2), end=date(2024, 1, 8), cash=1_000_000.0,
            pool_ref="list:SH600036",
            tenant_id="default", user_id="0",
        )
        bars = md.load_date(date(2024, 1, 3), None)
        orders, info = code_runner.run_code_day(
            sid, date(2024, 1, 3), _account(), bars, md
        )
    finally:
        code_runner.drop_session(sid)
    assert len(orders) == 1
    o = orders[0]
    assert o.symbol == "600036.SH"
    assert o.side == "BUY"
    # 100 万 * 0.5 / 10 元 = 50000 股（整手）
    assert o.quantity == 50000
    assert o.price == 10.0
    assert info["signal_count"] == 1
    assert info["pool_id"] == "inline"


def test_intents_outside_pool_dropped():
    from backend.services.engine.strategy_lab.sdk.context import Context

    sid = uuid.uuid4()
    md = _StubMD()
    code = _STRATEGY.replace(
        "ctx.buy('SH600036', weight=0.5, reason='test')",
        "ctx.buy('SZ000001', weight=0.5, reason='outside')",
    )
    try:
        code_runner.prepare_session(
            sid, code,
            market_data=md,
            start=date(2024, 1, 2), end=date(2024, 1, 8), cash=1_000_000.0,
            pool_ref="list:SH600036",
            tenant_id="default", user_id="0",
        )
        bars = md.load_date(date(2024, 1, 3), None)
        orders, _ = code_runner.run_code_day(
            sid, date(2024, 1, 3), _account(), bars, md
        )
    finally:
        code_runner.drop_session(sid)
    # 池外手写单被安全网丢弃
    assert orders == []
    assert Context is not None


# ── 未来函数：决策看上一交易日、成交用当日 open（2026-12-03）────────────


def _bar_oc(open_price: float, close_price: float) -> SimpleNamespace:
    return SimpleNamespace(
        open=open_price,
        high=max(open_price, close_price),
        low=min(open_price, close_price),
        close=close_price,
        volume=10000.0,
        pre_close=open_price,
        limit_up=max(open_price, close_price) * 1.1,
        limit_down=min(open_price, close_price) * 0.9,
        suspended=False,
    )


class _GapMD:
    """2024-01-03 平盘 10/10；2024-01-04 大阳线 open=15 close=20。"""

    def __init__(self) -> None:
        self.days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5), date(2024, 1, 8)]

    def _sessions(self) -> list[int]:
        return [d.year * 10000 + d.month * 100 + d.day for d in self.days]

    def load_date(self, trade_date, symbols=None):
        if trade_date == date(2024, 1, 4):
            bars = {"600036.SH": _bar_oc(15.0, 20.0)}
        else:
            bars = {"600036.SH": _bar_oc(10.0, 10.0)}
        if symbols is None:
            return dict(bars)
        wanted = set(symbols)
        return {k: v for k, v in bars.items() if k in wanted}


_UP_STRATEGY = """
def setup(ctx):
    ctx.universe = ['SH600036']
    ctx.start = '2024-01-02'
    ctx.end = '2024-01-08'
    ctx.cash = 1000000

def on_bar(ctx, bar):
    if bar.close > bar.open:
        ctx.buy('SH600036', weight=0.5, reason='today-up')
"""

_PREV_CLOSE_STRATEGY = """
def setup(ctx):
    ctx.universe = ['SH600036']
    ctx.start = '2024-01-02'
    ctx.end = '2024-01-08'
    ctx.cash = 1000000

def on_bar(ctx, bar):
    if bar.close == 10:
        ctx.buy('SH600036', weight=0.5, reason='prev-close-10')
"""


def test_on_bar_sees_previous_session_not_today_close():
    """当日大阳线（close>open）不得成为当日决策依据。"""
    sid = uuid.uuid4()
    md = _GapMD()
    try:
        code_runner.prepare_session(
            sid, _UP_STRATEGY,
            market_data=md,
            start=date(2024, 1, 2), end=date(2024, 1, 8), cash=1_000_000.0,
            pool_ref="list:SH600036",
            tenant_id="default", user_id="0",
        )
        bars = md.load_date(date(2024, 1, 4), None)
        orders, _ = code_runner.run_code_day(
            sid, date(2024, 1, 4), _account(), bars, md
        )
    finally:
        code_runner.drop_session(sid)
    # 修复前 on_bar 看到 01-04 的 close=20/open=15 → 下买单
    assert orders == []


def test_decision_uses_prev_close_while_fill_uses_today_open():
    """决策价 = 上一交易日 close=10；成交价 = 当日 open=15。"""
    sid = uuid.uuid4()
    md = _GapMD()
    try:
        code_runner.prepare_session(
            sid, _PREV_CLOSE_STRATEGY,
            market_data=md,
            start=date(2024, 1, 2), end=date(2024, 1, 8), cash=1_000_000.0,
            pool_ref="list:SH600036",
            tenant_id="default", user_id="0",
        )
        bars = md.load_date(date(2024, 1, 4), None)
        orders, _ = code_runner.run_code_day(
            sid, date(2024, 1, 4), _account(), bars, md
        )
    finally:
        code_runner.drop_session(sid)
    assert len(orders) == 1
    assert orders[0].price == 15.0
    # 100 万 × 50% ÷ 15 元 = 33333.3 → 整手 33300
    assert orders[0].quantity == 33300
