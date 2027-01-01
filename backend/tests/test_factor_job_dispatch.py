from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, create_autospec

import pytest
from fastapi import HTTPException

from backend.services.engine.alpha_agent import (
    artifact_cleanup,
    doc_organizer,
    doc_parser,
    factor_job_executor,
    factor_job_internal,
    factor_recovery,
    launcher,
    owner_purge,
    pool_research,
)
from backend.shared.owner_scope import OwnerScope


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["backtest", "validate"])
async def test_backtest_and_validation_dispatch_single_and_batch(monkeypatch, kind):
    def execute_factor(request, **_):
        return {"factor_id": request["factor_id"]}

    single = create_autospec(
        factor_job_executor.execute_factor_backtest, side_effect=execute_factor
    )
    monkeypatch.setattr(factor_job_executor, "execute_factor_backtest", single)
    owner = OwnerScope("default", "1")
    options = {
        "kind": kind,
        "job_id": "job",
        "owner": owner,
        "generation": 1,
        "budget": object(),
        "lease": object(),
        "lifecycle": {},
        "progress": Mock(),
    }
    assert await factor_job_internal._execute_by_kind(
        req_snapshot={"factor_id": "a"}, **options
    ) == {"factor_id": "a"}

    snapshot = {
        "batch_id": "0" * 32,
        "factor_ids": ["b", "a"],
        "factor_items": [{"factor_id": "b"}, {"factor_id": "a"}],
    }
    outcome = await factor_job_internal._execute_by_kind(
        req_snapshot=snapshot, **options
    )
    assert outcome["results"] == [{"factor_id": "b"}, {"factor_id": "a"}]
    assert [call.args[0]["factor_id"] for call in single.call_args_list] == [
        "a",
        "b",
        "a",
    ]
    assert all(
        call.kwargs["lease"] is options["lease"] for call in single.call_args_list
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "module", "name"),
    [
        ("materialize", factor_job_executor, "execute_factor_materialization"),
        ("compose", factor_job_executor, "execute_factor_combo"),
        ("recovery", factor_recovery, "execute_recovery"),
        ("pool_research", pool_research, "execute_pool_research"),
        ("cleanup", artifact_cleanup, "execute_cleanup"),
        ("purge", owner_purge, "execute_owner_purge"),
        ("purge_task", owner_purge, "execute_owner_purge"),
        ("doc_parse", doc_parser, "execute_document_parse"),
        ("doc_organize", doc_organizer, "execute_document_organization"),
    ],
)
async def test_queued_factor_job_kinds_match_executor_signatures(
    monkeypatch, tmp_path, kind, module, name
):
    executor = create_autospec(getattr(module, name), return_value={"dispatched": kind})
    monkeypatch.setattr(module, name, executor)
    monkeypatch.setattr(
        launcher, "get_launcher", lambda: SimpleNamespace(_log_dir=tmp_path)
    )
    owner = OwnerScope("default", "1")
    lease = object()
    result = await factor_job_internal._execute_by_kind(
        kind=kind,
        job_id="job",
        req_snapshot={},
        owner=owner,
        generation=2,
        budget=object(),
        lease=lease,
        lifecycle={},
        progress=Mock(),
    )
    assert result == {"dispatched": kind}
    executor.assert_called_once()
    kwargs = executor.call_args.kwargs
    if kind in {"recovery", "pool_research"}:
        assert kwargs["lease"] is lease
    if kind in {"recovery", "pool_research", "cleanup", "purge", "purge_task"}:
        assert kwargs["owner"] is owner
        assert kwargs["generation"] == 2
    if kind == "cleanup":
        assert kwargs["root"] == tmp_path


@pytest.mark.asyncio
async def test_internal_dispatch_passes_the_claimed_lease_and_handles_redelivery(
    monkeypatch,
):
    job = {"status": "running", "kind": "recovery", "execution_generation": 2}
    jobs = SimpleNamespace(
        get=AsyncMock(return_value=job), finish=AsyncMock(return_value=True)
    )
    lease = object()
    store = SimpleNamespace(
        get_lease=Mock(return_value=lease),
        claim_engine_execution=Mock(side_effect=["claimed", "existing_same"]),
        mark_engine_request_finished=Mock(),
    )
    execute = AsyncMock(return_value={"results": []})
    monkeypatch.setattr(factor_job_internal, "_jobs", jobs)
    monkeypatch.setattr(factor_job_internal, "_execute_by_kind", execute)
    monkeypatch.setattr(
        factor_job_internal, "get_budget", lambda: SimpleNamespace(store=store)
    )
    monkeypatch.setattr(
        factor_job_internal, "get_internal_call_secret", lambda: "test-only"
    )
    monkeypatch.setattr(factor_job_internal, "capture_process", lambda: {"pid": 1})
    request = SimpleNamespace(
        headers={
            "X-Internal-Call": "test-only",
            "X-Tenant-Id": "default",
            "X-User-Id": "1",
        }
    )
    payload = factor_job_internal.InternalRunFactorJobRequest(
        job_id="job", execution_generation=2, dispatch_token="delivery"
    )

    assert (await factor_job_internal.run_claimed_factor_job(payload, request))[
        "status"
    ] == "completed"
    assert (await factor_job_internal.run_claimed_factor_job(payload, request))[
        "status"
    ] == "running"
    execute.assert_awaited_once()
    assert execute.call_args.kwargs["lease"] is lease
    assert store.get_lease.call_args.kwargs["expected_dispatch_token"] == "delivery"
    jobs.finish.assert_awaited_once()


@pytest.mark.asyncio
async def test_unavailable_oss_document_parser_does_not_enqueue(monkeypatch):
    from backend.services.engine.alpha_agent import factor_job_api

    jobs = SimpleNamespace(create=AsyncMock())
    docs = SimpleNamespace(get_doc=AsyncMock(return_value={"status": "uploaded"}))
    monkeypatch.setattr(factor_job_api, "_jobs", jobs)
    monkeypatch.setattr(factor_job_api, "_docs", docs)
    monkeypatch.setattr(factor_job_api, "_owner", lambda _request: ("default", "1"))
    request = SimpleNamespace(headers={"Idempotency-Key": "parse-request"})
    with pytest.raises(HTTPException) as exc:
        await factor_job_api.submit_document_parse("doc", request)
    assert exc.value.status_code == 503
    assert exc.value.detail == doc_parser.DOCUMENT_PARSE_DISABLED_REASON
    jobs.create.assert_not_awaited()
