"""
Simulation rebalance job persistence service.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select

from backend.services.simulation.models.rebalance_job import SimulationRebalanceJob
from backend.services.simulation.services.market_rules import infer_market
from backend.services.simulation.services.simulation_manager import canonical_sim_uid
from backend.services.trade_shared.models.risk_event import RiskEvent
from backend.shared.database_manager_v2 import get_session
from backend.shared.stock_utils import StockCodeUtil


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
        job_type: str = "rebalance",
    ) -> bool:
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
                    job_type=job_type,
                    schedule_type=schedule_type,
                    planned_run_at=planned_run_at,
                    window_start_at=planned_run_at,
                    window_end_at=planned_run_at
                    + timedelta(seconds=max(1, int(window_seconds))),
                    status="pending",
                    idempotency_key=idempotency_key,
                )
                session.add(row)
            else:
                if row.status == "succeeded" or row.position_summary is not None:
                    return False
                row.schedule_type = schedule_type
                row.planned_run_at = planned_run_at
                row.window_start_at = planned_run_at
                row.window_end_at = planned_run_at + timedelta(
                    seconds=max(1, int(window_seconds))
                )
                row.idempotency_key = idempotency_key
                if str(row.status or "").lower() in {"failed", "expired", "skipped"}:
                    row.status = "pending"
                    row.last_error = None
                    row.started_at = None
                    row.finished_at = None
        return True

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
            row.started_at = datetime.utcnow()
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
            row.status = "skipped"
            row.finished_at = datetime.utcnow()
            row.last_error = (str(last_error).strip() or None) if last_error else None

    @staticmethod
    async def expire_outdated_jobs(*, now: datetime) -> int:
        expired = 0
        async with get_session(read_only=False) as session:
            rows = (
                (
                    await session.execute(
                        select(SimulationRebalanceJob).where(
                            SimulationRebalanceJob.status.in_(("pending", "ready")),
                            SimulationRebalanceJob.window_end_at.is_not(None),
                            SimulationRebalanceJob.window_end_at < now,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                row.status = "expired"
                row.finished_at = now
                row.last_error = "execution window elapsed before scheduler could run"
                expired += 1
        return expired

    @staticmethod
    async def mark_finished(
        job_id: str,
        *,
        status: str,
        last_error: str | None = None,
        position_summary: dict | None = None,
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
                return
            row.status = status
            row.finished_at = datetime.utcnow()
            row.last_error = (str(last_error).strip() or None) if last_error else None
            if position_summary is not None:
                row.position_summary = position_summary

    @staticmethod
    async def refill_context(
        *,
        tenant_id: str,
        user_id: str,
        strategy_id: str,
        started_at: datetime,
        trade_day: date,
    ) -> set[str] | None:
        """Return the stopped symbols for a refill due in today's buy window."""
        job = SimulationRebalanceJob
        event = RiskEvent
        async with get_session() as session:
            previous = (
                await session.execute(
                    select(job.planned_run_at, job.position_summary)
                    .where(
                        job.tenant_id == tenant_id,
                        job.user_id == user_id,
                        job.strategy_id == strategy_id,
                        job.planned_run_at >= started_at,
                        job.planned_run_at
                        < datetime.combine(trade_day, datetime.min.time()),
                        job.position_summary.is_not(None),
                    )
                    .order_by(job.planned_run_at.desc(), job.id.desc())
                    .limit(1)
                )
            ).one_or_none()
            since = previous[0].date() if previous else started_at.date()
            events = (
                await session.execute(
                    select(event.trade_date, event.action, event.symbol).where(
                        event.tenant_id == tenant_id,
                        event.user_id == canonical_sim_uid(user_id),
                        event.trade_date >= since,
                        event.trade_date <= trade_day,
                        event.status == "filled",
                        event.action.in_(("flatten_all", "flatten_symbol")),
                    )
                )
            ).all()
        if any(action == "flatten_all" for _, action, _ in events):
            return None
        symbols = {
            StockCodeUtil.normalize(symbol)
            for day, _, symbol in events
            if day < trade_day and infer_market(symbol).value == "CN"
        }
        summary = previous[1] if previous else {}
        if symbols or (summary.get("eligible") and summary.get("gap", 0) > 0):
            return symbols
        return None
