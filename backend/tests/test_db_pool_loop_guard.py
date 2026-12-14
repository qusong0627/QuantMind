"""回归：同一个进程里跨事件循环复用 asyncpg 连接池必须自动重建。

线上故障（2026-12-14）：Celery worker 进程里回测用自己的持久 loop，
alpha 因子任务 / 数据状态任务用 ``asyncio.run`` 或 ``persistent_event_loop``
的 pump loop，但它们共用同一个全局 DatabaseManager 与同一个连接池。
池绑定在第一个 loop 上，另一个 loop 一用就抛
``RuntimeError: ... got Future attached to a different loop``；
池里残留的旧连接还会让该进程后续任务持续失败——回测表现为配置完点执行后
瞬时「回测失败」。
"""

import asyncio

from backend.shared.database_manager_v2 import DatabaseManager


def _new_manager() -> DatabaseManager:
    return DatabaseManager()


def test_rebuilds_pools_when_running_loop_changes(monkeypatch):
    manager = _new_manager()
    rebuilt_on: list[asyncio.AbstractEventLoop] = []

    async def fake_initialize():
        loop = asyncio.get_running_loop()
        rebuilt_on.append(loop)
        manager._initialized = True
        manager._bound_loop = loop

    monkeypatch.setattr(manager, "initialize", fake_initialize)

    async def bind_to_first_loop():
        manager._initialized = True
        manager._bound_loop = asyncio.get_running_loop()

    asyncio.run(bind_to_first_loop())

    async def use_from_second_loop():
        await manager._ensure_current_loop_pools()

    asyncio.run(use_from_second_loop())

    assert len(rebuilt_on) == 1
    assert manager._bound_loop is rebuilt_on[0]
    assert manager._initialized is True


def test_keeps_pools_when_loop_is_unchanged(monkeypatch):
    manager = _new_manager()
    calls = 0

    async def fake_initialize():
        nonlocal calls
        calls += 1

    monkeypatch.setattr(manager, "initialize", fake_initialize)

    async def use_same_loop():
        manager._initialized = True
        manager._bound_loop = asyncio.get_running_loop()
        await manager._ensure_current_loop_pools()

    asyncio.run(use_same_loop())

    assert calls == 0
    assert manager._initialized is True


def test_celery_tasks_run_async_uses_shared_worker_loop(monkeypatch):
    """Celery 任务不得再用 asyncio.run 创建临时 loop。"""
    import pytest

    pytest.importorskip(
        "exchange_calendars", reason="celery_tasks 依赖推理链路的第三方包，本地未必安装"
    )

    import backend.shared.persistent_event_loop as persistent_event_loop
    from backend.services.engine.tasks import celery_tasks

    seen = {}

    def fake_run(coro, timeout=30.0):
        seen["timeout"] = timeout
        coro.close()
        return "shared-loop-result"

    monkeypatch.setattr(persistent_event_loop, "run", fake_run)

    async def dummy():
        return None

    assert celery_tasks._run_async(dummy()) == "shared-loop-result"
    # 长任务（回测/补数）不能被 30s 默认超时打断
    assert seen["timeout"] is None
