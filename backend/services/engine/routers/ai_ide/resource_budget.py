"""Durable admission and execution budget for AI-IDE user-code containers."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import os
import time
from functools import cache

from backend.shared.resource_execution import (
    ExecutionCapacityFull,
    ResourceExecution,
)
from backend.shared.resource_lease import LeaseUnavailable, ResourceLeasePool
from backend.shared.resource_lease_store import DurableLeaseStore
from backend.shared.resource_lease import ExecutionLease

POOL = "user_code"
SIMULATION_POOL = "simulation"
logger = logging.getLogger(__name__)


def _limits(pool: str = POOL) -> tuple[int, int, int, int, int]:
    simulation = pool == SIMULATION_POOL
    prefix = "SIMULATION" if simulation else "AI_IDE"
    per_user = int(os.getenv(f"{prefix}_MAX_RUNNING_PER_USER", "5" if simulation else "1"))
    capacity = int(
        os.getenv(f"{prefix}_MAX_RUNNING_GLOBAL", "100" if simulation else "2")
    )
    pending_user = int(os.getenv(f"{prefix}_PENDING_PER_USER", "1"))
    pending_total = int(
        os.getenv(f"{prefix}_PENDING_GLOBAL", "20" if simulation else "12")
    )
    ttl_ms = int(os.getenv("AI_IDE_LEASE_TTL_MS", "60000"))
    if min(per_user, capacity, pending_user, pending_total, ttl_ms) <= 0:
        raise ValueError("AI-IDE resource limits must be positive")
    return per_user, capacity, pending_user, pending_total, ttl_ms


def get_budget() -> ResourceExecution:
    return _build_budget(os.getpid())


def get_simulation_budget() -> ResourceExecution:
    return _build_budget(os.getpid(), SIMULATION_POOL)


@cache
def _build_budget(process_id: int, pool: str = POOL) -> ResourceExecution:
    del process_id  # Avoid inheriting a live synchronous DB pool across forks.
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.shared.database import SessionLocal
    from backend.services.engine.routers.ai_ide.job_store import AIdeJobStore

    per_user, capacity, _, _, ttl_ms = _limits(pool)
    projection = ResourceLeasePool(
        AIdeJobStore()._connect(),
        pool,
        per_user=per_user,
        capacity=capacity,
        ttl_ms=ttl_ms,
    )
    dsn = SessionLocal.kw["bind"].url.set(drivername="postgresql+psycopg2")
    engine = create_engine(
        dsn,
        pool_size=2,
        max_overflow=2,
        pool_pre_ping=True,
        pool_timeout=5,
        connect_args={
            "connect_timeout": 5,
            "options": "-c statement_timeout=10000 -c lock_timeout=5000",
        },
    )
    return ResourceExecution(
        DurableLeaseStore(sessionmaker(engine)),
        projection,
        pool,
        fair_reservation=True,
    )


def submit_budget(
    task_id: str, tenant_id: str, user_id: str, *, budget=None
) -> ResourceExecution:
    """Persist bounded queue admission before creating files or containers."""
    budget = budget or get_budget()
    try:
        if not budget.projection.client.get(budget.projection.ready_key):
            raise LeaseUnavailable("AI-IDE pool awaits durable reconciliation")
        _, _, pending_user, pending_total, _ = _limits(budget.pool)
        outcome = budget.store.enqueue(
            budget.pool,
            task_id,
            tenant_id,
            user_id,
            user_budget=pending_user,
            total_budget=pending_total,
        )
    except Exception as exc:
        if isinstance(exc, (LeaseUnavailable, ValueError)):
            raise
        raise LeaseUnavailable("AI-IDE resource budget is unavailable") from exc
    if outcome in {"user_full", "global_full"}:
        raise ExecutionCapacityFull("AI-IDE queue is full")
    if outcome != "queued":
        raise LeaseUnavailable("AI-IDE task already exists or has a different owner")
    return budget


def submit_idempotent_budget(
    task_id: str,
    tenant_id: str,
    user_id: str,
    *,
    idempotency_key: str,
    fingerprint: str,
) -> tuple[ResourceExecution, str, bool]:
    """Reserve a new request or return its existing owner-scoped task identity."""
    budget = get_budget()
    try:
        if not budget.projection.client.get(budget.projection.ready_key):
            raise LeaseUnavailable("AI-IDE pool awaits durable reconciliation")
        _, _, pending_user, pending_total, _ = _limits()
        outcome, actual_task_id = budget.store.enqueue_idempotent(
            POOL,
            task_id,
            tenant_id,
            user_id,
            idempotency_key=hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest(),
            fingerprint=fingerprint,
            user_budget=pending_user,
            total_budget=pending_total,
        )
    except Exception as exc:
        if isinstance(exc, (LeaseUnavailable, ValueError)):
            raise
        raise LeaseUnavailable("AI-IDE resource budget is unavailable") from exc
    if outcome in {"user_full", "global_full"}:
        raise ExecutionCapacityFull("AI-IDE queue is full")
    if outcome == "conflict":
        raise ValueError("Idempotency-Key was already used for a different request")
    if outcome not in {"queued", "existing"}:
        raise LeaseUnavailable("AI-IDE idempotent admission was rejected")
    return budget, actual_task_id, outcome == "existing"


def cancel_queued(task_id: str, tenant_id: str, user_id: str, *, budget=None) -> bool:
    budget = budget or get_budget()
    return budget.store.cancel_queued(budget.pool, task_id, tenant_id, user_id)


def request_stop(task_id: str, tenant_id: str, user_id: str) -> str | None:
    budget = get_budget()
    return budget.store.request_stop(POOL, task_id, tenant_id, user_id)


def record_container_intent(
    lease: ExecutionLease,
    *,
    daemon_id: str,
    container_name: str,
    labels: dict[str, str],
    container_id: str | None = None,
    related_containers: list[dict[str, object]] | None = None,
    volume_name: str | None = None,
    volume_labels: dict[str, str] | None = None,
    budget: ResourceExecution | None = None,
) -> bool:
    """Persist deterministic ownership before Docker create/run can race a crash."""
    budget = budget or get_budget()
    executor = {
        "daemon_id": daemon_id,
        "container_name": container_name,
        "container_labels": labels,
        "container_id": container_id,
        "executor_started": bool(container_id),
        "related_containers": related_containers or [],
        "volume_name": volume_name,
        "volume_labels": volume_labels or {},
        "lease_label_keys": (
            {
                "task": "quantmind.backtest_task_id",
                "token": "quantmind.backtest_lease_token",
            }
            if budget.pool == "backtest"
            else {
                "task": "quantmind.job_id",
                "token": "quantmind.lease_token",
            }
        ),
    }
    if budget.pool == "alpha_mining":
        from backend.shared.process_witness import capture_process

        executor["engine_process"] = capture_process()
    return budget.store.transition(
        budget.pool,
        lease,
        "running",
        executor=executor,
    )


def pool_provisioned(*, budget=None) -> bool:
    from sqlalchemy import text

    budget = budget or get_budget()
    with budget.store.session_factory() as session:
        return bool(
            session.execute(
                text(
                    "SELECT EXISTS(SELECT 1 FROM resource_lease_pools WHERE pool=:pool)"
                ),
                {"pool": budget.pool},
            ).scalar_one()
        )


def require_budget_ready(*, budget=None) -> None:
    """Read both admission barriers without provisioning or restoring the pool."""
    from sqlalchemy import text

    budget = budget or get_budget()
    with budget.store.session_factory() as session:
        row = (
            session.execute(
                text("SELECT epoch, ready FROM resource_lease_pools WHERE pool=:pool"),
                {"pool": budget.pool},
            )
            .mappings()
            .first()
        )
    if not row:
        raise LeaseUnavailable("用户代码资源池未初始化，请联系管理员完成资源池初始化")
    if not row["ready"]:
        raise LeaseUnavailable("用户代码资源池正在恢复，请稍后重试")
    projected_epoch = budget.projection.client.get(budget.projection.ready_key)
    if isinstance(projected_epoch, bytes):
        projected_epoch = projected_epoch.decode("utf-8")
    if projected_epoch != row["epoch"]:
        raise LeaseUnavailable("用户代码资源池租约尚未恢复，请稍后重试")


def recover_budget(
    *, initialize: bool = False, legacy_drained: bool = False, budget=None
) -> None:
    budget = budget or get_budget()
    if initialize:
        budget.store.provision_pool(budget.pool, legacy_drained=legacy_drained)
    budget.store.restore_projection(budget.pool, budget.projection)
    expired = budget.store.expire_queued(
        budget.pool,
        max_age_seconds=int(os.getenv("AI_IDE_PENDING_MAX_AGE_SECONDS", "21600")),
    )
    from backend.services.engine.routers.ai_ide.job_store import AIdeJobStore

    store = AIdeJobStore()
    for task_id in expired:
        try:
            job = store.get_job(task_id)
            if job is not None:
                store.set_status(task_id, "failed", error="queue deadline exceeded")
                store.append_eof(task_id)
                continue
            from backend.services.engine.strategy_lab.runner.progress import (
                ProgressPublisher,
                ProgressReader,
                RunStatus,
            )

            meta = ProgressReader(task_id).fetch_meta()
            if meta.get("kind") == "strategy_lab":
                ProgressPublisher(task_id).set_status(
                    RunStatus.failed,
                    error="queue deadline exceeded",
                    finished_at=time.time(),
                )
            else:
                logger.warning(
                    "Expired execution queue row needs state reconciliation: %s",
                    task_id,
                )
        except Exception:
            logger.warning(
                "Expired execution queue row needs state reconciliation: %s", task_id
            )


def reconcile_containers(client, *, budget=None) -> None:
    """Recover only containers whose durable owner and Docker identity match."""
    budget = budget or get_budget()
    if not pool_provisioned(budget=budget):
        return
    if not budget.projection.client.get(budget.projection.ready_key):
        recover_budget(budget=budget)
    try:
        daemon_id = str(client.info().get("ID") or "")
    except Exception as exc:
        raise LeaseUnavailable("Docker daemon identity unavailable") from exc
    if not daemon_id:
        raise LeaseUnavailable("Docker daemon identity unavailable")

    from backend.services.engine.routers.ai_ide.job_store import AIdeJobStore

    jobs = AIdeJobStore()

    def sync_job_terminal(row, state, error):
        if budget.pool == "backtest":
            return
        executor = row.get("executor") or {}
        if executor.get("kind") == "strategy_lab":
            try:
                from backend.services.engine.strategy_lab.runner.progress import (
                    Phase,
                    ProgressPublisher,
                    RunStatus,
                )

                publisher = ProgressPublisher(row["task_id"])
                status = (
                    RunStatus.cancelled if state == "cancelled" else RunStatus.failed
                )
                publisher.set_status(status, error=error, finished_at=time.time())
                publisher.publish(Phase.done, 100.0, error or status.value)
            except Exception:
                logger.warning(
                    "Strategy Lab recovered terminal state needs retry: %s",
                    row["task_id"],
                )
            return
        try:
            job = jobs.get_job(
                row["task_id"], tenant_id=row["tenant_id"], user_id=row["user_id"]
            )
            if job is None:
                return
            jobs.set_status(
                row["task_id"],
                "stopped" if state == "cancelled" else "failed",
                error=error,
            )
            jobs.mark_executor_stopped(row["task_id"])
            jobs.append_eof(row["task_id"])
        except Exception:
            logger.warning(
                "AI-IDE recovered terminal state needs retry: %s", row["task_id"]
            )

    for row in budget.store.active_executions(budget.pool):
        executor = row.get("executor") or {}
        if executor.get("daemon_id") != daemon_id:
            continue
        name = executor.get("container_name")
        expected_labels = executor.get("container_labels")
        label_keys = executor.get("lease_label_keys") or {
            "task": "quantmind.job_id",
            "token": "quantmind.lease_token",
        }
        if not isinstance(name, str) or not name.startswith(
            ("qm-ide-run-", "qm-ide-smoke-", "qm-lab-run-")
        ):
            continue
        if not isinstance(expected_labels, dict) or not expected_labels:
            continue
        try:
            try:
                container = (
                    client.containers.get(executor["container_id"])
                    if executor.get("container_id")
                    else client.containers.get(name)
                )
            except Exception as exc:
                # Absence is proof only after Docker returned and the immutable
                # container ID was durably recorded. A pending create response
                # can still materialize, so an intent-only row stays occupied.
                if not executor.get("container_id"):
                    continue
                if exc.__class__.__name__ != "NotFound":
                    raise
                terminal = "cancelled" if executor.get("stop_requested") else "failed"
                lease = ExecutionLease(
                    row["task_id"],
                    row["tenant_id"],
                    row["user_id"],
                    row["token"],
                    row["epoch"],
                )
                if budget.store.transition(budget.pool, lease, terminal):
                    try:
                        budget.projection.release(lease)
                    except LeaseUnavailable:
                        pass
                    sync_job_terminal(
                        row,
                        terminal,
                        "engine observer restarted; recorded container is absent",
                    )
                continue
            container.reload()
            attrs = container.attrs or {}
            config = attrs.get("Config") or {}
            labels = config.get("Labels") or {}
            if (
                str(container.id) != str(executor.get("container_id") or container.id)
                or any(
                    labels.get(key) != value for key, value in expected_labels.items()
                )
                or labels.get(label_keys.get("task")) != row["task_id"]
                or labels.get("quantmind.tenant_id") != row["tenant_id"]
                or labels.get("quantmind.user_id") != row["user_id"]
                or labels.get(label_keys.get("token")) != row["token"]
            ):
                continue
            status = (attrs.get("State") or {}).get("Status")
            if status not in {"exited", "dead"}:
                if executor.get("stop_requested"):
                    try:
                        container.stop(timeout=10)
                    except Exception:
                        pass
                    try:
                        container.reload()
                        status = (container.attrs.get("State") or {}).get("Status")
                    except Exception:
                        status = None
                    if status not in {"exited", "dead"}:
                        continue
                else:
                    if executor.get("container_id") is None:
                        record_container_intent(
                            ExecutionLease(
                                row["task_id"],
                                row["tenant_id"],
                                row["user_id"],
                                row["token"],
                                row["epoch"],
                            ),
                            daemon_id=daemon_id,
                            container_name=name,
                            labels=expected_labels,
                            container_id=str(container.id),
                            budget=budget,
                        )
                    continue
            terminal = "cancelled" if executor.get("stop_requested") else "failed"
            lease = ExecutionLease(
                row["task_id"],
                row["tenant_id"],
                row["user_id"],
                row["token"],
                row["epoch"],
            )
            if budget.store.transition(budget.pool, lease, terminal):
                try:
                    budget.projection.release(lease)
                except LeaseUnavailable:
                    pass
                sync_job_terminal(
                    row,
                    terminal,
                    "engine observer restarted; prior container has ended",
                )
        except Exception as exc:
            # A missing container or an unavailable daemon is not termination
            # proof. Keep the durable lease occupied for a later observation.
            logger.warning(
                "AI-IDE container observation deferred: %s (%s)", row["task_id"], exc
            )


def _lab_controller_is_live(meta: dict, row: dict, *, now: float | None = None) -> bool:
    """Keep another engine's queued Lab execution while its controller heartbeats."""
    if (
        meta.get("kind") != "strategy_lab"
        or meta.get("tenant_id") != row.get("tenant_id")
        or meta.get("user_id") != row.get("user_id")
    ):
        return False
    try:
        heartbeat_at = float(meta.get("controller_heartbeat") or 0)
        finished_at = float(meta.get("controller_finished") or 0)
    except (TypeError, ValueError):
        return False
    now = time.time() if now is None else now
    return finished_at < heartbeat_at and 0 <= now - heartbeat_at < 90


