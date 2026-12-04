"""MCP tool handler behavior with a fake upstream context."""

import asyncio
import time

import pytest

from backend.services.mcp.auth import Identity
from backend.services.mcp.errors import McpError
from backend.services.mcp.registry import TOOL_META_KEY
from backend.services.mcp.shaper import sample_points, to_bool, unwrap
from backend.services.mcp.task import task_store
from backend.services.mcp.tools import backtest, factor, inference, tasks


@pytest.fixture(autouse=True)
def _unlimited_capacity(monkeypatch):
    """Keep the per-user concurrency quota out of the way of handler tests."""
    from backend.services.mcp.config import config

    monkeypatch.setattr(config, "max_task_concurrency", 10_000)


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

    def note(self, message):
        self.warnings.append(message)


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


# ---------------------------------------------------------------------------
# Shared helpers / coercion
# ---------------------------------------------------------------------------


def test_to_bool_parses_stringly_typed_arguments():
    assert to_bool("false") is False
    assert to_bool("0") is False
    assert to_bool("no") is False
    assert to_bool("true") is True
    assert to_bool("1") is True
    assert to_bool(True) is True
    assert to_bool(None, True) is True
    # Unknown values fall back to the schema default instead of guessing.
    assert to_bool("maybe", True) is True
    assert to_bool("maybe", False) is False


def test_sample_points_keeps_both_endpoints():
    data = list(range(100))
    sampled = sample_points(data, 10)
    assert len(sampled) == 10
    assert sampled[0] == 0
    assert sampled[-1] == 99
    assert sample_points([1, 2, 3], 10) == [1, 2, 3]
    assert sample_points([1, 2, 3], 0) == []


# ---------------------------------------------------------------------------
# Factor jobs
# ---------------------------------------------------------------------------


def test_factor_job_materialize_omits_forbidden_fields(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)
    seen = {}

    class Ctx(FakeCtx):
        async def fetch(self, *args, **kwargs):
            seen["path"] = args[2]
            seen["body"] = kwargs.get("json_body")
            return {"job_id": "job_demo", "status": "queued"}

    result = asyncio.run(
        factor.qm_factor_job_submit(
            Ctx(), {"kind": "materialize", "factor_id": "factor_1"}
        )
    )
    # FactorMaterializeRequest forbids extra fields and has no data_source.
    assert "data_source" not in seen["body"]
    assert "kind" not in seen["body"]
    assert seen["path"].endswith("/factor-jobs/materialize")
    assert result["task_id"] == "task_fj_job_demo"


def test_factor_job_rejects_unknown_kind():
    with pytest.raises(McpError) as exc:
        asyncio.run(
            factor.qm_factor_job_submit(FakeCtx(), {"kind": "nope", "factor_id": "f"})
        )
    assert exc.value.code == "INVALID_ARGUMENT"


# ---------------------------------------------------------------------------
# Task cancel semantics
# ---------------------------------------------------------------------------


def test_cancel_terminal_task_is_not_reported_as_cancelled(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)

    class Ctx(FakeCtx):
        async def fetch(self, *args, **kwargs):
            if kwargs.get("method") == "POST":
                raise AssertionError("cancel must not be sent for a terminal task")
            return {"status": "completed"}

    result = asyncio.run(tasks.qm_task_cancel(Ctx(), {"task_id": "task_bt_done_1"}))
    assert result["cancelled"] is False
    assert result["status"] == "succeeded"
    assert "终态" in result["reason"]


def test_cancel_running_task_reports_request_accepted(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)

    class Ctx(FakeCtx):
        async def fetch(self, *args, **kwargs):
            if kwargs.get("method") == "POST":
                return {"message": "ok"}
            return {"status": "running"}

    result = asyncio.run(tasks.qm_task_cancel(Ctx(), {"task_id": "task_bt_run_1"}))
    assert result["cancelled"] is True
    assert result["status"] == "running"
    assert "已受理" in result["note"]


def test_cancel_non_cancellable_task_reports_real_status(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)

    class Ctx(FakeCtx):
        async def fetch(self, *args, **kwargs):
            return {"status": "completed"}

    result = asyncio.run(tasks.qm_task_cancel(Ctx(), {"task_id": "task_ib_batch_1"}))
    assert result["cancelled"] is False
    # Previously hard-coded to "running" even for a finished batch.
    assert result["status"] == "succeeded"


def test_task_status_rejects_foreign_owner(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)
    now = time.time()
    task_store.save(
        {
            "task_id": "task_tr_foreign",
            "kind": "model_training",
            "owner": "default:somebody_else",
            "tenant_id": "default",
            "user_id": "somebody_else",
            "upstream_id": "train_foreign",
            "tool": "qm_train_model",
            "status": "running",
            "raw_status": "running",
            "created_at": now,
            "updated_at": now,
        }
    )
    with pytest.raises(McpError) as exc:
        asyncio.run(tasks.qm_task_status(FakeCtx(), {"task_id": "task_tr_foreign"}))
    assert exc.value.code == "TASK_NOT_FOUND"


