import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.shared import storage_quota, storage_quota_ledger


@pytest.fixture
def oss_without_quota_database(monkeypatch):
    monkeypatch.delenv("APP_EDITION", raising=False)
    monkeypatch.setenv("USER_STORAGE_QUOTA_GB", "0")

    def unexpected_database(*args, **kwargs):
        pytest.fail("OSS storage must not access the quota ledger")

    monkeypatch.setattr(storage_quota_ledger, "_quota_session", unexpected_database)
    monkeypatch.setattr(storage_quota_ledger, "_local_quota_session", unexpected_database)


def test_oss_writes_artifacts_with_a_zero_quota_setting(
    tmp_path, oss_without_quota_database
):
    assert storage_quota.check_user_quota(tmp_path, "tenant", "user", 1) == 0
    path = storage_quota_ledger.write_quota_managed_local_file(
        root=tmp_path,
        tenant_id="tenant",
        user_id="user",
        relative_path="run/result.json",
        content=b"artifact",
    )
    assert path == tmp_path / "tenant" / "user" / "run" / "result.json"
    assert path.read_bytes() == b"artifact"

    with pytest.raises(storage_quota_ledger.StorageQuotaUnavailable):
        storage_quota_ledger.write_quota_managed_local_file(
            root=tmp_path,
            tenant_id="tenant",
            user_id="user",
            relative_path="../outside.json",
            content=b"rejected",
        )


@pytest.mark.asyncio
async def test_oss_backtest_persists_results_without_quota_reconciliation(
    monkeypatch, tmp_path, oss_without_quota_database
):
    from backend.services.engine.qlib_app.services import backtest_persistence
    from backend.shared import database_manager_v2

    def unexpected_reconciliation(*args, **kwargs):
        pytest.fail("OSS reconciliation must not query PostgreSQL")

    monkeypatch.setattr(database_manager_v2, "get_session", unexpected_reconciliation)
    await storage_quota_ledger.reconcile_local_storage(tmp_path)

    # The result transaction still takes its normal advisory lock.
    execute = AsyncMock()

    @asynccontextmanager
    async def result_transaction():
        yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(backtest_persistence, "get_session", result_transaction)
    monkeypatch.setenv("APP_EDITION", "oss")
    monkeypatch.setenv("QLIB_BACKTEST_RESULT_DIR", str(tmp_path))
    monkeypatch.setenv("QLIB_BACKTEST_COS_BACKUP_ENABLED", "false")
    persistence = backtest_persistence.BacktestPersistence()

    for value in (1, 2):
        result = await persistence._write_local_result(
            "run", "user", "tenant", {"value": value}
        )
        assert Path(result) == tmp_path / "tenant" / "user" / "run.json"
        assert json.loads(Path(result).read_bytes()) == {"value": value}
    assert execute.await_count == 2
    for call in execute.await_args_list:
        assert "pg_advisory_xact_lock" in str(call.args[0])


def test_metered_editions_still_enforce_storage_quota(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_EDITION", "enterprise")
    with pytest.raises(storage_quota.StorageQuotaExceeded):
        storage_quota.check_user_quota(tmp_path, "tenant", "user", 1, quota_gb=0)
