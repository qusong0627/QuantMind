"""模拟盘一键清仓接口单元测试。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from backend.services.simulation.routers.simulation import (
    LiquidatePositionsRequest,
    liquidate_simulation_positions,
)
from backend.services.simulation.services.execution_engine import (
    ExecutionResult,
    MarketSnapshot,
)
from backend.services.trade_shared.deps import AuthContext


def _make_auth() -> AuthContext:
    return AuthContext(
        user_id="10000001",
        tenant_id="default",
        raw_sub="admin",
        roles=["admin"],
        is_admin=True,
    )


@asynccontextmanager
async def _noop_lock(*_args, **_kwargs):
    yield


@pytest.mark.asyncio
async def test_liquidate_force_immediate_uses_fallback_price_and_bypasses_t1():
    """force_immediate=True 时跳过交易时段与 T+1，用持仓最新价立即成交并保留历史账本。"""
    fake_redis = MagicMock()
    fake_redis.client = MagicMock()
    fake_redis.client.set.return_value = True
    fake_db = AsyncMock()

    account_before = {
        "cash": 100000.0,
        "positions": {
            "600036.SH": {"symbol": "600036.SH", "volume": 1000, "price": 35.5},
            "000001.SZ": {"symbol": "000001.SZ", "volume": 500, "cost_price": 12.0},
        },
    }
    account_after = {"cash": 141450.0, "positions": {}}

    fake_order_service = MagicMock()
    fake_order_service.list_orders = AsyncMock(return_value=[])
    fake_order_service.create_order = AsyncMock(
        side_effect=lambda tid, uid, payload: SimpleNamespace(
            order_id=uuid4(),
            symbol=payload.symbol,
            side=payload.side,
            quantity=payload.quantity,
            status=None,
        )
    )

    fake_engine = MagicMock()
    fake_engine._latest_price = AsyncMock(
        return_value=MarketSnapshot(price=0.0, price_source="realtime_quote_unavailable")
    )
    fake_engine.execute_order = AsyncMock(
        side_effect=lambda order, **kw: ExecutionResult(
            success=True,
            price=kw["snapshot"].price,
            quantity=order.quantity,
            commission=5.0,
            message="filled",
        )
    )
    fake_engine.apply_filled = AsyncMock()

    with (
        patch(
            "backend.services.simulation.routers.simulation.SimulationAccountManager.locked_execution",
            side_effect=_noop_lock,
        ),
        patch(
            "backend.services.simulation.routers.simulation.SimulationAccountManager.get_account",
            new=AsyncMock(side_effect=[account_before, account_after]),
        ),
        patch(
            "backend.services.simulation.routers.simulation._stop_simulation_runtime_and_clear_locks",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "backend.services.simulation.routers.simulation._get_latest_price",
            new=AsyncMock(return_value=0.0),
        ),
        patch(
            "backend.services.simulation.routers.simulation._capture_simulation_snapshot",
            new=AsyncMock(),
        ),
        patch(
            "backend.services.simulation.services.order_service.SimOrderService",
            return_value=fake_order_service,
        ),
        patch(
            "backend.services.simulation.services.execution_engine.SimulationExecutionEngine",
            return_value=fake_engine,
        ),
    ):
        resp = await liquidate_simulation_positions(
            LiquidatePositionsRequest(
                market="CN",
                stop_running_strategy=True,
                cancel_open_orders=True,
                force_immediate=True,
                idempotency_key="k1",
            ),
            auth=_make_auth(),
            redis=fake_redis,
            db=fake_db,
        )

    assert resp["success"] is True
    data = resp["data"]
    assert data["strategy_stopped"] is True
    assert data["total"] == 2
    assert data["filled"] == 2
    assert data["queued"] == 0
    assert data["failed"] == 0
    assert data["account"] == account_after

    assert fake_engine.execute_order.await_count == 2
    for call in fake_engine.execute_order.await_args_list:
        assert call.kwargs["allow_stale_market_fill"] is True
        assert call.kwargs["bypass_t_plus_1"] is True
        assert call.kwargs["snapshot"].price > 0


@pytest.mark.asyncio
async def test_liquidate_standard_mode_queues_off_hours_and_skips_t1():
    """标准模式下非交易时段入队 QUEUED；盘中遇 T+1 锁定归类为 skipped。"""
    fake_redis = MagicMock()
    fake_redis.client = None
    fake_db = AsyncMock()

    account_before = {
        "cash": 50000.0,
        "positions": {
            "600036.SH": {"symbol": "600036.SH", "volume": 200, "price": 35.0},
            "000001.SZ": {"symbol": "000001.SZ", "volume": 300, "price": 12.0},
        },
    }

    fake_order_service = MagicMock()
    fake_order_service.list_orders = AsyncMock(return_value=[])
    fake_order_service.queue_order = AsyncMock()
    fake_order_service.create_order = AsyncMock(
        side_effect=lambda tid, uid, payload: SimpleNamespace(
            order_id=uuid4(),
            symbol=payload.symbol,
            side=payload.side,
            quantity=payload.quantity,
            status=None,
        )
    )

    fake_engine = MagicMock()
    # 第一只非交易时段入队，第二只盘中但被 T+1 锁
    fake_engine.assess_execution_window = AsyncMock(
        side_effect=[
            SimpleNamespace(can_execute=False, message="非交易时段", target_trade_date=None),
            SimpleNamespace(can_execute=True, message="ok", target_trade_date=None),
        ]
    )
    fake_engine.execute_order = AsyncMock(
        return_value=ExecutionResult(
            success=False,
            message="Insufficient available volume for sell order (T+1 locked)",
        )
    )
    fake_engine.mark_rejected = AsyncMock()

    with (
        patch(
            "backend.services.simulation.routers.simulation.SimulationAccountManager.locked_execution",
            side_effect=_noop_lock,
        ),
        patch(
            "backend.services.simulation.routers.simulation.SimulationAccountManager.get_account",
            new=AsyncMock(side_effect=[account_before, account_before]),
        ),
        patch(
            "backend.services.simulation.routers.simulation._capture_simulation_snapshot",
            new=AsyncMock(),
        ),
        patch(
            "backend.services.simulation.services.order_service.SimOrderService",
            return_value=fake_order_service,
        ),
        patch(
            "backend.services.simulation.services.execution_engine.SimulationExecutionEngine",
            return_value=fake_engine,
        ),
    ):
        resp = await liquidate_simulation_positions(
            LiquidatePositionsRequest(
                market="CN",
                stop_running_strategy=False,
                cancel_open_orders=False,
                force_immediate=False,
            ),
            auth=_make_auth(),
            redis=fake_redis,
            db=fake_db,
        )

    data = resp["data"]
    assert data["total"] == 2
    assert data["queued"] == 1
    assert data["skipped"] == 1
    assert data["filled"] == 0
    assert data["failed"] == 0


@pytest.mark.asyncio
async def test_liquidate_duplicate_idempotency_key_returns_409():
    fake_redis = MagicMock()
    fake_redis.client = MagicMock()
    fake_redis.client.set.return_value = False
    fake_db = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        await liquidate_simulation_positions(
            LiquidatePositionsRequest(market="CN", idempotency_key="dup-key"),
            auth=_make_auth(),
            redis=fake_redis,
            db=fake_db,
        )
    assert exc_info.value.status_code == 409
