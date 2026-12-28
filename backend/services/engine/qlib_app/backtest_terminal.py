"""Settle Qlib backtests whose worker died before a terminal write.

A SIGKILL'd ForkPoolWorker never reaches the task body that calls
``finish_long_task``. Celery redelivers, ``begin_execution`` sees the lease is
already failed, and ``Ignore`` used to drop that delivery. The running upsert
can also clear ``qlib_backtest_runs.task_id``, so a join on ``task_id`` cannot
repair the row. Async submit uses ``backtest_id`` as the Celery task id and as
the billing task id, so that id remains the durable key.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from backend.shared.owner_key import owner_key_component
from backend.shared.utils import normalize_user_id

logger = logging.getLogger(__name__)

BACKTEST_TASK_NAME = "qlib_app.tasks.run_backtest_async"
FAILED_MESSAGE = "回测进程异常退出，任务已终止并释放额度"
CANCELLED_MESSAGE = "回测已取消，额度已释放"
_STATUS_TTL_SECONDS = 3600

_REPAIR_SQL = """
UPDATE qlib_backtest_runs AS business
SET status = lease.state,
    completed_at = COALESCE(business.completed_at, NOW()),
    task_id = COALESCE(NULLIF(btrim(business.task_id), ''), lease.task_id),
    result_json = CASE
      WHEN business.result_json IS NULL THEN jsonb_build_object(
        'error_message',
        CASE
          WHEN lease.state = 'cancelled' THEN :cancelled_message
          ELSE :failed_message
        END,
        'status', lease.state
      )
      ELSE business.result_json
    END
FROM resource_task_leases AS lease
WHERE lease.pool = :pool
  AND lease.tenant_id = business.tenant_id
  AND lease.user_id = business.user_id
  AND lease.state IN ('failed', 'cancelled')
  AND business.status NOT IN ('completed', 'failed', 'cancelled')
  AND (
    lease.task_id = business.task_id
    OR (
      (business.task_id IS NULL OR btrim(business.task_id) = '')
      AND lease.task_id = business.backtest_id
    )
  )
RETURNING business.backtest_id, business.task_id, business.tenant_id,
          business.user_id, business.status
"""

_MARK_SQL = """
UPDATE qlib_backtest_runs AS business
SET status = :status,
    completed_at = COALESCE(business.completed_at, NOW()),
    task_id = COALESCE(NULLIF(btrim(business.task_id), ''), :task_id),
    result_json = CASE
      WHEN business.result_json IS NULL THEN jsonb_build_object(
        'error_message', :message,
        'status', :status
      )
      ELSE business.result_json
    END
WHERE business.status NOT IN ('completed', 'failed', 'cancelled')
  AND business.tenant_id = :tenant_id
  AND (
    business.user_id = :user_id
    OR business.user_id = :normalized_user_id
  )
  AND (
    business.task_id = :task_id
    OR (
      (business.task_id IS NULL OR btrim(business.task_id) = '')
      AND business.backtest_id = :task_id
    )
  )
RETURNING business.backtest_id, business.task_id, business.tenant_id,
          business.user_id, business.status
"""

_SELECT_TERMINAL_SQL = """
SELECT business.backtest_id,
       COALESCE(NULLIF(btrim(business.task_id), ''), :task_id) AS task_id,
       business.tenant_id,
       business.user_id,
       business.status
FROM qlib_backtest_runs AS business
WHERE business.status IN ('failed', 'cancelled')
  AND business.tenant_id = :tenant_id
  AND (
    business.user_id = :user_id
    OR business.user_id = :normalized_user_id
  )
  AND (
    business.task_id = :task_id
    OR (
      (business.task_id IS NULL OR btrim(business.task_id) = '')
      AND business.backtest_id = :task_id
    )
  )
