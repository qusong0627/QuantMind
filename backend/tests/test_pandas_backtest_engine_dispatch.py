"""Tests for Pandas backtest engine dispatch, Docker socket guard, and failure diagnostics."""

from __future__ import annotations

import base64
import importlib.util
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _ensure_passlib_stub() -> None:
    if "passlib" in sys.modules:
        return
    if importlib.util.find_spec("passlib") is None:
        passlib_mod = types.ModuleType("passlib")
        ctx_mod = types.ModuleType("passlib.context")

        class _DummyCryptContext:
            def __init__(self, *args, **kwargs):
                pass

            def hash(self, secret: str) -> str:
                return secret

            def verify(self, secret: str, hashed: str) -> bool:
                return secret == hashed

        ctx_mod.CryptContext = _DummyCryptContext  # type: ignore[attr-defined]
        passlib_mod.context = ctx_mod  # type: ignore[attr-defined]
        sys.modules["passlib"] = passlib_mod
        sys.modules["passlib.context"] = ctx_mod


def test_require_docker_socket_raises_clear_cause(monkeypatch, tmp_path):
    from backend.services.engine.strategy_lab.runner import container_runner

    absent = tmp_path / "missing.sock"
    monkeypatch.setenv("DOCKER_HOST", f"unix://{absent}")
    with pytest.raises(RuntimeError) as exc:
        container_runner._require_docker_socket()
    msg = str(exc.value)
    assert str(absent) in msg
    assert "SERVICE_MODE" in msg


def test_require_docker_socket_passes_on_present_or_tcp(monkeypatch, tmp_path):
    from backend.services.engine.strategy_lab.runner import container_runner

    sock = tmp_path / "docker.sock"
    sock.write_bytes(b"")
    monkeypatch.setenv("DOCKER_HOST", f"unix://{sock}")
    container_runner._require_docker_socket()

    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:2376")
    container_runner._require_docker_socket()


def test_should_dispatch_pandas_to_engine(monkeypatch):
    _ensure_passlib_stub()
    from backend.services.engine.strategy_lab.runner import container_runner
    from backend.shared import pandas_backtest_dispatch as pd_disp

    monkeypatch.setenv("INTERNAL_CALL_SECRET", "sec-123")
    monkeypatch.delenv("ENGINE_SERVICE_URL", raising=False)
    monkeypatch.setattr(container_runner, "_has_docker_socket", lambda: False)

    monkeypatch.setenv("SERVICE_MODE", "engine")
    assert pd_disp.should_dispatch_pandas_to_engine() is False

    monkeypatch.delenv("SERVICE_MODE", raising=False)
    assert pd_disp.should_dispatch_pandas_to_engine() is True

    monkeypatch.setattr(container_runner, "_has_docker_socket", lambda: True)
    assert pd_disp.should_dispatch_pandas_to_engine() is False


def test_backtest_internal_endpoint_auth_isolation_and_roundtrip(monkeypatch):
    _ensure_passlib_stub()
    from backend.services.engine.routers import backtest_internal

    monkeypatch.setenv("INTERNAL_CALL_SECRET", "test-internal-secret")
    monkeypatch.setattr(
        backtest_internal,
        "get_authenticated_identity",
        lambda req: (
            req.headers.get("X-User-Id", ""),
            req.headers.get("X-Tenant-Id", "default"),
        ),
    )
    app = FastAPI()
    app.include_router(backtest_internal.router)

    def _fake_run_container(payload, timeout_sec, **kwargs):
        assert payload["tenant_id"] == "t1"
        assert payload["user_id"] == "u1"
        assert kwargs["lease"].tenant_id == "t1"
        assert kwargs["lease"].user_id == "u1"
        assert kwargs["lease"].token == "tok-1"
        assert kwargs["lease"].epoch == "ep-1"
        assert kwargs["budget"].pool == "backtest"
        assert hasattr(kwargs["budget"], "store")
        return 0, {"result.json": b'{"ok":true}'}, "sandbox log line"

    monkeypatch.setattr(backtest_internal, "run_container", _fake_run_container)
    monkeypatch.setattr(
        backtest_internal,
        "_resolve_real_budget",
        lambda pool: types.SimpleNamespace(pool=pool, store=object()),
    )

    with TestClient(app) as client:
        denied = client.post(
            "/api/v1/internal/backtest/pandas/jobs",
            json={"payload": {"run_id": "r1"}, "timeout_sec": 60},
        )
        assert denied.status_code == 403

        headers = {
            "X-Internal-Call": "test-internal-secret",
            "X-Tenant-Id": "t1",
            "X-User-Id": "u1",
        }
        submitted = client.post(
            "/api/v1/internal/backtest/pandas/jobs",
            headers=headers,
            json={
                "payload": {"run_id": "r1", "tenant_id": "spoof", "user_id": "spoof"},
                "timeout_sec": 60,
                "lease_task_id": "task-1",
                "lease_token": "tok-1",
                "lease_epoch": "ep-1",
                "lease_pool": "backtest",
            },
        )
        assert submitted.status_code == 202
        job_id = submitted.json()["job_id"]

        other_user = client.get(
            f"/api/v1/internal/backtest/pandas/jobs/{job_id}",
            headers={
                "X-Internal-Call": "test-internal-secret",
                "X-Tenant-Id": "t1",
                "X-User-Id": "u2",
            },
        )
        assert other_user.status_code == 403

        for _ in range(20):
            polled = client.get(
                f"/api/v1/internal/backtest/pandas/jobs/{job_id}",
                headers=headers,
            )
            assert polled.status_code == 200
            body = polled.json()
            if body["status"] == "completed":
                assert body["exit_code"] == 0
                assert base64.b64decode(body["outputs"]["result.json"]) == b'{"ok":true}'
                assert body["logs"] == "sandbox log line"
                break
        else:
            pytest.fail("backtest internal job did not complete in time")


def test_mcp_task_failure_stage_fallback():
    _ensure_passlib_stub()
    from backend.services.mcp.task import TaskAdapter, TaskRecord

    class _MemStore:
        def __init__(self):
            self.items = {}

        def load(self, task_id):
            return self.items.get(task_id)

        def save(self, record):
            self.items[record.task_id] = record

    adapter = TaskAdapter(store=_MemStore())
    record = TaskRecord(
        task_id="task_bt_test",
        kind="qlib_backtest",
        owner_hash="h",
        stage="running",
    )
    adapter.apply_status(record, {"status": "failed", "error": "boom"})
    assert record.status == "failed"
    assert record.failure_stage == "failed"
    assert record.error == "boom"
