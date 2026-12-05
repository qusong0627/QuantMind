"""MCP tool handler behavior with a fake upstream context."""

import asyncio
import time

import pytest

from backend.services.mcp.auth import Identity
from backend.services.mcp.errors import McpError
from backend.services.mcp.registry import TOOL_META_KEY
from backend.services.mcp.shaper import sample_points, to_bool, unwrap
from backend.services.mcp.task import task_store
from backend.services.mcp.tools import backtest, factor, inference, tasks, training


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
# Factor dictionary
# ---------------------------------------------------------------------------


def test_factor_dictionary_normalizes_filters_and_flags_truncation():
    seen = {}

    class Ctx(FakeCtx):
        async def fetch(self, source_id, *args, **kwargs):
            seen[source_id] = kwargs.get("params")
            return {
                "catalog_status": "published",
                "market": "CN",
                "source_dataset": "l1_factors",
                "total": 120,
                "returned": 2,
                "offset": 0,
                "categories": [],
                "factors": [{"key": "mom_ret_1d"}, {"key": "mom_ret_5d"}],
            }

    ctx = Ctx()
    result = asyncio.run(
        factor.qm_factor_dictionary(
            ctx,
            {
                "market": "CN",
                "category": " momentum ",
                "keyword": " ret ",
                "limit": 500,
                "offset": -3,
                "include_categories": "false",
            },
        )
    )
    params = seen["factor.dictionary"]
    assert params["limit"] == 200  # clamped to the contract ceiling
    assert params["offset"] == 0
    assert params["category"] == "momentum"
    assert params["keyword"] == "ret"
    assert params["include_categories"] is False
    assert result[TOOL_META_KEY]["truncated"] is True
    assert any("翻页" in note for note in ctx.warnings)


def test_factor_dictionary_falls_back_to_categories_when_unpublished():
    class Ctx(FakeCtx):
        async def fetch(self, source_id, *args, **kwargs):
            if source_id == "factor.dictionary":
                return {
                    "catalog_status": "unpublished",
                    "market": "CN",
                    "total": 0,
                    "returned": 0,
                    "offset": 0,
                    "factors": [],
                    "categories": [],
                }
            return {
                "categories": [
                    {
                        "id": "momentum",
                        "name": "动量",
                        "feature_count": 38,
                        "sample_features": [],
                    }
                ]
            }

    ctx = Ctx()
    result = asyncio.run(factor.qm_factor_dictionary(ctx, {"market": "CN"}))
    assert result["catalog_status"] == "categories_only"
    assert result["categories"][0]["id"] == "momentum"
    assert any("回退" in note for note in ctx.warnings)


def test_factor_dictionary_mode_categories_skips_catalog():
    class Ctx(FakeCtx):
        def __init__(self):
            super().__init__()
            self.sources = []

        async def fetch(self, source_id, *args, **kwargs):
            self.sources.append(source_id)
            return {"categories": []}

    ctx = Ctx()
    result = asyncio.run(factor.qm_factor_dictionary(ctx, {"mode": "categories"}))
    assert ctx.sources == ["factor.categories"]
    assert result["catalog_status"] == "categories_only"


def test_factor_dictionary_rejects_unknown_mode():
    with pytest.raises(McpError) as exc:
        asyncio.run(factor.qm_factor_dictionary(FakeCtx(), {"mode": "v5"}))
    assert exc.value.code == "INVALID_ARGUMENT"


# ---------------------------------------------------------------------------
# Training context pagination / attribution
# ---------------------------------------------------------------------------


def _catalog_fixture() -> dict:
    return {
        "feature_count": 3,
        "categories": [
            {
                "id": "momentum",
                "name": "动量",
                "order": 0,
                "feature_count": 2,
                "features": [
                    {
                        "key": "mom_ret_1d",
                        "feature_name": "1日收益",
                        "explanation": "当日收益",
                    },
                    {
                        "key": "mom_rsi_14",
                        "feature_name": "14日RSI",
                        "explanation": "超买超卖",
                    },
                ],
            },
            {
                "id": "volatility",
                "name": "波动率",
                "order": 1,
                "feature_count": 1,
                "features": [
                    {
                        "key": "vol_std_20",
                        "feature_name": "20日波动",
                        "explanation": "标准差",
                    }
                ],
            },
        ],
    }


