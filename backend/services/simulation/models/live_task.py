"""Simulation live task (multi-strategy paper trading)."""

from datetime import datetime

from sqlalchemy import DateTime, Float, Index, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from backend.services.simulation.models import Base, TimestampMixin


class SimulationLiveTask(Base, TimestampMixin):
    __tablename__ = "simulation_live_tasks"

    tenant_id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default="default"
    )
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    strategy_id: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    strategy_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    task_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="running", index=True
    )
    live_trade_config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    execution_config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    initial_capital: Mapped[float] = mapped_column(
        Float, nullable=False, default=1_000_000.0
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    stopped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index("idx_sim_live_tasks_owner_status", "tenant_id", "user_id", "status"),
    )