"""


def backtest_status_redis_key(tenant_id: str, user_id: str, backtest_id: str) -> str:
    """Owner-scoped live status key written by backtest progress updates."""
    scoped = ":".join(
        owner_key_component(str(value))
        for value in (tenant_id, normalize_user_id(user_id), backtest_id)
    )
    return f"qlib:backtest:status:{scoped}"


def repair_qlib_backtest_terminals(session, pool: str) -> list[dict[str, Any]]:
    """Flip non-terminal backtests whose lease is already failed or cancelled.

    Matches ``task_id`` when it is still present, and ``backtest_id`` when the
    running upsert stored NULL. Does not rewrite an existing result payload.
    """
    result = session.execute(
        text(_REPAIR_SQL),
        {
            "pool": pool,
            "failed_message": FAILED_MESSAGE,
            "cancelled_message": CANCELLED_MESSAGE,
        },
    )
    return _rows_from(result)


def settle_lost_backtest(
    task_id: str,
    tenant_id: str,
    user_id: str,
    lease_state: str,
) -> list[dict[str, Any]]:
    """Mark one lost backtest terminal, refresh Redis, and release its hold.

    No-op unless ``lease_state`` is failed or cancelled and an owned backtest
    row matches. Already-terminal rows are left as they are, but their billing
    hold is still released so a partial repair cannot keep credits reserved.
    """
    status = str(lease_state or "").strip()
    if status not in {"failed", "cancelled"}:
        return []
    params = _owner_params(task_id, tenant_id, user_id)
    if params is None:
        return []
    params["status"] = status
    params["message"] = _message_for(status)
    try:
        from backend.services.engine.qlib_app.resource_budget import get_budget

        budget = get_budget()
        with budget.store.session_factory() as session, session.begin():
            updated = _rows_from(session.execute(text(_MARK_SQL), params))
            if updated:
                rows = updated
            else:
                rows = _rows_from(session.execute(text(_SELECT_TERMINAL_SQL), params))
    except Exception:
        logger.warning("Lost backtest row update failed for %s", task_id, exc_info=True)
        return []
    if not rows:
        return []
    release_repaired_backtests(rows, caller_user=params["user_id"])
    return rows


def settle_worker_lost_backtest(
    task_name: str | None,
    exc: BaseException | None,
    task_id: str,
    args,
    kwargs,
) -> list[dict[str, Any]]:
    """Settle a Qlib backtest after Celery reports WorkerLost."""
    if task_name != BACKTEST_TASK_NAME or not _is_worker_lost(exc):
        return []
    tenant_id, user_id = _owner_from_backtest_args(args, kwargs)
    if not tenant_id or not user_id:
        logger.warning("WorkerLost backtest %s is missing an owner", task_id)
        return []
    state = _lookup_lease_state(task_id, tenant_id, user_id)
    if state == "completed":
        return []
    terminal = "cancelled" if state == "cancelled" else "failed"
    return settle_lost_backtest(task_id, tenant_id, user_id, terminal)


def release_repaired_backtests(
    rows: list[dict[str, Any]],
    *,
    caller_user: str | None = None,
) -> None:
    """Publish terminal status and release billing after the row commit."""
    for row in rows:
        try:
            _publish_terminal_status(row)
        except Exception:
            logger.warning(
                "Backtest status publish failed for %s",
                row.get("backtest_id"),
                exc_info=True,
            )
        try:
            _release_billing(row, caller_user=caller_user)
        except Exception:
            logger.warning(
                "Backtest billing release failed for %s",
                row.get("task_id") or row.get("backtest_id"),
                exc_info=True,
            )
        try:
            _invalidate_history_cache(row)
        except Exception:
            logger.warning(
                "Backtest history cache clear failed for %s",
                row.get("backtest_id"),
                exc_info=True,
            )


def _publish_terminal_status(row: dict[str, Any]) -> None:
    backtest_id = str(row.get("backtest_id") or "").strip()
    tenant_id = str(row.get("tenant_id") or "").strip()
    user_id = str(row.get("user_id") or "").strip()
    status = str(row.get("status") or "").strip()
    if not backtest_id or not tenant_id or not user_id or not status:
        return
    message = _message_for(status)
    payload = {
        "backtest_id": backtest_id,
        "user_id": normalize_user_id(user_id),
        "tenant_id": tenant_id,
        "status": status,
        "progress": 1.0,
        "message": message,
        "error_message": message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    encoded = json.dumps(payload, ensure_ascii=False)
    scoped_key = backtest_status_redis_key(tenant_id, user_id, backtest_id)
    client = _redis_client()
    client.set(scoped_key, encoded.encode("utf-8"), ex=_STATUS_TTL_SECONDS)
    # recording_strategy writes this unscoped key for the same backtest while
    # the run is in progress. Overwrite it so that copy does not stay running.
    client.set(
        f"qlib:backtest:status:{backtest_id}",
        encoded.encode("utf-8"),
        ex=_STATUS_TTL_SECONDS,
    )
    client.publish(f"qlib:backtest:progress:{scoped_key}", encoded)


def _release_billing(row: dict[str, Any], *, caller_user: str | None) -> None:
    """OSS 版无计费与计算任务中心模块，跳过计费释放。"""
    _ = (row, caller_user)
    return None


def _invalidate_history_cache(row: dict[str, Any]) -> None:
    tenant_id = str(row.get("tenant_id") or "").strip()
    user_id = str(row.get("user_id") or "").strip()
    if not tenant_id or not user_id:
        return
    from backend.services.engine.qlib_app.cache_manager import get_cache_manager

    history_key = ":".join(
        owner_key_component(value) for value in (tenant_id, normalize_user_id(user_id))
    )
    get_cache_manager().invalidate_user_history(history_key)


def _redis_client():
    from backend.shared.redis_sentinel_client import get_redis_sentinel_client

    return get_redis_sentinel_client()


def _owner_params(task_id: str, tenant_id: str, user_id: str) -> dict[str, str] | None:
    task = str(task_id or "").strip()
    tenant = str(tenant_id or "").strip()
    user = str(user_id or "").strip()
    if not task or not tenant or not user:
        return None
    return {
        "task_id": task,
        "tenant_id": tenant,
        "user_id": user,
        "normalized_user_id": normalize_user_id(user),
    }


def _user_candidates(row: dict[str, Any], caller_user: str | None) -> list[str]:
    values: list[str] = []
    for item in (caller_user, row.get("user_id")):
        text_id = str(item or "").strip()
        if not text_id:
            continue
        if text_id not in values:
            values.append(text_id)
        normalized = normalize_user_id(text_id)
        if normalized and normalized not in values:
            values.append(normalized)
    return values


def _message_for(status: str) -> str:
    if status == "cancelled":
        return CANCELLED_MESSAGE
    return FAILED_MESSAGE


def _rows_from(result) -> list[dict[str, Any]]:
    mappings = getattr(result, "mappings", None)
    if not callable(mappings):
        return []
    mapped = mappings()
    all_rows = getattr(mapped, "all", None)
    if not callable(all_rows):
        return []
    return [dict(row) for row in all_rows()]


def _owner_from_backtest_args(args, kwargs) -> tuple[str, str]:
    payload = None
    if args and isinstance(args[0], dict):
        payload = args[0]
    elif isinstance(kwargs, dict) and isinstance(kwargs.get("request_dict"), dict):
        payload = kwargs["request_dict"]
    if not isinstance(payload, dict):
        return "", ""
    return (
        str(payload.get("tenant_id") or "").strip(),
        str(payload.get("user_id") or "").strip(),
    )


def _lookup_lease_state(task_id: str, tenant_id: str, user_id: str) -> str | None:
    try:
        from backend.services.engine.qlib_app.resource_budget import get_budget

        budget = get_budget()
        return budget.store.task_state(budget.pool, task_id, tenant_id, user_id)
    except Exception:
        logger.warning(
            "Lease lookup failed for lost backtest %s", task_id, exc_info=True
        )
        return None


def _is_worker_lost(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if "workerlost" in type(exc).__name__.lower().replace("_", ""):
        return True
    return "worker exited prematurely" in str(exc).lower()
