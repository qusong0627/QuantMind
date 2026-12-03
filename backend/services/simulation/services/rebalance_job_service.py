"""
Simulation rebalance job persistence service.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from backend.services.simulation.models.rebalance_job import SimulationRebalanceJob
from backend.shared.database_manager_v2 import get_session

# 跳过只对「尚未开跑」的作业有意义（2026-10-22 实证）
_SKIPPABLE_STATUSES = frozenset({"pending", "ready"})
_SH_TZ = ZoneInfo("Asia/Shanghai")


def _job_now() -> datetime:
    """作业表时间口径：naive 上海墙钟（与 planned_run_at/window_end_at 一致）。"""
    return datetime.now(_SH_TZ).replace(tzinfo=None)


def skip_allowed(current_status: str) -> bool:
    """当前状态是否允许改写成 skipped。

    触发窗口 90s、托管调度每 30s 轮询：第一次 tick 抢到锁并开跑
    （running → succeeded），第二次抢锁失败会走 `mark_skipped`；若不设门，
    已完成的同名作业会被改写成 skipped，台账与真实执行相反。
    """
    return str(current_status or "").strip().lower() in _SKIPPABLE_STATUSES


class SimulationRebalanceJobService:
    @staticmethod
    async def ensure_job(
        *,
        job_id: str,
        tenant_id: str,
        user_id: str,
        strategy_id: str,
        schedule_type: str,
        planned_run_at: datetime,
        window_seconds: int,
        idempotency_key: str,
    ) -> None:
        async with get_session(read_only=False) as session:
            row = (
                await session.execute(
                    select(SimulationRebalanceJob).where(
                        SimulationRebalanceJob.job_id == job_id
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = SimulationRebalanceJob(
                    job_id=job_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    strategy_id=strategy_id,
                    job_type="rebalance",
                    schedule_type=schedule_type,
                    planned_run_at=planned_run_at,
                    window_start_at=planned_run_at,
                    window_end_at=planned_run_at + timedelta(seconds=max(1, int(window_seconds))),
                    status="pending",
                    idempotency_key=idempotency_key,
                )
                session.add(row)
            else:
                row.schedule_type = schedule_type
                row.planned_run_at = planned_run_at
                row.window_start_at = planned_run_at
                row.window_end_at = planned_run_at + timedelta(seconds=max(1, int(window_seconds)))
                row.idempotency_key = idempotency_key
                if str(row.status or "").lower() in {"failed", "expired", "skipped"}:
                    row.status = "pending"
                    row.last_error = None
                    row.started_at = None
                    row.finished_at = None

    @staticmethod
    async def mark_ready(job_id: str) -> None:
        async with get_session(read_only=False) as session:
            row = (
                await session.execute(
                    select(SimulationRebalanceJob).where(
                        SimulationRebalanceJob.job_id == job_id
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return
            if str(row.status or "").lower() in {"pending", "ready"}:
                row.status = "ready"
                row.last_error = None

    @staticmethod
    async def mark_started(job_id: str) -> None:
        async with get_session(read_only=False) as session:
            row = (
                await session.execute(
                    select(SimulationRebalanceJob).where(
                        SimulationRebalanceJob.job_id == job_id
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return
            row.status = "running"
            row.attempt_count = int(row.attempt_count or 0) + 1
            row.started_at = _job_now()
            row.last_error = None

    @staticmethod
    async def mark_skipped(job_id: str, *, last_error: str | None = None) -> None:
        async with get_session(read_only=False) as session:
            row = (
                await session.execute(
                    select(SimulationRebalanceJob).where(
                        SimulationRebalanceJob.job_id == job_id
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return
            if not skip_allowed(row.status):
                # 已开跑/已结束的作业不接受「跳过」改写（窗口内第二次 tick 抢锁失败）
                return
            row.status = "skipped"
            row.finished_at = _job_now()
            row.last_error = (str(last_error).strip() or None) if last_error else None

    @staticmethod
    async def expire_outdated_jobs(*, now: datetime) -> int:
        """回收超窗作业：未开跑的置 expired，卡死的 running 也一并回收。

        此前只收 pending/ready：进程在 ``mark_started`` 后被 kill 时，作业永远
        停在 running，幂等锁 36h 内继续挡住同日重试，管理端永久显示「执行中」
        （2026-12-03 复核）。running 给 30 分钟宽限，超过即视为僵尸并删锁。
        """
        expired = 0
        stale_keys: list[str] = []
        async with get_session(read_only=False) as session:
            rows = (
                await session.execute(
                    select(SimulationRebalanceJob).where(
                        SimulationRebalanceJob.status.in_(
                            ("pending", "ready", "running")
                        ),
                        SimulationRebalanceJob.window_end_at.is_not(None),
                        SimulationRebalanceJob.window_end_at < now,
                    )
                )
            ).scalars().all()
            for row in rows:
                if str(row.status or "").lower() == "running":
                    started = row.started_at
                    if started is not None and started >= now - timedelta(minutes=30):
                        continue
                    row.last_error = (
                        "running job exceeded grace window "
                        "(scheduler/process restarted?)"
                    )
                    if row.idempotency_key:
                        stale_keys.append(str(row.idempotency_key))
                else:
                    row.last_error = (
                        "execution window elapsed before scheduler could run"
                    )
                row.status = "expired"
                row.finished_at = now
                expired += 1
        if stale_keys:
            try:
                from backend.services.trade_shared.redis_client import redis_client

                if redis_client.client:
                    for key in stale_keys:
                        redis_client.client.delete(key)
            except Exception:
                pass
        return expired

    @staticmethod
    async def mark_finished(job_id: str, *, status: str, last_error: str | None = None) -> None:
        async with get_session(read_only=False) as session:
            row = (
                await session.execute(
                    select(SimulationRebalanceJob).where(
                        SimulationRebalanceJob.job_id == job_id
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return
            row.status = status
            row.finished_at = _job_now()
            row.last_error = (str(last_error).strip() or None) if last_error else None
