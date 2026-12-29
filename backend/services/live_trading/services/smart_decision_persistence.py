from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text

from backend.shared.database_manager_v2 import get_session

logger = logging.getLogger(__name__)

_CN_TZ = timezone(timedelta(hours=8))


def _to_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    return date.fromisoformat(str(value or "")[:10])

ALERT_CATEGORIES = {"task_failed", "risk_blocked", "gate_blocked", "data_stale", "auto_failed", "system"}


class SmartDecisionPersistence:
    """决策中心：日志、配置、告警与执行状态关联查询持久化。"""

    async def ensure_tables(self) -> None:
        statements = [
            """
            CREATE TABLE IF NOT EXISTS trade_smart_decision_journal (
              id TEXT NOT NULL,
              tenant_id TEXT NOT NULL DEFAULT 'default',
              user_id TEXT NOT NULL,
              entry_at TIMESTAMPTZ NOT NULL,
              kind TEXT NOT NULL,
              decision TEXT NOT NULL,
              regime TEXT NOT NULL,
              prediction_date TEXT NOT NULL DEFAULT '',
              preview_hash TEXT NOT NULL DEFAULT '',
              strategy_name TEXT NOT NULL DEFAULT '',
              buy_count INTEGER NOT NULL DEFAULT 0,
              sell_count INTEGER NOT NULL DEFAULT 0,
              buy_amount DOUBLE PRECISION NOT NULL DEFAULT 0,
              sell_amount DOUBLE PRECISION NOT NULL DEFAULT 0,
              task_id TEXT,
              error TEXT,
              note TEXT,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              PRIMARY KEY (tenant_id, user_id, id)
            );
            """,
            """
            ALTER TABLE trade_smart_decision_journal
            ADD COLUMN IF NOT EXISTS skipped_count INTEGER NOT NULL DEFAULT 0;
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_trade_smart_decision_journal_owner_time
              ON trade_smart_decision_journal(tenant_id, user_id, entry_at DESC);
            """,
            """
            CREATE TABLE IF NOT EXISTS trade_smart_decision_config (
              tenant_id TEXT NOT NULL DEFAULT 'default',
              user_id TEXT NOT NULL,
              config_json JSONB NOT NULL DEFAULT '{}'::jsonb,
              binding_json JSONB NOT NULL DEFAULT '{}'::jsonb,
              auto_enabled BOOLEAN NOT NULL DEFAULT FALSE,
              last_run_at TIMESTAMPTZ,
              last_run_summary JSONB,
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              PRIMARY KEY (tenant_id, user_id)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS trade_smart_decision_alerts (
              id TEXT NOT NULL,
              tenant_id TEXT NOT NULL DEFAULT 'default',
              user_id TEXT NOT NULL,
              category TEXT NOT NULL,
              level TEXT NOT NULL DEFAULT 'warn',
              title TEXT NOT NULL,
              message TEXT NOT NULL DEFAULT '',
              task_id TEXT,
              journal_id TEXT,
              preview_hash TEXT,
              dedupe_key TEXT NOT NULL,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              read_at TIMESTAMPTZ,
              PRIMARY KEY (tenant_id, user_id, id),
              UNIQUE (tenant_id, user_id, dedupe_key)
            );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_trade_smart_decision_alerts_owner_time
              ON trade_smart_decision_alerts(tenant_id, user_id, created_at DESC);
            """,
            """
            CREATE TABLE IF NOT EXISTS trade_smart_decision_plan_snapshots (
              tenant_id TEXT NOT NULL DEFAULT 'default',
              user_id TEXT NOT NULL,
              saved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              preview_hash TEXT NOT NULL DEFAULT '',
              snapshot_json JSONB NOT NULL DEFAULT '{}'::jsonb,
              PRIMARY KEY (tenant_id, user_id)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS trade_smart_decision_robot_targets (
              tenant_id TEXT NOT NULL DEFAULT 'default',
              user_id TEXT NOT NULL,
              trade_date DATE NOT NULL,
              model_id TEXT NOT NULL DEFAULT '',
              run_id TEXT NOT NULL DEFAULT '',
              strategy_id TEXT NOT NULL DEFAULT '',
              regime TEXT NOT NULL DEFAULT '',
              target_exposure DOUBLE PRECISION NOT NULL DEFAULT 0,
              policy_json JSONB NOT NULL DEFAULT '{}'::jsonb,
              holdings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              PRIMARY KEY (tenant_id, user_id, trade_date)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS trade_smart_decision_robot_intents (
              id TEXT NOT NULL,
              tenant_id TEXT NOT NULL DEFAULT 'default',
              user_id TEXT NOT NULL,
              trade_date DATE NOT NULL,
              purpose TEXT NOT NULL DEFAULT 'daily_rebalance',
              symbol TEXT NOT NULL,
              side TEXT NOT NULL,
              quantity INTEGER NOT NULL DEFAULT 0,
              price DOUBLE PRECISION NOT NULL DEFAULT 0,
              notional DOUBLE PRECISION NOT NULL DEFAULT 0,
              dedup_key TEXT NOT NULL,
              task_id TEXT,
              status TEXT NOT NULL DEFAULT 'submitted',
              note TEXT,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              PRIMARY KEY (tenant_id, user_id, id),
              UNIQUE (tenant_id, user_id, dedup_key)
            );
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_trade_smart_decision_robot_intents_day
              ON trade_smart_decision_robot_intents(tenant_id, user_id, trade_date, created_at);
            """,
        ]
        async with get_session() as session:
            for stmt in statements:
                await session.execute(text(stmt))

    # ── 通用格式化 ────────────────────────────────────────────────

    @staticmethod
    def _format_dt(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, datetime):
            dt = value
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        return str(value)

    @staticmethod
    def _parse_json(value: Any) -> Any:
        if isinstance(value, (dict, list)):
            return value
        if isinstance(value, str) and value.strip():
            try:
                return json.loads(value)
            except Exception:
                return {}
        return {}

    # ── 决策日志 ─────────────────────────────────────────────────

    @staticmethod
    def _row_to_entry(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row.get("id") or ""),
            "at": SmartDecisionPersistence._format_dt(row.get("entry_at")),
            "kind": str(row.get("kind") or "decision"),
            "decision": str(row.get("decision") or "HOLD"),
            "regime": str(row.get("regime") or "shock"),
            "prediction_date": str(row.get("prediction_date") or ""),
            "preview_hash": str(row.get("preview_hash") or ""),
            "strategy_name": str(row.get("strategy_name") or ""),
            "buy_count": int(row.get("buy_count") or 0),
            "sell_count": int(row.get("sell_count") or 0),
            "skipped_count": int(row.get("skipped_count") or 0),
            "buy_amount": float(row.get("buy_amount") or 0.0),
            "sell_amount": float(row.get("sell_amount") or 0.0),
            "task_id": row.get("task_id"),
            "error": row.get("error"),
            "note": row.get("note"),
            "task_status": row.get("task_status"),
            "task_stage": row.get("task_stage"),
            "task_error_message": row.get("task_error_message"),
            "task_progress": row.get("task_progress"),
        }

    async def upsert_entry(self, *, tenant_id: str, user_id: str, entry: dict[str, Any]) -> dict[str, Any]:
        async with get_session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO trade_smart_decision_journal (
                      id, tenant_id, user_id, entry_at, kind, decision, regime,
                      prediction_date, preview_hash, strategy_name,
                      buy_count, sell_count, skipped_count, buy_amount, sell_amount,
                      task_id, error, note, created_at, updated_at
                    ) VALUES (
                      :id, :tenant_id, :user_id, :entry_at, :kind, :decision, :regime,
                      :prediction_date, :preview_hash, :strategy_name,
                      :buy_count, :sell_count, :skipped_count, :buy_amount, :sell_amount,
                      :task_id, :error, :note, NOW(), NOW()
                    )
                    ON CONFLICT (tenant_id, user_id, id) DO UPDATE SET
                      entry_at = EXCLUDED.entry_at,
                      kind = EXCLUDED.kind,
                      decision = EXCLUDED.decision,
                      regime = EXCLUDED.regime,
                      prediction_date = EXCLUDED.prediction_date,
                      preview_hash = EXCLUDED.preview_hash,
                      strategy_name = EXCLUDED.strategy_name,
                      buy_count = EXCLUDED.buy_count,
                      sell_count = EXCLUDED.sell_count,
                      skipped_count = EXCLUDED.skipped_count,
                      buy_amount = EXCLUDED.buy_amount,
                      sell_amount = EXCLUDED.sell_amount,
                      task_id = EXCLUDED.task_id,
                      error = EXCLUDED.error,
                      note = EXCLUDED.note,
                      updated_at = NOW()
                    """
                ),
                {
                    "id": str(entry.get("id") or ""),
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "entry_at": entry.get("at") or datetime.now(timezone.utc),
                    "kind": str(entry.get("kind") or "decision"),
                    "decision": str(entry.get("decision") or "HOLD"),
                    "regime": str(entry.get("regime") or "shock"),
                    "prediction_date": str(entry.get("prediction_date") or ""),
                    "preview_hash": str(entry.get("preview_hash") or ""),
                    "strategy_name": str(entry.get("strategy_name") or ""),
                    "buy_count": int(entry.get("buy_count") or 0),
                    "sell_count": int(entry.get("sell_count") or 0),
                    "skipped_count": int(entry.get("skipped_count") or 0),
                    "buy_amount": float(entry.get("buy_amount") or 0.0),
                    "sell_amount": float(entry.get("sell_amount") or 0.0),
                    "task_id": entry.get("task_id") or None,
                    "error": entry.get("error") or None,
                    "note": entry.get("note") or None,
                },
            )
            await session.commit()
        return {
            **entry,
            "at": self._format_dt(entry.get("at")),
            "skipped_count": int(entry.get("skipped_count") or 0),
            "task_status": None,
            "task_stage": None,
            "task_error_message": None,
            "task_progress": None,
        }

    @staticmethod
    def _journal_filters(
        *,
        tenant_id: str,
        user_id: str,
        filter_key: str | None = None,
        decision: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        conditions = ["j.tenant_id = :tenant_id", "j.user_id = :user_id"]
        params: dict[str, Any] = {"tenant_id": tenant_id, "user_id": user_id}
        key = str(filter_key or "all").strip().lower()
        if key == "auto":
            conditions.append("j.kind = 'auto_execute' AND j.task_id IS NOT NULL")
        elif key == "manual":
            conditions.append("j.kind = 'manual_execute' AND j.task_id IS NOT NULL")
        elif key == "hold":
            conditions.append("j.kind = 'decision' AND j.decision = 'HOLD'")
        elif key == "decision":
            conditions.append("j.kind = 'decision'")
        elif key == "executed":
            conditions.append("j.kind <> 'decision' AND j.task_id IS NOT NULL")
        dec = str(decision or "").strip().upper()
        if dec in {"EXECUTE", "REVIEW", "HOLD"}:
            conditions.append("j.decision = :decision")
            params["decision"] = dec
        st = str(start or "").strip()[:10]
        if st:
            try:
                start_dt = datetime.strptime(st, "%Y-%m-%d").replace(tzinfo=_CN_TZ)
                conditions.append("j.entry_at >= :start")
                params["start"] = start_dt
            except ValueError:
                pass
        en = str(end or "").strip()[:10]
        if en:
            try:
                end_dt = datetime.strptime(en, "%Y-%m-%d").replace(tzinfo=_CN_TZ) + timedelta(days=1)
                conditions.append("j.entry_at < :end")
                params["end"] = end_dt
            except ValueError:
                pass
        return " AND ".join(conditions), params

    async def list_entries(
        self,
        *,
        tenant_id: str,
        user_id: str,
        limit: int = 100,
        offset: int = 0,
        filter_key: str | None = None,
        decision: str | None = None,
        start: str | None = None,
        end: str | None = None,
        with_total: bool = False,
    ) -> Any:
        safe_limit = max(1, min(2000, int(limit or 100)))
        safe_offset = max(0, int(offset or 0))
        where_sql, params = self._journal_filters(
            tenant_id=tenant_id,
            user_id=user_id,
            filter_key=filter_key,
            decision=decision,
            start=start,
            end=end,
        )
        params.update({"limit": safe_limit, "offset": safe_offset})
        async with get_session(read_only=True) as session:
            rows = (
                await session.execute(
                    text(
                        f"""
                        SELECT j.*,
                               t.status AS task_status,
                               t.stage AS task_stage,
                               t.error_message AS task_error_message,
                               t.progress AS task_progress
                        FROM trade_smart_decision_journal j
                        LEFT JOIN trade_manual_execution_tasks t
                          ON t.task_id = j.task_id
                         AND t.tenant_id = j.tenant_id
                         AND t.user_id = j.user_id
                        WHERE {where_sql}
                        ORDER BY j.entry_at DESC, j.created_at DESC
                        LIMIT :limit OFFSET :offset
                        """
                    ),
                    params,
                )
            ).mappings().all()
            items = [self._row_to_entry(dict(row)) for row in rows]
            if not with_total:
                return items
            total = (
                await session.execute(
                    text(
                        f"""
                        SELECT COUNT(*) AS cnt
                        FROM trade_smart_decision_journal j
                        WHERE {where_sql}
                        """
                    ),
                    {k: v for k, v in params.items() if k not in {"limit", "offset"}},
                )
            ).scalar()
        return items, int(total or 0)

    async def has_entry(
        self,
        *,
        tenant_id: str,
        user_id: str,
        kind: str,
        preview_hash: str,
        decision: str | None = None,
        regime: str | None = None,
        task_id: str | None = None,
        ok_only: bool = False,
    ) -> bool:
        """存在性判定：用于自动执行去重（同一预案同类型日志不重复写）。"""
        conditions = [
            "tenant_id = :tenant_id",
            "user_id = :user_id",
            "kind = :kind",
            "preview_hash = :preview_hash",
        ]
        params: dict[str, Any] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "kind": kind,
            "preview_hash": preview_hash,
        }
        if decision:
            conditions.append("decision = :decision")
            params["decision"] = decision
        if regime:
            conditions.append("regime = :regime")
            params["regime"] = regime
        if task_id:
            conditions.append("task_id = :task_id")
            params["task_id"] = task_id
        if ok_only:
            conditions.append("task_id IS NOT NULL AND (error IS NULL OR error = '')")
        async with get_session(read_only=True) as session:
            found = (
                await session.execute(
                    text(
                        f"""
                        SELECT 1 FROM trade_smart_decision_journal
                        WHERE {" AND ".join(conditions)}
                        LIMIT 1
                        """
                    ),
                    params,
                )
            ).scalar()
        return bool(found)

    async def has_auto_executed_between(
        self,
        *,
        tenant_id: str,
        user_id: str,
        start: datetime,
        end: datetime,
    ) -> bool:
        """指定时间窗内是否已有成功的自动执行提交（每交易日最多一次自动执行，避免盘中反复补单）。"""
        async with get_session(read_only=True) as session:
            found = (
                await session.execute(
                    text(
                        """
                        SELECT 1 FROM trade_smart_decision_journal
                        WHERE tenant_id = :tenant_id
                          AND user_id = :user_id
                          AND kind = 'auto_execute'
                          AND task_id IS NOT NULL
                          AND (error IS NULL OR error = '')
                          AND entry_at >= :start
                          AND entry_at < :end
                        LIMIT 1
                        """
                    ),
                    {
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "start": start,
                        "end": end,
                    },
                )
            ).scalar()
        return bool(found)

    async def list_auto_executed_between(
        self,
        *,
        tenant_id: str,
        user_id: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        """时间窗内成功提交的自动执行记录（用于同一环境/信号批次去重，允许新预案再次执行）。"""
        async with get_session(read_only=True) as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT regime, prediction_date, strategy_name, preview_hash, entry_at
                        FROM trade_smart_decision_journal
                        WHERE tenant_id = :tenant_id
                          AND user_id = :user_id
                          AND kind = 'auto_execute'
                          AND task_id IS NOT NULL
                          AND (error IS NULL OR error = '')
                          AND entry_at >= :start
                          AND entry_at < :end
                        ORDER BY entry_at DESC
                        """
                    ),
                    {
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "start": start,
                        "end": end,
                    },
                )
            ).mappings().all()
        return [
            {
                "regime": str(r.get("regime") or ""),
                "prediction_date": str(r.get("prediction_date") or ""),
                "strategy_name": str(r.get("strategy_name") or ""),
                "preview_hash": str(r.get("preview_hash") or ""),
                "entry_at": r.get("entry_at"),
            }
            for r in rows
        ]

    # ── 上一次成功决策快照 ──────────────────────────────

    async def save_plan_snapshot(
        self,
        *,
        tenant_id: str,
        user_id: str,
        evaluation: dict[str, Any],
        saved_at: datetime | None = None,
    ) -> None:
        """记录最近一次成功生成的决策评估快照（空预案时前端用于回显上一次决策记录）。"""
        payload = json.dumps(evaluation or {}, ensure_ascii=False, default=str)
        async with get_session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO trade_smart_decision_plan_snapshots (
                      tenant_id, user_id, saved_at, preview_hash, snapshot_json
                    ) VALUES (
                      :tenant_id, :user_id, :saved_at, :preview_hash, CAST(:snapshot_json AS jsonb)
                    )
                    ON CONFLICT (tenant_id, user_id) DO UPDATE SET
                      saved_at = EXCLUDED.saved_at,
                      preview_hash = EXCLUDED.preview_hash,
                      snapshot_json = EXCLUDED.snapshot_json
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "saved_at": saved_at or datetime.now(_CN_TZ),
                    "preview_hash": str((evaluation or {}).get("preview_hash") or ""),
                    "snapshot_json": payload,
                },
            )
            await session.commit()

    async def load_plan_snapshot(self, *, tenant_id: str, user_id: str) -> dict[str, Any] | None:
        async with get_session(read_only=True) as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT saved_at, preview_hash, snapshot_json
                        FROM trade_smart_decision_plan_snapshots
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                        LIMIT 1
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id},
                )
            ).mappings().first()
        if not row:
            return None
        data = dict(row)
        evaluation = self._parse_json(data.get("snapshot_json"))
        if not isinstance(evaluation, dict) or not evaluation:
            return None
        return {
            "saved_at": self._format_dt(data.get("saved_at")),
            "preview_hash": str(data.get("preview_hash") or ""),
            "evaluation": evaluation,
        }

    # ── 配置 ─────────────────────────────────────────────────────

    async def get_config(self, *, tenant_id: str, user_id: str) -> dict[str, Any] | None:
        async with get_session(read_only=True) as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT * FROM trade_smart_decision_config
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                        LIMIT 1
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id},
                )
            ).mappings().first()
        if not row:
            return None
        data = dict(row)
        return {
            "config": self._parse_json(data.get("config_json")),
            "binding": self._parse_json(data.get("binding_json")),
            "auto_enabled": bool(data.get("auto_enabled")),
            "last_run_at": self._format_dt(data.get("last_run_at")) or None,
            "last_run_summary": self._parse_json(data.get("last_run_summary")) or None,
            "updated_at": self._format_dt(data.get("updated_at")),
        }

    async def save_config(
        self,
        *,
        tenant_id: str,
        user_id: str,
        config: dict[str, Any],
        binding: dict[str, Any] | None = None,
        merge_binding: bool = True,
    ) -> dict[str, Any]:
        existing_binding: dict[str, Any] = {}
        if merge_binding:
            current = await self.get_config(tenant_id=tenant_id, user_id=user_id)
            existing_binding = (current or {}).get("binding") or {}
        merged_binding = {**existing_binding, **(binding or {})} if merge_binding else dict(binding or {})
        auto_enabled = bool(config.get("autoEnabled") or config.get("auto_enabled"))
        async with get_session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO trade_smart_decision_config (
                      tenant_id, user_id, config_json, binding_json, auto_enabled, updated_at
                    ) VALUES (
                      :tenant_id, :user_id, CAST(:config_json AS jsonb),
                      CAST(:binding_json AS jsonb), :auto_enabled, NOW()
                    )
                    ON CONFLICT (tenant_id, user_id) DO UPDATE SET
                      config_json = EXCLUDED.config_json,
                      binding_json = EXCLUDED.binding_json,
                      auto_enabled = EXCLUDED.auto_enabled,
                      updated_at = NOW()
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "config_json": json.dumps(config or {}, ensure_ascii=False),
                    "binding_json": json.dumps(merged_binding, ensure_ascii=False),
                    "auto_enabled": auto_enabled,
                },
            )
            await session.commit()
        saved = await self.get_config(tenant_id=tenant_id, user_id=user_id)
        return saved or {"config": config, "binding": merged_binding, "auto_enabled": auto_enabled}

    async def list_auto_configs(self) -> list[dict[str, Any]]:
        async with get_session(read_only=True) as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT * FROM trade_smart_decision_config
                        WHERE auto_enabled = TRUE
                        ORDER BY updated_at ASC
                        """
                    )
                )
            ).mappings().all()
        out: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            out.append(
                {
                    "tenant_id": str(data.get("tenant_id") or "default"),
                    "user_id": str(data.get("user_id") or ""),
                    "config": self._parse_json(data.get("config_json")),
                    "binding": self._parse_json(data.get("binding_json")),
                    "last_run_at": self._format_dt(data.get("last_run_at")) or None,
                    "last_run_summary": self._parse_json(data.get("last_run_summary")) or None,
                }
            )
        return out

    async def update_run_state(
        self,
        *,
        tenant_id: str,
        user_id: str,
        summary: dict[str, Any] | None = None,
    ) -> None:
        async with get_session() as session:
            await session.execute(
                text(
                    """
                    UPDATE trade_smart_decision_config
                    SET last_run_at = NOW(),
                        last_run_summary = CAST(:summary AS jsonb)
                    WHERE tenant_id = :tenant_id AND user_id = :user_id
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "summary": json.dumps(summary or {}, ensure_ascii=False),
                },
            )
            await session.commit()

    # ── 告警 ─────────────────────────────────────────────────────

    @staticmethod
    def _row_to_alert(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row.get("id") or ""),
            "category": str(row.get("category") or "system"),
            "level": str(row.get("level") or "warn"),
            "title": str(row.get("title") or ""),
            "message": str(row.get("message") or ""),
            "task_id": row.get("task_id"),
            "journal_id": row.get("journal_id"),
            "preview_hash": row.get("preview_hash"),
            "created_at": SmartDecisionPersistence._format_dt(row.get("created_at")),
            "read_at": SmartDecisionPersistence._format_dt(row.get("read_at")) or None,
        }

    async def create_alert(
        self,
        *,
        tenant_id: str,
        user_id: str,
        category: str,
        level: str,
        title: str,
        message: str = "",
        dedupe_key: str,
        task_id: str | None = None,
        journal_id: str | None = None,
        preview_hash: str | None = None,
    ) -> dict[str, Any] | None:
        """写入告警；同一 dedupe_key 只保留一条（重复触发不刷屏）。"""
        import uuid

        alert_id = f"alt_{uuid.uuid4().hex[:16]}"
        async with get_session() as session:
            row = (
                await session.execute(
                    text(
                        """
                        INSERT INTO trade_smart_decision_alerts (
                          id, tenant_id, user_id, category, level, title, message,
                          task_id, journal_id, preview_hash, dedupe_key, created_at
                        ) VALUES (
                          :id, :tenant_id, :user_id, :category, :level, :title, :message,
                          :task_id, :journal_id, :preview_hash, :dedupe_key, NOW()
                        )
                        ON CONFLICT (tenant_id, user_id, dedupe_key) DO NOTHING
                        RETURNING *
                        """
                    ),
                    {
                        "id": alert_id,
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "category": category if category in ALERT_CATEGORIES else "system",
                        "level": level if level in {"error", "warn", "info"} else "warn",
                        "title": title[:200],
                        "message": message[:2000],
                        "task_id": task_id,
                        "journal_id": journal_id,
                        "preview_hash": preview_hash,
                        "dedupe_key": dedupe_key[:240],
                    },
                )
            ).mappings().first()
            await session.commit()
        return self._row_to_alert(dict(row)) if row else None

    async def list_alerts(
        self,
        *,
        tenant_id: str,
        user_id: str,
        limit: int = 50,
        unread_only: bool = False,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(200, int(limit or 50)))
        where = "tenant_id = :tenant_id AND user_id = :user_id"
        if unread_only:
            where += " AND read_at IS NULL"
        async with get_session(read_only=True) as session:
            rows = (
                await session.execute(
                    text(
                        f"""
                        SELECT * FROM trade_smart_decision_alerts
                        WHERE {where}
                        ORDER BY created_at DESC
                        LIMIT :limit
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id, "limit": safe_limit},
                )
            ).mappings().all()
        return [self._row_to_alert(dict(row)) for row in rows]

    async def count_unread_alerts(self, *, tenant_id: str, user_id: str) -> int:
        async with get_session(read_only=True) as session:
            cnt = (
                await session.execute(
                    text(
                        """
                        SELECT COUNT(*) FROM trade_smart_decision_alerts
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                          AND read_at IS NULL
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id},
                )
            ).scalar()
        return int(cnt or 0)

    async def stream_versions(self, *, tenant_id: str, user_id: str) -> dict[str, int]:
        """SSE 版本戳：日志 / 任务 / 告警三处的最近更新时间 + 条数。"""
        async with get_session(read_only=True) as session:
            def _sig(row: Any) -> int:
                if not row:
                    return 0
                ts = int(row.get("ts") or 0)
                cnt = int(row.get("cnt") or 0)
                return ts * 100000 + cnt

            j = (
                await session.execute(
                    text(
                        """
                        SELECT COALESCE(EXTRACT(EPOCH FROM MAX(updated_at))::bigint, 0) AS ts,
                               COUNT(*) AS cnt
                        FROM trade_smart_decision_journal
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id},
                )
            ).mappings().first()
            t = (
                await session.execute(
                    text(
                        """
                        SELECT COALESCE(EXTRACT(EPOCH FROM MAX(updated_at))::bigint, 0) AS ts,
                               COUNT(*) AS cnt
                        FROM trade_manual_execution_tasks
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id},
                )
            ).mappings().first()
            a = (
                await session.execute(
                    text(
                        """
                        SELECT COALESCE(EXTRACT(EPOCH FROM MAX(created_at))::bigint, 0) AS ts,
                               COUNT(*) FILTER (WHERE read_at IS NULL) AS cnt,
                               COUNT(*) AS total_cnt
                        FROM trade_smart_decision_alerts
                        WHERE tenant_id = :tenant_id AND user_id = :user_id
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id},
                )
            ).mappings().first()
        return {
            "journal": _sig(dict(j) if j else None),
            "tasks": _sig(dict(t) if t else None),
            "alerts": int((a or {}).get("ts") or 0) * 100000 + int((a or {}).get("total_cnt") or 0),
            "alerts_unread": int((a or {}).get("cnt") or 0),
        }

    async def mark_alerts_read(
        self,
        *,
        tenant_id: str,
        user_id: str,
        alert_ids: list[str] | None = None,
    ) -> int:
        params: dict[str, Any] = {"tenant_id": tenant_id, "user_id": user_id}
        where = "tenant_id = :tenant_id AND user_id = :user_id AND read_at IS NULL"
        if alert_ids:
            where += " AND id = ANY(:ids)"
            params["ids"] = list(alert_ids)
        async with get_session() as session:
            result = await session.execute(
                text(f"UPDATE trade_smart_decision_alerts SET read_at = NOW() WHERE {where}"),
                params,
            )
            await session.commit()
            return int(result.rowcount or 0)


    # ── 机器人：目标持仓与意图台账 ─────────────────────────────────

    async def get_robot_target(
        self, *, tenant_id: str, user_id: str, trade_date: str
    ) -> dict[str, Any] | None:
        async with get_session(read_only=True) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT * FROM trade_smart_decision_robot_targets
                            WHERE tenant_id = :tenant_id AND user_id = :user_id
                              AND trade_date = CAST(:trade_date AS DATE)
                            """
                        ),
                        {
                            "tenant_id": tenant_id,
                            "user_id": user_id,
                            "trade_date": _to_date(trade_date),
                        },
                    )
                )
                .mappings()
                .first()
            )
        if not row:
            return None
        data = dict(row)
        data["policy_json"] = self._parse_json(data.get("policy_json"))
        data["holdings_json"] = self._parse_json(data.get("holdings_json"))
        return data

    async def get_latest_robot_target(
        self, *, tenant_id: str, user_id: str, before_date: str | None = None
    ) -> dict[str, Any] | None:
        """取最近一份目标组合（可限定 trade_date < before_date），用于继承持仓目标金额。"""
        cond = "tenant_id = :tenant_id AND user_id = :user_id"
        params: dict[str, Any] = {"tenant_id": tenant_id, "user_id": user_id}
        if before_date:
            cond += " AND trade_date < CAST(:before_date AS DATE)"
            params["before_date"] = _to_date(before_date)
        async with get_session(read_only=True) as session:
            row = (
                (
                    await session.execute(
                        text(
                            f"""
                            SELECT * FROM trade_smart_decision_robot_targets
                            WHERE {cond}
                            ORDER BY trade_date DESC
                            LIMIT 1
                            """
                        ),
                        params,
                    )
                )
                .mappings()
                .first()
            )
        if not row:
            return None
        data = dict(row)
        data["policy_json"] = self._parse_json(data.get("policy_json"))
        data["holdings_json"] = self._parse_json(data.get("holdings_json"))
        return data

    async def save_robot_target(
        self,
        *,
        tenant_id: str,
        user_id: str,
        trade_date: str,
        model_id: str,
        run_id: str,
        strategy_id: str,
        regime: str,
        target_exposure: float,
        policy: dict[str, Any],
        holdings: list[dict[str, Any]],
    ) -> None:
        async with get_session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO trade_smart_decision_robot_targets (
                        tenant_id, user_id, trade_date, model_id, run_id, strategy_id,
                        regime, target_exposure, policy_json, holdings_json, updated_at
                    ) VALUES (
                        :tenant_id, :user_id, CAST(:trade_date AS DATE), :model_id, :run_id, :strategy_id,
                        :regime, :target_exposure, CAST(:policy AS JSONB), CAST(:holdings AS JSONB), NOW()
                    )
                    ON CONFLICT (tenant_id, user_id, trade_date) DO UPDATE SET
                        model_id = EXCLUDED.model_id,
                        run_id = EXCLUDED.run_id,
                        strategy_id = EXCLUDED.strategy_id,
                        regime = EXCLUDED.regime,
                        target_exposure = EXCLUDED.target_exposure,
                        policy_json = EXCLUDED.policy_json,
                        holdings_json = EXCLUDED.holdings_json,
                        updated_at = NOW()
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "trade_date": _to_date(trade_date),
                    "model_id": model_id,
                    "run_id": run_id,
                    "strategy_id": strategy_id,
                    "regime": regime,
                    "target_exposure": float(target_exposure or 0.0),
                    "policy": json.dumps(policy or {}, ensure_ascii=False),
                    "holdings": json.dumps(holdings or [], ensure_ascii=False),
                },
            )
            await session.commit()

    async def list_robot_intents(
        self, *, tenant_id: str, user_id: str, trade_date: str
    ) -> list[dict[str, Any]]:
        async with get_session(read_only=True) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT i.*, t.status AS task_status
                            FROM trade_smart_decision_robot_intents i
                            LEFT JOIN trade_manual_execution_tasks t
                              ON t.task_id = i.task_id
                            WHERE i.tenant_id = :tenant_id AND i.user_id = :user_id
                              AND i.trade_date = CAST(:trade_date AS DATE)
                            ORDER BY i.created_at ASC
                            """
                        ),
                        {
                            "tenant_id": tenant_id,
                            "user_id": user_id,
                            "trade_date": _to_date(trade_date),
                        },
                    )
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    async def list_robot_tasks(
        self, *, tenant_id: str, user_id: str, limit: int = 10
    ) -> list[dict[str, Any]]:
        """最近机器人自动任务（task_source='smart_decision_robot'）。"""
        async with get_session(read_only=True) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT task_id, status, error_message,
                                   order_count, success_count, failed_count,
                                   request_json->'robot_meta'->>'purpose' AS purpose,
                                   request_json->'execution_plan'->'summary' AS summary,
                                   created_at, updated_at
                            FROM trade_manual_execution_tasks
                            WHERE tenant_id = :tenant_id AND user_id = :user_id
                              AND task_source = 'smart_decision_robot'
                            ORDER BY created_at DESC
                            LIMIT :limit
                            """
                        ),
                        {
                            "tenant_id": tenant_id,
                            "user_id": user_id,
                            "limit": max(1, min(50, int(limit))),
                        },
                    )
                )
                .mappings()
                .all()
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["summary"] = self._parse_json(item.get("summary")) or {}
            if item.get("created_at") is not None and hasattr(item["created_at"], "isoformat"):
                item["created_at"] = item["created_at"].isoformat()
            if item.get("updated_at") is not None and hasattr(item["updated_at"], "isoformat"):
                item["updated_at"] = item["updated_at"].isoformat()
            out.append(item)
        return out

    async def add_robot_intents(
        self,
        *,
        tenant_id: str,
        user_id: str,
        trade_date: str,
        purpose: str,
        orders: list[dict[str, Any]],
        task_id: str,
        note: str = "",
    ) -> int:
        inserted = 0
        async with get_session() as session:
            for order in orders or []:
                dedup_key = str(order.get("dedup_key") or "").strip()
                if not dedup_key:
                    continue
                result = await session.execute(
                    text(
                        """
                        INSERT INTO trade_smart_decision_robot_intents (
                            id, tenant_id, user_id, trade_date, purpose, symbol, side,
                            quantity, price, notional, dedup_key, task_id, status, note
                        ) VALUES (
                            :id, :tenant_id, :user_id, CAST(:trade_date AS DATE), :purpose, :symbol, :side,
                            :quantity, :price, :notional, :dedup_key, :task_id, 'submitted', :note
                        )
                        ON CONFLICT (tenant_id, user_id, dedup_key) DO NOTHING
                        """
                    ),
                    {
                        "id": f"rint_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}_{symbol_safe(order.get('symbol'))}",
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "trade_date": _to_date(trade_date),
                        "purpose": purpose,
                        "symbol": str(order.get("symbol") or "").strip().upper(),
                        "side": str(order.get("side") or "").strip().upper(),
                        "quantity": int(order.get("quantity") or 0),
                        "price": float(order.get("price") or 0.0),
                        "notional": float(order.get("estimated_notional") or 0.0),
                        "dedup_key": dedup_key,
                        "task_id": task_id,
                        "note": (note or "")[:300],
                    },
                )
                inserted += int(result.rowcount or 0)
            await session.commit()
        return inserted


def symbol_safe(value: Any) -> str:
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())[:16] or "X"


smart_decision_persistence = SmartDecisionPersistence()
