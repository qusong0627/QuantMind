"""MCP 传输层与任务映射的轻量单元测试。"""

import logging

from fastapi.testclient import TestClient

from backend.services.mcp import server
from backend.services.mcp.auth import Identity
from backend.services.mcp.errors import McpError
from backend.services.mcp.registry import ToolSpec, build_input_schema, registry
from backend.services.mcp.task import (
    build_task_id,
    normalize_state,
    parse_task_id,
    task_store,
)

_CALLS = {"timeout": 0, "ok": 0, "invalid": 0}


async def _timeout_handler(ctx, args):
    _CALLS["timeout"] += 1
    raise McpError("UPSTREAM_TIMEOUT", "上游超时")


async def _ok_handler(ctx, args):
    _CALLS["ok"] += 1
    return {"task_id": "task_bt_server_1", "kind": "qlib_backtest", "status": "pending"}


async def _invalid_handler(ctx, args):
    _CALLS["invalid"] += 1
    raise McpError("INVALID_ARGUMENT", "参数不对")


def _ensure_fake_tools():
    for name, handler in (
        ("qm_test_submit_timeout", _timeout_handler),
        ("qm_test_submit_ok", _ok_handler),
        ("qm_test_submit_invalid", _invalid_handler),
    ):
        if registry.get(name) is None:
            registry.register(
                ToolSpec(
                    name=name,
                    description="test only",
                    input_schema=build_input_schema({}),
                    scopes=["task.run"],
                    annotations={"readOnlyHint": False},
                    handler=handler,
                    task_type=True,
                )
            )


def _fake_identity(scopes, user_id="u1", tenant_id="default"):
    async def _resolve(_request):
        return Identity(
            access_key="qm_test_ak",
            user_id=user_id,
            tenant_id=tenant_id,
            scopes=scopes,
        )

    return _resolve


def _rpc(client: TestClient, method: str, params=None, req_id=1):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
    )


def test_initialize_and_health():
    client = TestClient(server.app)
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["tools"] >= 15

    response = _rpc(client, "initialize")
    assert response.status_code == 200
    body = response.json()["result"]
    assert body["protocolVersion"] == server.PROTOCOL_VERSION
    assert "tools" in body["capabilities"]


def test_tools_list_filters_by_scope(monkeypatch):
    client = TestClient(server.app)
    monkeypatch.setattr(server, "_resolve_identity", _fake_identity(["quant.read"]))
    response = _rpc(client, "tools/list")
    assert response.status_code == 200
    names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert "qm_model_registry" in names
    assert "qm_train_model" not in names
    assert "qm_task_status" not in names


def test_tools_list_includes_task_tools_with_task_scope(monkeypatch):
    client = TestClient(server.app)
    monkeypatch.setattr(
        server, "_resolve_identity", _fake_identity(["quant.read", "task.run"])
    )
    response = _rpc(client, "tools/list")
    names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert "qm_train_model" in names
    assert "qm_task_status" in names


def test_whoami_tool(monkeypatch):
    client = TestClient(server.app)
    monkeypatch.setattr(
        server, "_resolve_identity", _fake_identity(["quant.read", "task.run"])
    )
    monkeypatch.setattr(
        server.rate_limiter, "consume", lambda *args, **kwargs: (True, 0)
    )
    response = _rpc(
        client,
        "tools/call",
        {"name": "qm_whoami", "arguments": {}},
    )
    assert response.status_code == 200
    payload = response.json()["result"]["structuredContent"]
    assert payload["ok"] is True
    assert payload["data"]["user_id"] == "u1"
    assert payload["data"]["scopes"] == ["quant.read", "task.run"]


def test_task_id_roundtrip():
    task_id = build_task_id("model_training", "train_20261203_abcd")
    parsed = parse_task_id(task_id)
    assert parsed is not None
    spec, upstream_id = parsed
    assert spec.kind == "model_training"
    assert upstream_id == "train_20261203_abcd"


def test_status_normalization():
    assert normalize_state("provisioning") == "running"
    assert normalize_state("waiting_callback") == "running"
    assert normalize_state("stopped") == "cancelled"
    assert normalize_state("partial") == "succeeded"
    assert normalize_state("not_found") == "not_found"
    assert normalize_state("unknown_value") == "running"


