"""模拟盘 P1/P2 修复回归（DB-free）。

覆盖 2026-12-03 复核确认的口径问题：
1. 盘中涨跌停必须以「今日 pre_close」重算，不得复用上一交易日的
   limit/suspended；
2. 60–300s 的陈旧 tick 不得当实时价（strict 市价单拒单）；
3. 托管调度必须尊重 observe_only / auto_trade_enabled；
4. 浮盈成本取 ``cost`` 优先（live Lua 只更新 cost）；
5. 投影 payload 必须保留融券冻结款 short_proceeds，权益不得被低估。
"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from backend.services.simulation.models.order import OrderSide, OrderType, SimOrder
from backend.services.simulation.services.execution_engine import (
    MarketSnapshot,
    SimulationExecutionEngine,
)
from backend.services.simulation.services.position_metrics import (
    position_floating_pnl,
)
from backend.services.simulation.services.projection_service import (
    SimulationProjectionService,
)
from backend.services.simulation.services.simulation_hosted_scheduler import (
    _should_trigger,
)

_SH = ZoneInfo("Asia/Shanghai")


# ── 1. 今日涨跌停不得复用上一交易日 ──────────────────────────────────


class _FakeLMD:
    def __init__(self, bar):
        self._bar = bar

    def get_bar(self, symbol, day):
        # 今日分区不存在；上一交易日返回 bar
        return self._bar if day == self._bar.trade_date else None

    def latest_trade_date(self):
        return self._bar.trade_date


def test_enrich_limits_recomputes_today_from_prev_close():
    """昨日 bar 只当今日 pre_close；昨日停牌/涨跌停字段不得套到今天。"""
    prev_bar = SimpleNamespace(
        trade_date=date(2026, 12, 1),
        close=10.0,
        # 昨日自己的限价故意写成离谱值：今日限价必须按昨收重算
        limit_up=99.0,
        limit_down=1.0,
        suspended=True,
        is_st=False,
    )
    with patch(
        "backend.services.simulation.services.local_market_data.get_local_market_data",
        return_value=_FakeLMD(prev_bar),
    ):
        limit_up, limit_down, suspended, lu_price, ld_price = (
            SimulationExecutionEngine._enrich_cn_limits("SH600036", 10.5)
        )

    # 昨日停牌不能推断今日停牌
    assert suspended is False
    # 今日限价 = 昨收 10.0 × (1 ± 10%)，而不是昨日 bar 的 99/1
    assert lu_price == pytest.approx(11.0)
    assert ld_price == pytest.approx(9.0)
    assert limit_up is False and limit_down is False


# ── 2. 陈旧 tick 不得当实时价 ────────────────────────────────────────


def _market_order() -> SimOrder:
    return SimOrder(
        tenant_id="default",
        user_id=1,
        portfolio_id=0,
        symbol="600036.SH",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=100,
    )


@pytest.mark.asyncio
async def test_stale_tick_rejected_for_strict_market_order():
    engine = SimulationExecutionEngine(
        db=SimpleNamespace(), manager=SimpleNamespace(redis=None)
    )
    snapshot = MarketSnapshot(
        price=10.0, price_source="redis_series", quote_age_seconds=120.0
    )

    resolved = await engine._resolve_fill_price(
        _market_order(), None, strict_market=True, snapshot=snapshot
    )

    assert resolved.ok is False
    assert "陈旧" in (resolved.message or "")


@pytest.mark.asyncio
async def test_stale_tick_degraded_for_non_strict_flow():
    """托管/止损等非 strict 流允许降级成交，但必须标 degraded。"""
    engine = SimulationExecutionEngine(
        db=SimpleNamespace(), manager=SimpleNamespace(redis=None)
    )
    snapshot = MarketSnapshot(
        price=10.0, price_source="redis_series", quote_age_seconds=120.0
    )

    resolved = await engine._resolve_fill_price(
        _market_order(), None, strict_market=False, snapshot=snapshot
    )

    assert resolved.ok is True
    assert resolved.degraded is True


# ── 3. observe-only / 自动交易开关 ───────────────────────────────────


def _decision(config: dict):
    return _should_trigger(
        now=datetime.now(_SH), live_trade_config=config, started_day=None
    )


def test_hosted_scheduler_blocks_observe_only():
    decision = _decision({"market": "CN", "trading_permission": "observe_only"})
    assert decision.should_trigger is False
    assert decision.reason == "observe_only"


def test_hosted_scheduler_blocks_auto_trade_disabled():
    decision = _decision({"market": "CN", "auto_trade_enabled": False})
    assert decision.should_trigger is False
    assert decision.reason == "auto_trade_disabled"


# ── 4. 浮盈成本取 cost 优先 ─────────────────────────────────────────


def test_floating_pnl_prefers_live_cost_over_stale_cost_price():
    position = {
        "volume": 200,
        "price": 20.0,
        "cost": 15.0,  # live Lua 维护的真值
        "cost_price": 10.0,  # 投影重建时写入的旧值
    }
    # (20 - 15) × 200；旧实现取 cost_price 会得到 2000
    assert position_floating_pnl(position) == pytest.approx(1000.0)


# ── 5. 融券权益不得被投影重建抹掉 ───────────────────────────────────


def test_projection_payload_keeps_short_proceeds():
    account = SimpleNamespace(
        initial_equity=5000.0,
        cash=5000.0,
        available_cash=5000.0,
        frozen_cash=0.0,
        liabilities=10000.0,  # 与 short_proceeds 同步
        long_market_value=0.0,
        short_market_value=10000.0,
        total_asset=5000.0,
        equity=5000.0,
        maintenance_margin_ratio=0.5,
        last_projected_at=None,
        updated_at=None,
        created_at=None,
    )
    positions = {
        "600519.SH": {
            "volume": 1000,
            "available_volume": 1000,
            "price": 10.0,
            "last_price": 10.0,
            "market_value": 10000.0,
            "cost": 10.0,
            "side": "short",
        }
    }

    payload = SimulationProjectionService.build_cache_payload(
        account=account, positions=positions, source="test"
    )

    assert payload["short_proceeds"] == pytest.approx(10000.0)
    # 5000 cash + 10000 冻结款 − 10000 空头市值 = 5000
    assert payload["total_asset"] == pytest.approx(5000.0)
    assert payload["equity"] == pytest.approx(5000.0)


# ── 6. 日初基线由 EOD 推进（2026-12-03）────────────────────────────


def test_projection_payload_uses_advanced_day_open():
    account = SimpleNamespace(
        initial_equity=100000.0,
        day_open_equity=120000.0,
        cash=100000.0,
        available_cash=100000.0,
        frozen_cash=0.0,
        liabilities=0.0,
        long_market_value=0.0,
        short_market_value=0.0,
        total_asset=100000.0,
        equity=100000.0,
        maintenance_margin_ratio=0.0,
        last_projected_at=None,
        updated_at=None,
        created_at=None,
    )

    payload = SimulationProjectionService.build_cache_payload(
        account=account, positions={}, source="test"
    )

    assert payload["day_open_equity"] == pytest.approx(120000.0)
    assert payload["baseline"]["day_open_equity"] == pytest.approx(120000.0)


def test_projection_payload_falls_back_to_initial_when_not_advanced():
    account = SimpleNamespace(
        initial_equity=100000.0,
        day_open_equity=0.0,
        cash=100000.0,
        available_cash=100000.0,
        frozen_cash=0.0,
        liabilities=0.0,
        long_market_value=0.0,
        short_market_value=0.0,
        total_asset=100000.0,
        equity=100000.0,
        maintenance_margin_ratio=0.0,
        last_projected_at=None,
        updated_at=None,
        created_at=None,
    )

    payload = SimulationProjectionService.build_cache_payload(
        account=account, positions={}, source="test"
    )

    assert payload["day_open_equity"] == pytest.approx(100000.0)


# ── 7. 结算兜底不得用旧日线覆盖已知价（2026-12-03）─────────────────


@pytest.mark.asyncio
async def test_equity_fallback_rejects_stale_daily_bar(monkeypatch):
    from datetime import timedelta

    from backend.services.simulation.services.equity_settlement_worker import (
        SimulationEquitySettlementWorker,
    )

    class _Bar:
        close = 10.0

    class _LMD:
        def __init__(self, day):
            self._day = day

        def latest_trade_date(self):
            return self._day

        def get_bar(self, code, day):
            return _Bar()

    stale = date.today() - timedelta(days=3)
    monkeypatch.setattr(
        "backend.services.simulation.services.local_market_data.get_local_market_data",
        lambda market: _LMD(stale),
    )

    px = await SimulationEquitySettlementWorker._fallback_close(
        object(), "SH600036", "CN"
    )

    assert px == 0.0


@pytest.mark.asyncio
async def test_equity_fallback_accepts_today_bar(monkeypatch):
    from backend.shared.market_sessions import market_timezone
    from backend.services.simulation.services.equity_settlement_worker import (
        SimulationEquitySettlementWorker,
    )

    class _Bar:
        close = 10.0

    class _LMD:
        def __init__(self, day):
            self._day = day

        def latest_trade_date(self):
            return self._day

        def get_bar(self, code, day):
            return _Bar()

    today = datetime.now(market_timezone("CN")).date()
    monkeypatch.setattr(
        "backend.services.simulation.services.local_market_data.get_local_market_data",
        lambda market: _LMD(today),
    )

    px = await SimulationEquitySettlementWorker._fallback_close(
        object(), "SH600036", "CN"
    )

    assert px == pytest.approx(10.0)
