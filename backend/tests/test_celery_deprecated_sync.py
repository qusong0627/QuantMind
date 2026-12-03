"""废弃同步任务不得假绿灯（2026-12-03）。

``sync_stock_daily_latest_task`` 已不再同步任何数据，却恒返回
``success: True``；按 success 判绿的调度/体检会看到「同步成功」。
契约：返回 ``status="deprecated"`` 且**不含 success**。
"""

from __future__ import annotations

import pytest


def test_deprecated_sync_task_does_not_claim_success():
    pytest.importorskip("celery")

    from backend.services.engine.tasks.celery_tasks import (
        sync_stock_daily_latest_task,
    )

    result = sync_stock_daily_latest_task()

    assert result["status"] == "deprecated"
    assert result["deprecated"] is True
    assert "success" not in result