def test_training_context_paginates_and_groups_catalog():
    class Ctx(FakeCtx):
        async def fetch(self, source_id, *args, **kwargs):
            if source_id == "feature_catalog":
                return _catalog_fixture()
            return {}

    ctx = Ctx()
    result = asyncio.run(training.qm_training_context(ctx, {"limit": 2}))

    catalog = result["feature_catalog"]
    assert catalog["total"] == 3
    assert catalog["returned"] == 2
    assert catalog["limit"] == 2
    assert [group["id"] for group in catalog["categories"]] == ["momentum"]
    assert result[TOOL_META_KEY]["truncated"] is True
    assert any("翻页" in note for note in ctx.warnings)


def test_training_context_filters_by_category_and_keyword():
    class Ctx(FakeCtx):
        async def fetch(self, source_id, *args, **kwargs):
            if source_id == "feature_catalog":
                return _catalog_fixture()
            return {}

    result = asyncio.run(
        training.qm_training_context(
            Ctx(), {"category": "波动率", "keyword": "std", "limit": 50}
        )
    )

    catalog = result["feature_catalog"]
    assert catalog["total"] == 1
    keys = [f["key"] for group in catalog["categories"] for f in group["features"]]
    assert keys == ["vol_std_20"]
    assert TOOL_META_KEY not in result


def test_training_context_reports_unpublished_catalog():
    class Ctx(FakeCtx):
        async def fetch(self, source_id, *args, **kwargs):
            if source_id == "feature_catalog":
                return {"catalog_status": "unpublished", "categories": [], "feature_count": 0}
            return {}

    ctx = Ctx()
    result = asyncio.run(training.qm_training_context(ctx, {}))
    assert result["feature_catalog"]["total"] == 0
    assert any("尚未发布" in note for note in ctx.warnings)


def test_model_attribution_returns_top_n_and_flags_truncation():
    items = [
        {
            "feature": f"f{i}",
            "mean_abs_shap": 1.0 - i * 0.1,
            "mean_shap": 0.01,
            "positive_ratio": 0.6,
            "rank": i + 1,
        }
        for i in range(5)
    ]

    class Ctx(FakeCtx):
        async def fetch(self, source_id, *args, **kwargs):
            if source_id == "model.detail":
                return {
                    "status": "completed",
                    "is_default": True,
                    "metadata_json": {
                        "market": "CN",
                        "model_type": "lightgbm",
                        "features": ["f0", "f1"],
                    },
                    "metrics_json": {"ic": 0.05},
                }
            if source_id == "model.shap":
                return {
                    "status": "completed",
                    "split": "valid",
                    "rows_requested": 30000,
                    "rows_used": 29000,
                    "file_exists": True,
                    "error": "",
                    "total": len(items),
                    "items": items,
                }
            return {}

    ctx = Ctx()
    result = asyncio.run(
        training.qm_model_attribution(ctx, {"model_id": "m1", "top_n": 2})
    )

    assert result["model"]["model_type"] == "lightgbm"
    assert result["model"]["metrics"] == {"ic": 0.05}
    assert result["shap"]["total"] == 5
    assert len(result["shap"]["items"]) == 2
    assert result[TOOL_META_KEY]["truncated"] is True
    assert any("前 2 个因子" in note for note in ctx.warnings)


def test_model_attribution_explains_missing_shap():
    class Ctx(FakeCtx):
        async def fetch(self, source_id, *args, **kwargs):
            if source_id == "model.detail":
                return {"status": "completed", "metadata_json": {}, "metrics_json": {}}
            if source_id == "model.shap":
                return {"status": "missing", "error": "shap_summary_not_found", "items": []}
            return {}

    ctx = Ctx()
    result = asyncio.run(training.qm_model_attribution(ctx, {"model_id": "m1"}))
    assert result["shap"]["items"] == []
    assert any("SHAP 归因不可用" in note for note in ctx.warnings)


def test_model_attribution_requires_model_id():
    with pytest.raises(McpError) as exc:
        asyncio.run(training.qm_model_attribution(FakeCtx(), {}))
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