def _prepare(monkeypatch):
    _ensure_fake_tools()
    monkeypatch.setattr(
        server, "_resolve_identity", _fake_identity(["quant.read", "task.run"])
    )
    monkeypatch.setattr(
        server.rate_limiter, "consume", lambda *args, **kwargs: (True, 0)
    )
    monkeypatch.setattr(task_store, "client", lambda: None)
    monkeypatch.setattr(server.config, "max_task_concurrency", 10_000)
    return TestClient(server.app)


def _call(client, name, arguments):
    return _rpc(client, "tools/call", {"name": name, "arguments": arguments})


def test_receipt_action_matrix():
    assert server._receipt_action(False, None) == "finish"
    assert server._receipt_action(True, "UPSTREAM_TIMEOUT") == "keep"
    assert server._receipt_action(True, "UPSTREAM_UNAVAILABLE") == "keep"
    assert server._receipt_action(True, "INTERNAL_ERROR") == "keep"
    assert server._receipt_action(True, "INVALID_ARGUMENT") == "drop"
    assert server._receipt_action(True, "CONCURRENCY_LIMITED") == "drop"


def test_unknown_submit_outcome_blocks_duplicate_submission(monkeypatch):
    client = _prepare(monkeypatch)
    _CALLS["timeout"] = 0
    arguments = {"idempotency_key": "unknown-outcome-key"}

    first = _call(client, "qm_test_submit_timeout", arguments)
    assert (
        first.json()["result"]["structuredContent"]["error"]["code"]
        == "UPSTREAM_TIMEOUT"
    )

    # A retry with the same key must not reach the handler again: the first
    # attempt may already have created a task upstream.
    second = _call(client, "qm_test_submit_timeout", arguments)
    assert second.json()["result"]["structuredContent"]["error"]["code"] == "CONFLICT"
    assert _CALLS["timeout"] == 1


def test_client_error_releases_receipt_for_retry(monkeypatch):
    client = _prepare(monkeypatch)
    _CALLS["invalid"] = 0
    arguments = {"idempotency_key": "invalid-args-key"}

    for _ in range(2):
        response = _call(client, "qm_test_submit_invalid", arguments)
        assert (
            response.json()["result"]["structuredContent"]["error"]["code"]
            == "INVALID_ARGUMENT"
        )
    # A provably not-submitted failure frees the key for a corrected retry.
    assert _CALLS["invalid"] == 2


def test_finished_receipt_is_replayed(monkeypatch):
    client = _prepare(monkeypatch)
    _CALLS["ok"] = 0
    arguments = {"idempotency_key": "replay-key-1"}

    first = _call(client, "qm_test_submit_ok", arguments)
    second = _call(client, "qm_test_submit_ok", arguments)

    first_payload = first.json()["result"]["structuredContent"]
    second_payload = second.json()["result"]["structuredContent"]
    assert first_payload["data"]["task_id"] == "task_bt_server_1"
    assert second_payload["data"] == first_payload["data"]
    assert _CALLS["ok"] == 1


def test_replayed_receipt_is_audited(monkeypatch, caplog):
    client = _prepare(monkeypatch)
    caplog.set_level(logging.INFO, logger="quantmind.mcp.audit")
    arguments = {"idempotency_key": "replay-audit-key"}

    _call(client, "qm_test_submit_ok", arguments)
    caplog.clear()
    _call(client, "qm_test_submit_ok", arguments)

    assert '"replayed":true' in caplog.text


def test_receipt_write_failure_preserves_task_id(monkeypatch):
    client = _prepare(monkeypatch)

    def _boom(reservation, envelope):
        raise McpError("UPSTREAM_UNAVAILABLE", "登记写入失败")

    monkeypatch.setattr(server.submission_store, "finish", _boom)
    payload = _call(
        client, "qm_test_submit_ok", {"idempotency_key": "finish-fails-key"}
    ).json()["result"]["structuredContent"]

    assert payload["ok"] is True
    assert payload["data"]["task_id"] == "task_bt_server_1"
    assert any("回执保存失败" in note for note in payload["meta"]["notes"])


def test_tools_list_respects_enabled_flag(monkeypatch):
    client = TestClient(server.app)
    monkeypatch.setattr(server, "_resolve_identity", _fake_identity(["quant.read"]))
    monkeypatch.setattr(server.config, "enabled", False)
    assert _rpc(client, "tools/list").status_code == 503


def test_oversized_request_is_rejected(monkeypatch):
    client = TestClient(server.app)
    monkeypatch.setattr(server.config, "max_request_bytes", 10)
    response = _rpc(client, "ping")
    assert response.status_code == 413
