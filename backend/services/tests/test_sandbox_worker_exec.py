import os

from backend.services.trade.sandbox import worker as sandbox_worker


class _FakeContext:
    def __init__(self):
        self.logs: list[str] = []

    def log(self, message):
        self.logs.append(str(message))

    def set_time(self, _timestamp):
        pass

    def flush_signals(self):
        return []

    def order_target_percent(self, *args, **kwargs):
        return None

    def order(self, *args, **kwargs):
        return None

    def get_position(self, *args, **kwargs):
        return 0

    def get_cash(self, *args, **kwargs):
        return 0.0

    def get_total_asset(self, *args, **kwargs):
        return 0.0


class _FakeQueue:
    def __init__(self):
        self.items: list[object] = []

    def put(self, item):
        self.items.append(item)


_CLASS_ANNOTATION_CODE = """
import pandas as pd


class DemoStrategy:
    def _select_holdings(self, score: pd.Series, current) -> list[str]:
        return []


raise RuntimeError("boom")
"""


def test_class_body_can_reference_imported_modules():
    """exec 必须只用 globals：类体注解里的 `pd` 不能因 globals/locals 分离而丢失。"""
    ctx = _FakeContext()

    ok = sandbox_worker._restricted_execute(_CLASS_ANNOTATION_CODE, ctx)

    assert ok is False
    joined = "\n".join(ctx.logs)
    assert "策略执行异常" in joined
    assert "NameError" not in joined


_MODULE_LEVEL_ON_TICK = """
def on_tick(context):
    context.log("tick-called")
"""


def test_module_level_on_tick_is_invoked(monkeypatch):
    ctx = _FakeContext()

    def _stop(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(sandbox_worker.time, "sleep", _stop)

    ok = sandbox_worker._restricted_execute(_MODULE_LEVEL_ON_TICK, ctx)

    assert ok is True
    assert "tick-called" in ctx.logs


def test_report_finished_pushes_identity_marker():
    queue = _FakeQueue()

    sandbox_worker._report_finished(
        queue,
        {
            "tenant_id": "default",
            "user_id": "10000001",
            "strategy_id": "64",
            "run_id": "run_1",
        },
    )

    assert queue.items == [
        {
            "pid": os.getpid(),
            "tenant_id": "default",
            "user_id": "10000001",
            "strategy_id": "64",
            "run_id": "run_1",
        }
    ]


def test_report_finished_without_queue_is_noop():
    sandbox_worker._report_finished(None, {"strategy_id": "64"})
