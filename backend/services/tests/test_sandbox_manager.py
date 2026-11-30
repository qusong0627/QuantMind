from __future__ import annotations

import queue as queue_module
from dataclasses import dataclass, field

import pytest

from backend.services.trade.sandbox.manager import (
    SandboxPlatformManager,
    SandboxPoolBusyError,
)


@dataclass
class _FakeProcess:
    pid: int
    alive: bool = True
    joined: bool = False

    def is_alive(self) -> bool:
        return self.alive

    def join(self, timeout: float | None = None) -> None:
        self.joined = True
        self.alive = False

    def terminate(self) -> None:
        self.alive = False


@dataclass
class _FakeQueue:
    items: list[object] = field(default_factory=list)
    closed: bool = False

    def put(self, item: object) -> None:
        self.items.append(item)

    def close(self) -> None:
        self.closed = True


@dataclass
class _FakeDoneQueue:
    items: list[object] = field(default_factory=list)

    def get_nowait(self) -> object:
        if not self.items:
            raise queue_module.Empty
        return self.items.pop(0)


def _build_manager() -> SandboxPlatformManager:
    SandboxPlatformManager._instance = None
    return SandboxPlatformManager(pool_size=2)


def test_submit_strategy_prefers_idle_worker() -> None:
    manager = _build_manager()
    manager._workers = {11: _FakeProcess(pid=11), 12: _FakeProcess(pid=12)}  # type: ignore[assignment]
    manager._task_queues = {11: _FakeQueue(), 12: _FakeQueue()}  # type: ignore[assignment]
    manager._active_runs = {"default_u1_s1": 11}
    manager._ensure_pool_capacity = lambda: None  # type: ignore[method-assign]

    run_id = manager.submit_strategy(
        tenant_id="default",
        user_id="u2",
        strategy_id="s2",
        code_str="print('ok')",
        exec_config={},
    )

    assert run_id
    assert manager._active_runs["default_u2_s2"] == 12
    queue = manager._task_queues[12]
    assert isinstance(queue, _FakeQueue)
    assert len(queue.items) == 1


def test_is_strategy_running_cleans_stale_mapping() -> None:
    manager = _build_manager()
    manager._workers = {21: _FakeProcess(pid=21, alive=False)}  # type: ignore[assignment]
    manager._task_queues = {21: _FakeQueue()}  # type: ignore[assignment]
    manager._active_runs = {"default_u1_s1": 21}

    running = manager.is_strategy_running("default", "u1", "s1")
    assert running is False
    assert "default_u1_s1" not in manager._active_runs


def test_stop_strategy_refuses_to_kill_shared_worker(monkeypatch) -> None:
    manager = _build_manager()
    manager._workers = {31: _FakeProcess(pid=31)}  # type: ignore[assignment]
    manager._task_queues = {31: _FakeQueue()}  # type: ignore[assignment]
    manager._active_runs = {"default_u1_s1": 31, "default_u2_s2": 31}

    killed: list[int] = []
    monkeypatch.setattr(
        "backend.services.trade.sandbox.manager.os.kill",
        lambda pid, sig: killed.append(pid),
    )

    stopped = manager.stop_strategy("default", "u1", "s1")
    assert stopped is False
    assert killed == []
    assert "default_u1_s1" not in manager._active_runs
    assert manager._active_runs["default_u2_s2"] == 31


def test_done_report_releases_crashed_strategy_occupancy() -> None:
    """策略异常退出后进程仍存活，必须靠回报释放占用，否则单 worker 池永远 No idle。"""
    manager = _build_manager()
    manager._workers = {41: _FakeProcess(pid=41)}  # type: ignore[assignment]
    manager._task_queues = {41: _FakeQueue()}  # type: ignore[assignment]
    manager._active_runs = {"default_u1_s1": 41}
    manager._done_queue = _FakeDoneQueue(  # type: ignore[assignment]
        [
            {
                "pid": 41,
                "tenant_id": "default",
                "user_id": "u1",
                "strategy_id": "s1",
                "run_id": "run_1",
            }
        ]
    )

    manager._purge_dead_workers()

    assert "default_u1_s1" not in manager._active_runs
    assert manager._select_idle_worker_pid() == 41


def test_stale_done_report_keeps_restarted_strategy() -> None:
    """停止后在替补 worker 上重启，旧 worker 的迟到回报不能清掉新占用。"""
    manager = _build_manager()
    manager._workers = {41: _FakeProcess(pid=41), 42: _FakeProcess(pid=42)}  # type: ignore[assignment]
    manager._task_queues = {41: _FakeQueue(), 42: _FakeQueue()}  # type: ignore[assignment]
    manager._active_runs = {"default_u1_s1": 42}
    manager._done_queue = _FakeDoneQueue(  # type: ignore[assignment]
        [
            {
                "pid": 41,
                "tenant_id": "default",
                "user_id": "u1",
                "strategy_id": "s1",
                "run_id": "run_old",
            }
        ]
    )

    manager._purge_dead_workers()

    assert manager._active_runs["default_u1_s1"] == 42


def test_submit_raises_typed_busy_error_when_pool_exhausted() -> None:
    manager = _build_manager()
    manager._workers = {51: _FakeProcess(pid=51)}  # type: ignore[assignment]
    manager._task_queues = {51: _FakeQueue()}  # type: ignore[assignment]
    manager._active_runs = {"default_u1_s1": 51}
    manager._ensure_pool_capacity = lambda: None  # type: ignore[method-assign]

    with pytest.raises(SandboxPoolBusyError):
        manager.submit_strategy(
            tenant_id="default",
            user_id="u2",
            strategy_id="s2",
            code_str="print('ok')",
            exec_config={},
        )
