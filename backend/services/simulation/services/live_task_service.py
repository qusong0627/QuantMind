"""模拟实盘多任务：创建、列表、停止、legacy 迁移。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.simulation.services.ledger_service import SimulationLedgerService
from backend.services.trade_shared.redis_client import RedisClient
from backend.services.trade_shared.simulation_manager import SimulationAccountManager
from backend.shared.simulation_account_keys import (
    active_strategy_lookup_keys,
    sim_task_key,
    sim_tasks_index_key,
)
from backend.shared.simulation_task_ids import (
    LEGACY_TASK_ID,
    MAX_SIM_TASKS_PER_USER,
    is_legacy_task,
    new_task_id,
    normalize_task_id,
)
from backend.shared.utc_datetime import utc_now

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SimulationLiveTaskService:
    def __init__(self, redis: RedisClient, db: AsyncSession | None = None):
        self.redis = redis
        self.db = db

    def _client(self):
        return getattr(self.redis, "client", None)

    async def count_running(self, tenant_id: str, user_id: str) -> int:
        tasks = await self.list_tasks(tenant_id, user_id, running_only=True)
        return len(tasks)

    async def list_tasks(
        self, tenant_id: str, user_id: str, *, running_only: bool = False
    ) -> list[dict[str, Any]]:
        await self.ensure_legacy_task(tenant_id, user_id)
        client = self._client()
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        if client is not None:
            index_key = sim_tasks_index_key(tenant_id, user_id)
            try:
                members = client.smembers(index_key) or []
            except Exception:
                members = []
            for raw in members:
                tid = raw.decode() if isinstance(raw, bytes) else str(raw)
                payload = self._read_task_payload(tenant_id, user_id, tid)
                if not payload:
                    continue
                if running_only and str(payload.get("status") or "") != "running":
                    continue
                seen.add(tid)
                out.append(payload)
        if self.db is not None:
            rows = (
                (
                    await self.db.execute(
                        text(
                            """
                            SELECT task_id, tenant_id, user_id, model_id, strategy_id,
                                   strategy_name, task_name, account_id, status, live_trade_config,
                                   execution_config, initial_capital, started_at, stopped_at
                            FROM simulation_live_tasks
                            WHERE tenant_id = :tenant_id AND user_id = :user_id
                            """
                        ),
                        {"tenant_id": tenant_id, "user_id": str(user_id)},
                    )
                )
                .mappings()
                .all()
            )
            for row in rows:
                tid = str(row["task_id"])
                if tid in seen:
                    continue
                if running_only and str(row["status"] or "") != "running":
                    continue
                out.append(dict(row))
        out.sort(key=lambda x: str(x.get("started_at") or ""), reverse=True)
        return out

    def _read_task_payload(
        self, tenant_id: str, user_id: str, task_id: str
    ) -> dict[str, Any] | None:
        client = self._client()
        if client is None:
            return None
        tid = normalize_task_id(task_id)
        if is_legacy_task(tid):
            for key in active_strategy_lookup_keys(tenant_id, user_id):
                raw = client.get(key)
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                if isinstance(data, dict):
                    data.setdefault("task_id", LEGACY_TASK_ID)
                    data.setdefault("status", "running")
                    data.setdefault(
                        "account_id",
                        SimulationLedgerService.build_account_id(
                            tenant_id, user_id, LEGACY_TASK_ID
                        ),
                    )
                    return data
            return None
        raw = client.get(sim_task_key(tenant_id, user_id, tid))
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    async def get_task(
        self, tenant_id: str, user_id: str, task_id: str
    ) -> dict[str, Any] | None:
        """Redis 运行态优先；已移除/停止任务回退 PG，供历史查询。"""
        payload = self._read_task_payload(tenant_id, user_id, task_id)
        if payload:
            return payload
        if self.db is None:
            return None
        tid = normalize_task_id(task_id)
        row = (
            (
                await self.db.execute(
                    text(
                        """
                        SELECT task_id, tenant_id, user_id, model_id, strategy_id,
                               strategy_name, task_name, account_id, status,
                               live_trade_config, execution_config, initial_capital,
                               started_at, stopped_at
                        FROM simulation_live_tasks
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                          AND task_id = :task_id
                        LIMIT 1
                        """
                    ),
                    {
                        "tenant_id": tenant_id,
                        "user_id": str(user_id),
                        "task_id": tid,
                    },
                )
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        data = dict(row)
        for key in ("started_at", "stopped_at"):
            value = data.get(key)
            if hasattr(value, "isoformat"):
                data[key] = value.isoformat()
        return data

    async def ensure_legacy_task(self, tenant_id: str, user_id: str) -> None:
        client = self._client()
        if client is None:
            return
        payload = None
        for key in active_strategy_lookup_keys(tenant_id, user_id):
            raw = client.get(key)
            if raw:
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = None
                break
        if not isinstance(payload, dict):
            return
        payload["task_id"] = LEGACY_TASK_ID
        payload.setdefault("status", "running")
        try:
            client.sadd(sim_tasks_index_key(tenant_id, user_id), LEGACY_TASK_ID)
        except Exception:
            pass
        if self.db is None:
            return
        account_id = SimulationLedgerService.build_account_id(
            tenant_id, user_id, LEGACY_TASK_ID
        )
        await self.db.execute(
            text(
                """
                INSERT INTO simulation_live_tasks (
                    task_id, tenant_id, user_id, model_id, strategy_id, strategy_name,
                    account_id, status, live_trade_config, execution_config,
                    initial_capital, started_at
                ) VALUES (
                    :task_id, :tenant_id, :user_id, :model_id, :strategy_id, :strategy_name,
                    :account_id, 'running', CAST(:live_trade_config AS jsonb),
                    CAST(:execution_config AS jsonb), :initial_capital, :started_at
                )
                ON CONFLICT (tenant_id, user_id, task_id) DO UPDATE SET
                    status = 'running',
                    strategy_id = EXCLUDED.strategy_id,
                    updated_at = NOW()
                """
            ),
            {
                "task_id": LEGACY_TASK_ID,
                "tenant_id": tenant_id,
                "user_id": str(user_id),
                "model_id": payload.get("model_id"),
                "strategy_id": str(payload.get("strategy_id") or "unknown"),
                "strategy_name": payload.get("strategy_name"),
                "account_id": account_id,
                "live_trade_config": json.dumps(payload.get("live_trade_config") or {}),
                "execution_config": json.dumps(payload.get("execution_config") or {}),
                "initial_capital": 1_000_000.0,
                "started_at": utc_now(),
            },
        )
        await self.db.commit()

    async def start_task(
        self,
        *,
        tenant_id: str,
        user_id: str,
        strategy_id: str,
        strategy_name: str,
        model_id: str | None,
        live_trade_config: dict[str, Any],
        execution_config: dict[str, Any],
        initial_capital: float,
        trading_permission: str,
        signal_readiness: dict[str, Any] | None,
        task_name: str | None = None,
    ) -> dict[str, Any]:
        running = await self.count_running(tenant_id, user_id)
        if running >= MAX_SIM_TASKS_PER_USER:
            raise ValueError(
                f"每个用户最多同时运行 {MAX_SIM_TASKS_PER_USER} 个模拟任务"
            )

        task_id = new_task_id()
        account_id = SimulationLedgerService.build_account_id(
            tenant_id, user_id, task_id
        )
        manager = SimulationAccountManager(self.redis)
        uid_int = int(user_id) if str(user_id).isdigit() else 0
        await manager.init_account(
            uid_int,
            initial_cash=float(initial_capital or 1_000_000.0),
            tenant_id=tenant_id,
            market=str((live_trade_config or {}).get("market") or "CN"),
            task_id=task_id,
        )
        started_at = _now().isoformat()
        resolved_task_name = str(task_name or "").strip()[:64] or None
        payload = {
            "task_id": task_id,
            "task_name": resolved_task_name,
            "strategy_id": strategy_id,
            "strategy_name": strategy_name,
            "model_id": model_id,
            "account_id": account_id,
            "mode": "SIMULATION",
            "status": "running",
            "execution_config": execution_config,
            "live_trade_config": live_trade_config,
            "trading_permission": trading_permission,
            "signal_readiness": signal_readiness,
            "started_at": started_at,
            "runtime_tenant_id": tenant_id,
            "runtime_user_id": user_id,
            "initial_capital": float(initial_capital or 1_000_000.0),
        }
        client = self._client()
        if client is None:
            raise RuntimeError("Redis unavailable")
        client.set(sim_task_key(tenant_id, user_id, task_id), json.dumps(payload))
        client.sadd(sim_tasks_index_key(tenant_id, user_id), task_id)

        if self.db is not None:
            await self.db.execute(
                text(
                    """
                    INSERT INTO simulation_live_tasks (
                        task_id, tenant_id, user_id, model_id, strategy_id, strategy_name,
                        task_name, account_id, status, live_trade_config, execution_config,
                        initial_capital, started_at
                    ) VALUES (
                        :task_id, :tenant_id, :user_id, :model_id, :strategy_id, :strategy_name,
                        :task_name, :account_id, 'running', CAST(:live_trade_config AS jsonb),
                        CAST(:execution_config AS jsonb), :initial_capital, :started_at
                    )
                    """
                ),
                {
                    "task_id": task_id,
                    "tenant_id": tenant_id,
                    "user_id": str(user_id),
                    "model_id": model_id,
                    "strategy_id": str(strategy_id),
                    "strategy_name": strategy_name,
                    "task_name": resolved_task_name,
                    "account_id": account_id,
                    "live_trade_config": json.dumps(live_trade_config or {}),
                    "execution_config": json.dumps(execution_config or {}),
                    "initial_capital": float(initial_capital or 1_000_000.0),
                    "started_at": utc_now(),
                },
            )
            await self.db.execute(
                text(
                    """
                    INSERT INTO simulation_accounts (
                        account_id, tenant_id, user_id, task_id, model_id, strategy_id,
                        initial_equity, cash, available_cash, total_asset, equity
                    ) VALUES (
                        :account_id, :tenant_id, :user_id, :task_id, :model_id, :strategy_id,
                        :cash, :cash, :cash, :cash, :cash
                    )
                    ON CONFLICT (account_id) DO NOTHING
                    """
                ),
                {
                    "account_id": account_id,
                    "tenant_id": tenant_id,
                    "user_id": str(user_id),
                    "task_id": task_id,
                    "model_id": model_id,
                    "strategy_id": str(strategy_id),
                    "cash": float(initial_capital or 1_000_000.0),
                },
            )
            await self.db.commit()
        return payload

    async def stop_task(
        self, tenant_id: str, user_id: str, task_id: str
    ) -> dict[str, Any]:
        tid = normalize_task_id(task_id)
        client = self._client()
        if is_legacy_task(tid):
            return {"task_id": LEGACY_TASK_ID, "status": "use_legacy_stop"}
        if client is not None:
            client.delete(sim_task_key(tenant_id, user_id, tid))
            try:
                client.srem(sim_tasks_index_key(tenant_id, user_id), tid)
            except Exception:
                pass
        if self.db is not None:
            await self.db.execute(
                text(
                    """
                    UPDATE simulation_live_tasks
                    SET status = 'stopped', stopped_at = NOW(), updated_at = NOW()
                    WHERE task_id = :task_id AND tenant_id = :tenant_id AND user_id = :user_id
                    """
                ),
                {
                    "task_id": tid,
                    "tenant_id": tenant_id,
                    "user_id": str(user_id),
                },
            )
            await self.db.commit()
        return {"task_id": tid, "status": "stopped"}

    async def _cancel_open_orders(
        self, tenant_id: str, user_id: str, task_id: str
    ) -> int:
        if self.db is None:
            return 0
        from backend.services.simulation.services.order_service import SimOrderService

        cancelled = 0
        svc = SimOrderService(self.db)
        uid = int(user_id) if str(user_id).isdigit() else user_id
        for status in ("pending", "submitted"):
            try:
                orders = await svc.list_orders(
                    tenant_id, str(uid), status=status, task_id=task_id, limit=500
                )
            except Exception:
                orders = []
            for order in orders:
                try:
                    await svc.cancel_order(order, "task_removed")
                    cancelled += 1
                except Exception as exc:
                    logger.warning(
                        "cancel order %s on remove task %s failed: %s",
                        getattr(order, "order_id", ""),
                        task_id,
                        exc,
                    )
        return cancelled

    async def remove_task(
        self, tenant_id: str, user_id: str, task_id: str
    ) -> dict[str, Any]:
        """从 Redis 运行态移除任务，停止撮合；保留账户/成交/快照等历史。"""
        tid = normalize_task_id(task_id)
        if is_legacy_task(tid):
            return {"task_id": LEGACY_TASK_ID, "status": "use_legacy_stop"}
        cancelled = await self._cancel_open_orders(tenant_id, user_id, tid)
        client = self._client()
        if client is not None:
            client.delete(sim_task_key(tenant_id, user_id, tid))
            try:
                client.srem(sim_tasks_index_key(tenant_id, user_id), tid)
            except Exception:
                pass
        if self.db is not None:
            await self.db.execute(
                text(
                    """
                    UPDATE simulation_live_tasks
                    SET status = 'removed', stopped_at = NOW(), updated_at = NOW()
                    WHERE task_id = :task_id AND tenant_id = :tenant_id AND user_id = :user_id
                    """
                ),
                {
                    "task_id": tid,
                    "tenant_id": tenant_id,
                    "user_id": str(user_id),
                },
            )
            await self.db.commit()
        return {
            "task_id": tid,
            "status": "removed",
            "cancelled_orders": cancelled,
        }