async def run_reconciler() -> None:
    """Engine-only observer; it never provisions an uninitialized pool."""
    while True:
        client = None
        try:
            for budget in (get_budget(), get_simulation_budget()):
                if not pool_provisioned(budget=budget):
                    continue
                import docker

                if client is None:
                    client = await asyncio.to_thread(docker.from_env, timeout=5)
                await asyncio.to_thread(reconcile_containers, client, budget=budget)
                queued = await asyncio.to_thread(
                    budget.store.queued_tasks, budget.pool, min_age_seconds=30, limit=64
                )
                from backend.services.engine.routers.ai_ide.executor import (
                    _schedule_run_process,
                )
                from backend.services.engine.routers.ai_ide.job_store import (
                    AIdeJobStore,
                )

                jobs = AIdeJobStore()
                for row in queued:
                    job = await asyncio.to_thread(
                        jobs.get_job,
                        row["task_id"],
                        tenant_id=row["tenant_id"],
                        user_id=row["user_id"],
                    )
                    if job is None:
                        from backend.services.engine.strategy_lab.runner.progress import (
                            ProgressPublisher,
                            ProgressReader,
                            RunStatus,
                        )

                        meta = await asyncio.to_thread(
                            ProgressReader(row["task_id"]).fetch_meta
                        )
                        is_lab_owner = (
                            meta.get("kind") == "strategy_lab"
                            and meta.get("tenant_id") == row["tenant_id"]
                            and meta.get("user_id") == row["user_id"]
                        )
                        if is_lab_owner:
                            if _lab_controller_is_live(meta, row):
                                continue
                            cancelled = await asyncio.to_thread(
                                budget.store.cancel_queued,
                                budget.pool,
                                row["task_id"],
                                row["tenant_id"],
                                row["user_id"],
                            )
                            if cancelled:
                                await asyncio.to_thread(
                                    ProgressPublisher(row["task_id"]).set_status,
                                    RunStatus.failed,
                                    error="engine restarted before Strategy Lab execution",
                                    finished_at=time.time(),
                                )
                        else:
                            await asyncio.to_thread(
                                budget.store.cancel_queued,
                                budget.pool,
                                row["task_id"],
                                row["tenant_id"],
                                row["user_id"],
                            )
                        continue
                    if job.get("status") == "queued" and job.get("file"):
                        _schedule_run_process(row["task_id"], job["file"])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("AI-IDE durable execution recovery deferred")
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        await asyncio.sleep(30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Maintain AI-IDE resource leases")
    parser.add_argument("action", choices=("initialize", "recover"))
    parser.add_argument("--legacy-drained", action="store_true")
    parser.add_argument("--pool", choices=(POOL, SIMULATION_POOL), default=POOL)
    args = parser.parse_args()
    recover_budget(
        initialize=args.action == "initialize",
        legacy_drained=args.legacy_drained,
        budget=get_simulation_budget()
        if args.pool == SIMULATION_POOL
        else get_budget(),
    )
