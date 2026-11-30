"""模拟盘撮合拒单测试：涨跌停、停牌、无行情、T+1 可卖量、费用。

适配当前 SimulationExecutionEngine 接口：行情经 `_latest_price` 返回
`MarketSnapshot`，成交量/资金经 `SimulationAccountManager.update_balance`
（这里用 mock 模拟，含可卖量不足的失败分支）。错误以文本消息返回。
"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.services.simulation.models.order import OrderSide, OrderType, SimOrder
from backend.services.simulation.services.execution_engine import (
    MarketSnapshot,
    SimulationExecutionEngine,
)


class _FakeDb:
    async def execute(self, *args, **kwargs):
        raise AssertionError("db.execute should not be called in these tests")


def _manager(balance_result: dict | None = None) -> SimpleNamespace:
    """账户替身：默认成交成功；传入 balance_result 可模拟资金/可卖量不足。"""
    m = SimpleNamespace()
    m.update_balance = AsyncMock(
        return_value={"success": True} if balance_result is None else balance_result
    )
    m.get_account = AsyncMock(return_value={"cash": 1_000_000.0})
    m.redis = None
    return m


def _snapshot(
    *,
    price: float = 10.0,
    source: str = "market_data_service",
    limit_up: bool = False,
    limit_down: bool = False,
    suspended: bool = False,
) -> MarketSnapshot:
    return MarketSnapshot(
        price=price,
        price_source=source,
        limit_up=limit_up,
        limit_down=limit_down,
        suspended=suspended,
    )


def _engine(
    snapshot: MarketSnapshot | None,
    manager: SimpleNamespace | None = None,
) -> SimulationExecutionEngine:
    mgr = manager or _manager()
    eng = SimulationExecutionEngine(db=_FakeDb(), manager=mgr)
    eng._latest_price = AsyncMock(return_value=snapshot)
    return eng, mgr


def _make_order(side: OrderSide, quantity: float = 100.0) -> SimOrder:
    return SimOrder(
        tenant_id="default",
        user_id=1001,
        portfolio_id=0,
        symbol="SH600000",
        side=side,
        order_type=OrderType.MARKET,
        quantity=quantity,
    )


@pytest.mark.asyncio
async def test_execute_order_blocks_buy_when_limit_up():
    engine, manager = _engine(_snapshot(price=11.0, limit_up=True))

    result = await engine.execute_order(_make_order(OrderSide.BUY))

    assert result.success is False
    assert "Limit-up locked" in result.message
    assert manager.update_balance.called is False


@pytest.mark.asyncio
async def test_execute_order_blocks_sell_when_limit_down():
    engine, manager = _engine(_snapshot(price=9.0, limit_down=True))

    result = await engine.execute_order(_make_order(OrderSide.SELL))

    assert result.success is False
    assert "Limit-down locked" in result.message
    assert manager.update_balance.called is False


@pytest.mark.asyncio
async def test_execute_order_blocks_when_suspended():
    engine, manager = _engine(_snapshot(suspended=True))

    result = await engine.execute_order(_make_order(OrderSide.BUY))

    assert result.success is False
    assert "suspended" in result.message.lower()
    assert manager.update_balance.called is False


@pytest.mark.asyncio
async def test_execute_order_blocks_when_no_market_data():
    """无行情（实时+DB 兜底都失败）必须拒单，绝不虚构价格成交。"""
    engine, manager = _engine(_snapshot(price=0.0, source="unavailable"))

    result = await engine.execute_order(_make_order(OrderSide.BUY))

    assert result.success is False
    assert "无法获取" in result.message
    assert manager.update_balance.called is False


@pytest.mark.asyncio
async def test_execute_order_blocks_sell_exceeding_available_volume():
    """T+1：可卖量不足时，账户层拒绝，撮合不落地成交。"""
    engine, manager = _engine(
        _snapshot(),
        _manager(
            balance_result={"success": False, "reason": "INSUFFICIENT_AVAILABLE_VOLUME"}
        ),
    )

    result = await engine.execute_order(_make_order(OrderSide.SELL, quantity=300.0))

    assert result.success is False
    assert "INSUFFICIENT_AVAILABLE_VOLUME" in result.message
    assert manager.update_balance.called is True


@pytest.mark.asyncio
async def test_execute_order_fills_buy_and_charges_min_commission_no_stamp():
    engine, manager = _engine(_snapshot(price=10.0))

    result = await engine.execute_order(_make_order(OrderSide.BUY))

    assert result.success is True
    assert result.quantity == 100
    assert result.commission >= 5.0  # 最低佣金（默认 5 元）
    assert result.stamp_duty == 0.0  # 买入不收印花税
    assert result.price == pytest.approx(10.0, abs=0.01)
    assert manager.update_balance.called is True
    _, kwargs = manager.update_balance.call_args
    assert kwargs["delta_volume"] == 100
    assert kwargs["delta_cash"] < 0


@pytest.mark.asyncio
async def test_execute_order_fills_sell_and_charges_stamp_duty():
    engine, manager = _engine(_snapshot(price=10.0))

    result = await engine.execute_order(_make_order(OrderSide.SELL))

    assert result.success is True
    assert result.stamp_duty > 0  # A 股卖出征收印花税
    assert manager.update_balance.called is True
    _, kwargs = manager.update_balance.call_args
    assert kwargs["delta_volume"] == -100


@pytest.mark.asyncio
async def test_execute_order_blocks_market_on_stale_local_close():
    """非 bootstrap：本地日线收盘价不得给市价单成交。"""
    engine, manager = _engine(_snapshot(price=10.0, source="local_daily_close"))

    result = await engine.execute_order(_make_order(OrderSide.BUY))

    assert result.success is False
    assert "非实时行情" in result.message
    assert manager.update_balance.called is False


@pytest.mark.asyncio
async def test_execute_order_allows_stale_market_fill_when_flagged():
    """Bootstrap：显式 allow_stale_market_fill 时可用本地日线市价成交。"""
    engine, manager = _engine(_snapshot(price=10.0, source="local_daily_close"))

    result = await engine.execute_order(
        _make_order(OrderSide.BUY),
        allow_stale_market_fill=True,
    )

    assert result.success is True
    assert result.quantity == 100
    assert result.price_source == "local_daily_close"
    assert manager.update_balance.called is True


@pytest.mark.asyncio
async def test_execute_order_fills_large_order_at_quote():
    """报价驱动：大单不再按未验证金额上限裁剪，按委托量全额成交。"""
    engine, manager = _engine(_snapshot(price=32.27))

    result = await engine.execute_order(_make_order(OrderSide.BUY, quantity=8_200))

    assert result.success is True
    assert result.quantity == 8_200
    assert result.requested_quantity == 8_200
    assert result.message == "filled"
    _, kwargs = manager.update_balance.call_args
    assert kwargs["delta_volume"] == 8_200


@pytest.mark.asyncio
async def test_execute_order_ignores_volume_and_fills_full_quantity():
    """没有成交量/流动性信息也照常全额成交。"""
    engine, manager = _engine(_snapshot(price=10.0))

    result = await engine.execute_order(_make_order(OrderSide.BUY, quantity=1_000))

    assert result.success is True
    assert result.quantity == 1_000
    assert result.message == "filled"
    _, kwargs = manager.update_balance.call_args
    assert kwargs["delta_volume"] == 1_000


@pytest.mark.asyncio
async def test_mark_rejected_keeps_partial_fill():
    """已有成交时只能撤剩余量，不能把整单标成 rejected。"""
    engine, _ = _engine(_snapshot())
    engine._set_projection_status = AsyncMock()
    engine.db = SimpleNamespace(commit=AsyncMock(), refresh=AsyncMock())
    order = _make_order(OrderSide.BUY, quantity=900)
    order.filled_quantity = 100

    await engine.mark_rejected(order, "insufficient_realtime_liquidity")

    assert order.status.value == "cancelled"
    assert order.filled_quantity == 100
    assert "Remainder cancelled" in (order.remarks or "")
    engine._set_projection_status.assert_awaited_once()
    assert engine._set_projection_status.await_args.args[1] == "cancelled"


def test_enrich_cn_limits_ignores_stale_daily_bar(monkeypatch):
    """今日日线缺失时不得拿旧 bar 的涨停价误杀。"""
    from backend.services.simulation.services import local_market_data as lmd_mod

    class _FakeLmd:
        def __init__(self):
            self.calls = []

        def get_bar(self, symbol, trade_date):
            self.calls.append((symbol, trade_date))
            return None

        def st_symbols(self):
            return frozenset()

    fake = _FakeLmd()
    monkeypatch.setattr(lmd_mod, "get_local_market_data", lambda market=None: fake)

    lu, ld, suspended, lu_price, ld_price = SimulationExecutionEngine._enrich_cn_limits(
        "002767.SZ", 13.28
    )

    assert (lu, ld, suspended) == (False, False, False)
    assert lu_price is None and ld_price is None
    assert fake.calls and fake.calls[0][1] == date.today()


def test_enrich_cn_limits_computes_today_limit_from_pre_close(monkeypatch):
    """今日日线缺失但快照有昨收时，按板块规则现算今日涨停。"""
    from backend.services.simulation.services import local_market_data as lmd_mod

    class _FakeLmd:
        def get_bar(self, symbol, trade_date):
            return None

        def st_symbols(self):
            return frozenset()

    monkeypatch.setattr(
        lmd_mod, "get_local_market_data", lambda market=None: _FakeLmd()
    )

    lu, ld, suspended, lu_price, ld_price = SimulationExecutionEngine._enrich_cn_limits(
        "002767.SZ", 13.98, 12.71
    )

    assert suspended is False
    assert lu_price == pytest.approx(13.98, abs=0.01)
    assert lu is True
    assert ld_price == pytest.approx(11.44, abs=0.01)
