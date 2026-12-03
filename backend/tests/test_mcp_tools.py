"""MCP tool handler behavior with a fake upstream context."""

import asyncio

import pytest

from backend.services.mcp.auth import Identity
from backend.services.mcp.errors import McpError
from backend.services.mcp.shaper import unwrap
from backend.services.mcp.tools import backtest, tasks


class FakeCtx:
    def __init__(self, response=None, missing=None):
        self.identity = Identity(
            access_key="qm_test_ak",
            user_id="u1",
            tenant_id="default",
            scopes=["quant.read", "task.run"],
        )
        self.response = response if response is not None else {}
        self.missing_sources = missing or []
        self.warnings = []

    async def fetch(self, *args, **kwargs):
        return self.response

    async def gather(self, calls):
        return {name: await coro for name, coro in calls}


def test_unwrap_keeps_business_status_without_data():
    assert unwrap({"status": "running", "progress": 1}) == {
        "status": "running",
        "progress": 1,
    }


def test_unwrap_strips_api_envelope():
    assert unwrap({"code": 200, "data": {"status": "completed"}}) == {
        "status": "completed"
    }


def test_task_status_reads_upstream_status(monkeypatch):
    monkeypatch.setattr(tasks.task_store, "client", lambda: None)
    ctx = FakeCtx(response={"status": "running", "progress": 0.5})
    result = asyncio.run(
        tasks.qm_task_status(ctx, {"task_id": "task_tr_train_20261203_abcd"})
    )
    assert result["status"] == "running"
    assert result["kind"] == "model_training"
    assert result["cancellable"] is True


def test_task_status_unknown_qlib_id_is_not_found(monkeypatch):
    monkeypatch.setattr(tasks.task_store, "client", lambda: None)
    ctx = FakeCtx(response={"backtest_id": "bt1"})
    result = asyncio.run(tasks.qm_task_status(ctx, {"task_id": "task_bt_bt1"}))
    assert result["status"] == "not_found"


def test_backtest_requires_real_strategy():
    ctx = FakeCtx()
    with pytest.raises(McpError) as exc:
        asyncio.run(backtest.qm_run_backtest(ctx, {}))
    assert exc.value.code == "INVALID_ARGUMENT"


def test_backtest_stamps_identity_and_returns_task(monkeypatch):
    monkeypatch.setattr(tasks.task_store, "client", lambda: None)
    seen = {}

    class Ctx(FakeCtx):
        async def fetch(self, *args, **kwargs):
            seen["json"] = kwargs.get("json_body")
            seen["params"] = kwargs.get("params")
            return {"backtest_id": "bt_demo", "status": "pending"}

    result = asyncio.run(
        backtest.qm_run_backtest(
            Ctx(),
            {"strategy_type": "TopkDropout", "strategy_params": {"topk": 30}},
        )
    )
    assert result["task_id"] == "task_bt_bt_demo"
    assert seen["json"]["user_id"] == "u1"
    assert seen["json"]["tenant_id"] == "default"
    assert seen["params"] == {"async_mode": "true"}