# ---------------------------------------------------------------------------
# Task list / concurrency accounting
# ---------------------------------------------------------------------------


def _save_task(owner, task_id, kind, status, created_at):
    task_store.save(
        {
            "task_id": task_id,
            "kind": kind,
            "owner": owner,
            "tenant_id": "default",
            "user_id": owner.split(":", 1)[-1],
            "upstream_id": task_id.rsplit("_", 1)[-1],
            "tool": "test",
            "status": status,
            "raw_status": status,
            "created_at": created_at,
            "updated_at": created_at,
        }
    )


def test_task_list_filters_inside_the_scan(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)
    owner = "default:u1"
    base = time.time()
    _save_task(owner, "task_bt_list_1", "qlib_backtest", "pending", base + 1)
    _save_task(owner, "task_bt_list_2", "qlib_backtest", "pending", base + 2)
    _save_task(owner, "task_tr_list_3", "model_training", "pending", base + 3)

    result = asyncio.run(
        tasks.qm_task_list(FakeCtx(), {"kind": "model_training", "limit": 1})
    )
    # Filtering after a single page would have returned 0 rows here.
    assert [item["kind"] for item in result["items"]] == ["model_training"]


def test_active_count_ignores_stale_pending(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)
    owner = "default:quota_user"
    now = time.time()
    _save_task(owner, "task_tr_stale", "model_training", "pending", now - 7200)
    _save_task(owner, "task_tr_fresh", "model_training", "pending", now)
    assert task_store.active_count(owner) == 1


# ---------------------------------------------------------------------------
# Inference
# ---------------------------------------------------------------------------


def test_inference_signals_normalizes_symbol(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)
    seen = {}

    class Ctx(FakeCtx):
        async def fetch(self, *args, **kwargs):
            seen["path"] = args[2]
            return {"items": []}

    asyncio.run(inference.qm_inference_signals(Ctx(), {"symbol": "SH600036"}))
    assert seen["path"].endswith("/stock/600036.SH/history")


def test_inference_batch_defaults_anchor_date(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)
    seen = {}

    class Ctx(FakeCtx):
        async def fetch(self, *args, **kwargs):
            seen["body"] = kwargs.get("json_body")
            return {"batch_id": "batch_demo"}

    ctx = Ctx()
    asyncio.run(inference.qm_run_inference(ctx, {"model_id": "model_1"}))
    # The upstream rejects lookback without an anchor date; the tool supplies today.
    assert seen["body"]["mode"] == "lookback"
    assert seen["body"]["anchor_date"]
    assert any("anchor_date" in note for note in ctx.warnings)


def test_inference_range_mode_requires_date_span(monkeypatch):
    monkeypatch.setattr(task_store, "client", lambda: None)
    with pytest.raises(McpError) as exc:
        asyncio.run(
            inference.qm_run_inference(
                FakeCtx(), {"model_id": "m1", "batch_mode": "range"}
            )
        )
    assert exc.value.code == "INVALID_ARGUMENT"


# ---------------------------------------------------------------------------
# Backtest report shaping
# ---------------------------------------------------------------------------


def test_backtest_report_honours_equity_curve_points():
    report = {
        "metrics": {"annual_return": 0.15},
        "equity_curve": [{"date": index} for index in range(20)],
        "drawdown_curve": [{"date": index} for index in range(20)],
    }
    result = asyncio.run(
        backtest.qm_backtest_report(
            FakeCtx(response=report),
            {"backtest_id": "bt_demo", "equity_curve_points": 5},
        )
    )
    assert len(result["report"]["equity_curve"]) == 5
    assert len(result["report"]["drawdown_curve"]) == 5
    assert result[TOOL_META_KEY]["truncated"] is True


def test_backtest_report_can_drop_curves():
    report = {"equity_curve": [{"date": index} for index in range(5)]}
    result = asyncio.run(
        backtest.qm_backtest_report(
            FakeCtx(response=report),
            {"backtest_id": "bt_demo", "equity_curve_points": 0},
        )
    )
    assert "equity_curve" not in result["report"]


def test_backtest_report_accepts_stringly_typed_boolean():
    seen = {}

    class Ctx(FakeCtx):
        async def fetch(self, *args, **kwargs):
            seen["params"] = kwargs.get("params")
            return {}

    asyncio.run(
        backtest.qm_backtest_report(
            Ctx(), {"backtest_id": "bt_demo", "include_trades": "false"}
        )
    )
    assert seen["params"] == {"exclude_trades": True}
