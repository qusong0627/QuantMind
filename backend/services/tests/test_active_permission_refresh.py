import json

import pytest
from unittest.mock import AsyncMock, patch

from backend.services.live_trading.services import active_permission_service as aps
from backend.shared.simulation_account_keys import active_strategy_key


class _FakeRedis:
    def __init__(self, data: dict | None = None):
        self.data = dict(data or {})
        self.set_calls: list[tuple[str, str]] = []

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return False
        self.data[key] = value
        self.set_calls.append((key, value))
        return True


def _payload(**overrides):
    base = {
        "strategy_id": "64",
        "run_id": "run_1",
        "mode": "SIMULATION",
        "strategy_name": "动态仓位TOPK策略",
        "execution_config": {
            "trading_permission": "observe_only",
            "auto_trade_enabled": False,
        },
        "live_trade_config": {
            "trading_permission": "observe_only",
            "auto_trade_enabled": False,
        },
        "trading_permission": "observe_only",
        "signal_readiness": {"available": False, "status": "window_pending"},
        "runtime_tenant_id": "default",
        "runtime_user_id": "10000001",
    }
    base.update(overrides)
    return base


def _ready():
    return {
        "available": True,
        "status": "ready",
        "message": "默认模型最新推理信号可用于自动交易",
        "trading_permission": "trade_enabled",
        "signal_count": 5,
        "latest_run_id": "run_1",
    }


@pytest.mark.asyncio
async def test_window_open_upgrades_observe_only_snapshot():
    key = active_strategy_key("default", "10000001")
    redis = _FakeRedis({key: json.dumps(_payload())})

    with patch.object(aps, "_evaluate_permission", AsyncMock(return_value=_ready())):
        result = await aps.refresh_active_permission(
            redis_client=redis, tenant_id="default", user_id="10000001"
        )

    assert result is not None
    assert result["trading_permission"] == "trade_enabled"
    assert result["execution_config"]["trading_permission"] == "trade_enabled"
    assert result["execution_config"]["auto_trade_enabled"] is True
    assert result["live_trade_config"]["auto_trade_enabled"] is True
    assert result["signal_readiness"]["status"] == "ready"

    stored = json.loads(redis.data[key])
    assert stored["trading_permission"] == "trade_enabled"
    assert stored["execution_config"]["auto_trade_enabled"] is True
    assert stored["signal_readiness"]["status"] == "ready"
    # 其它字段必须原样保留
    assert stored["strategy_id"] == "64"
    assert stored["strategy_name"] == "动态仓位TOPK策略"


@pytest.mark.asyncio
async def test_window_expired_downgrades_trade_enabled_snapshot():
    key = active_strategy_key("default", "10000001")
    ready_payload = _payload(
        trading_permission="trade_enabled",
        execution_config={
            "trading_permission": "trade_enabled",
            "auto_trade_enabled": True,
        },
        live_trade_config={
            "trading_permission": "trade_enabled",
            "auto_trade_enabled": True,
        },
        signal_readiness={"available": True, "status": "ready"},
    )
    redis = _FakeRedis({key: json.dumps(ready_payload)})
    expired = {
        "available": False,
        "status": "window_expired",
        "message": "当前默认模型最新推理结果已超过可执行窗口",
        "trading_permission": "observe_only",
    }

    with patch.object(aps, "_evaluate_permission", AsyncMock(return_value=expired)):
        result = await aps.refresh_active_permission(
            redis_client=redis, tenant_id="default", user_id="10000001"
        )

    assert result["trading_permission"] == "observe_only"
    assert result["execution_config"]["auto_trade_enabled"] is False
    stored = json.loads(redis.data[key])
    assert stored["trading_permission"] == "observe_only"
    assert stored["signal_readiness"]["status"] == "window_expired"


@pytest.mark.asyncio
async def test_real_mode_snapshot_is_never_rewritten():
    key = active_strategy_key("default", "10000001")
    real_payload = _payload(mode="REAL", trading_permission="blocked")
    redis = _FakeRedis({key: json.dumps(real_payload)})
    evaluate = AsyncMock(return_value=_ready())

    with patch.object(aps, "_evaluate_permission", evaluate):
        result = await aps.refresh_active_permission(
            redis_client=redis, tenant_id="default", user_id="10000001"
        )

    assert result == real_payload
    evaluate.assert_not_awaited()
    assert redis.set_calls == []


@pytest.mark.asyncio
async def test_refresh_is_throttled_per_user():
    key = active_strategy_key("default", "10000001")
    redis = _FakeRedis({key: json.dumps(_payload())})
    evaluate = AsyncMock(return_value=_ready())

    with patch.object(aps, "_evaluate_permission", evaluate):
        await aps.refresh_active_permission(
            redis_client=redis, tenant_id="default", user_id="10000001"
        )
        second = await aps.refresh_active_permission(
            redis_client=redis, tenant_id="default", user_id="10000001"
        )

    assert evaluate.await_count == 1
    assert second["trading_permission"] == "trade_enabled"


@pytest.mark.asyncio
async def test_restart_during_refresh_keeps_new_snapshot():
    key = active_strategy_key("default", "10000001")
    redis = _FakeRedis({key: json.dumps(_payload())})
    restarted = _payload(run_id="run_2", trading_permission="observe_only")

    async def _restart_while_evaluating(*args, **kwargs):
        # 模拟评估期间用户重启：快照已被新 run 覆盖
        redis.data[key] = json.dumps(restarted)
        return _ready()

    with patch.object(
        aps, "_evaluate_permission", AsyncMock(side_effect=_restart_while_evaluating)
    ):
        result = await aps.refresh_active_permission(
            redis_client=redis, tenant_id="default", user_id="10000001"
        )

    assert result["run_id"] == "run_2"
    assert json.loads(redis.data[key])["run_id"] == "run_2"
    assert json.loads(redis.data[key])["trading_permission"] == "observe_only"


@pytest.mark.asyncio
async def test_missing_redis_client_returns_none():
    assert (
        await aps.refresh_active_permission(
            redis_client=None, tenant_id="default", user_id="10000001"
        )
        is None
    )
