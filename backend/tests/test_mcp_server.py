"""MCP 传输层与任务映射的轻量单元测试。"""

from fastapi.testclient import TestClient

from backend.services.mcp import server
from backend.services.mcp.auth import Identity
from backend.services.mcp.task import build_task_id, normalize_state, parse_task_id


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
