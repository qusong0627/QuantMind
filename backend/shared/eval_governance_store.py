"""评估治理存储（P2-3）：风险分级 / 独立验证 / 审批 / 年审 / 急停。

表由 ``upgrade_v1.2.0.sql`` 建；本模块再做一次幂等自愈（API 独立启动时也能用）。
所有状态变更写 ``eval_governance_events``（append-only，触发器兜底）。

状态机：draft → validated → approved → production；任意 → de_risked / retired；
急停是独立布尔位（可随时开关，不改变 status）。``next_review_at`` 到期由
读取侧折算 ``review_due=True``（不自动降级，但阻止 promote）。
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any

logger = logging.getLogger(__name__)

_CREATE_TABLES = (
    """
CREATE TABLE IF NOT EXISTS eval_governance_objects (
    object_type     VARCHAR(32) NOT NULL,
    object_id       VARCHAR(128) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    risk_tier       VARCHAR(8) NOT NULL DEFAULT 'T2'
                    CHECK (risk_tier IN ('T1', 'T2', 'T3')),
    status          VARCHAR(24) NOT NULL DEFAULT 'draft'
                    CHECK (status IN ('draft', 'validated', 'approved', 'production',
                                      'de_risked', 'review_due', 'retired')),
    owner           VARCHAR(128),
    validator       VARCHAR(128),
    approved_by     VARCHAR(128),
    approved_at     TIMESTAMPTZ,
    next_review_at  DATE,
    kill_switch     BOOLEAN NOT NULL DEFAULT FALSE,
    change_seq      INTEGER NOT NULL DEFAULT 1,
    note            TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (object_type, object_id, tenant_id)
)
""",
    """
CREATE TABLE IF NOT EXISTS eval_governance_events (
    event_id        BIGSERIAL PRIMARY KEY,
    object_type     VARCHAR(32) NOT NULL,
    object_id       VARCHAR(128) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    event_type      VARCHAR(48) NOT NULL,
    from_status     VARCHAR(24),
    to_status       VARCHAR(24),
    actor           VARCHAR(128) NOT NULL,
    reason          TEXT,
    payload         JSONB NOT NULL DEFAULT '{}'::jsonb,
    at              TIMESTAMPTZ NOT NULL DEFAULT now()
)
""",
    "CREATE INDEX IF NOT EXISTS idx_eval_governance_status "
    "ON eval_governance_objects (status, risk_tier, next_review_at)",
    "CREATE INDEX IF NOT EXISTS idx_eval_governance_events_object "
    "ON eval_governance_events (object_type, object_id, at DESC)",
)

# 函数体含分号，必须整段执行（不能被 naive split 切开）
_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION eval_governance_events_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' OR TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'eval_governance_events is append-only';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

_TRIGGER_SQL = """
DROP TRIGGER IF EXISTS trg_eval_governance_events_append_only
    ON eval_governance_events;
CREATE TRIGGER trg_eval_governance_events_append_only
    BEFORE UPDATE OR DELETE ON eval_governance_events
    FOR EACH ROW EXECUTE FUNCTION eval_governance_events_append_only()
"""

# 合法状态迁移（from → allowed to）
TRANSITIONS = {
    "draft": {"validated", "de_risked", "retired"},
    "validated": {"approved", "de_risked", "retired"},
    "approved": {"production", "de_risked", "retired"},
    "production": {"de_risked", "retired"},
    "de_risked": {"validated", "retired"},
    "review_due": {"validated", "de_risked", "retired"},
    "retired": set(),
}
DEFAULT_REVIEW_DAYS = 365


class GovernanceError(ValueError):
    """治理操作非法（状态迁移/角色/参数）。"""


def _as_date(value: Any) -> date | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


async def ensure_tables() -> bool:
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    try:
        async with get_session() as session:
            await session.execute(_text("SET LOCAL lock_timeout = '3s'"))
            for stmt in _CREATE_TABLES:
                await session.execute(_text(stmt))
            await session.execute(_text(_FUNCTION_SQL))
            # DROP TRIGGER + CREATE TRIGGER 分两句执行（中间无并发风险：DDL 在同一事务）
            drop_stmt, create_stmt = (
                s.strip() for s in _TRIGGER_SQL.split(";") if s.strip()
            )
            await session.execute(_text(drop_stmt))
            await session.execute(_text(create_stmt))
            await session.commit()
        return True
    except Exception as exc:  # noqa: BLE001 — 不阻断读取；写操作会显式失败
        logger.warning("[EvalGovernance] 建表失败（不阻断读取）: %s", exc)
        return False


def _row_to_dict(row: Any) -> dict[str, Any]:
    data = dict(row)
    for key in ("approved_at",):
        if data.get(key) is not None and hasattr(data[key], "isoformat"):
            data[key] = data[key].isoformat()
    for key in ("next_review_at",):
        if data.get(key) is not None and hasattr(data[key], "isoformat"):
            data[key] = data[key].isoformat()
    data["review_due"] = bool(
        data.get("next_review_at")
        and str(data["next_review_at"]) <= date.today().isoformat()
    )
    return data


async def get_object(
    object_type: str, object_id: str, *, tenant_id: str = "default"
) -> dict[str, Any] | None:
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    async with get_session(read_only=True) as session:
        row = (
            await session.execute(
                _text(
                    "SELECT * FROM eval_governance_objects "
                    "WHERE object_type=:ot AND object_id=:oid AND tenant_id=:t"
                ),
                {"ot": object_type, "oid": object_id, "t": tenant_id},
            )
        ).mappings().first()
    return _row_to_dict(row) if row else None


async def list_objects(
    *,
    tenant_id: str = "default",
    object_type: str | None = None,
    status: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    where = ["tenant_id = :t"]
    params: dict[str, Any] = {"t": tenant_id, "n": max(1, int(limit))}
    if object_type:
        where.append("object_type = :ot")
        params["ot"] = object_type
    if status:
        where.append("status = :st")
        params["st"] = status
    async with get_session(read_only=True) as session:
        rows = (
            await session.execute(
                _text(
                    "SELECT * FROM eval_governance_objects WHERE "
                    + " AND ".join(where)
                    + " ORDER BY updated_at DESC LIMIT :n"
                ),
                params,
            )
        ).mappings().all()
    return [_row_to_dict(r) for r in rows]


async def append_event(
    *,
    object_type: str,
    object_id: str,
    tenant_id: str,
    event_type: str,
    from_status: str | None,
    to_status: str | None,
    actor: str,
    reason: str | None,
    payload: dict[str, Any] | None = None,
    session: Any | None = None,
) -> None:
    from sqlalchemy import text as _text

    sql = _text(
        "INSERT INTO eval_governance_events "
        "(object_type, object_id, tenant_id, event_type, from_status, to_status, "
        "actor, reason, payload) VALUES "
        "(:ot, :oid, :t, :et, :fs, :ts, :actor, :reason, CAST(:payload AS jsonb))"
    )
    params = {
        "ot": object_type,
        "oid": object_id,
        "t": tenant_id,
        "et": event_type,
        "fs": from_status,
        "ts": to_status,
        "actor": actor,
        "reason": reason,
        "payload": json.dumps(payload or {}, ensure_ascii=False),
    }
    if session is not None:
        await session.execute(sql, params)
        return
    from backend.shared.database_manager_v2 import get_session

    async with get_session() as own:
        await own.execute(sql, params)
        await own.commit()


async def upsert_object(
    *,
    object_type: str,
    object_id: str,
    tenant_id: str = "default",
    risk_tier: str | None = None,
    owner: str | None = None,
    validator: str | None = None,
    next_review_at: Any = None,
    note: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """创建或更新治理对象（不直接改 status，状态迁移走专用函数）。"""
    await ensure_tables()
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    current = await get_object(object_type, object_id, tenant_id=tenant_id)
    review = _as_date(next_review_at)
    tier = str(risk_tier or (current or {}).get("risk_tier") or "T2").upper()
    if tier not in {"T1", "T2", "T3"}:
        raise GovernanceError(f"risk_tier 非法: {risk_tier!r}")
    async with get_session() as session:
        row = (
            await session.execute(
                _text(
                    "INSERT INTO eval_governance_objects "
                    "(object_type, object_id, tenant_id, risk_tier, owner, validator, "
                    "next_review_at, note, change_seq, updated_at) "
                    "VALUES (:ot, :oid, :t, :tier, :owner, :validator, "
                    "COALESCE(CAST(:review AS date), CURRENT_DATE + 365), :note, 1, now()) "
                    "ON CONFLICT (object_type, object_id, tenant_id) DO UPDATE SET "
                    "risk_tier=EXCLUDED.risk_tier, "
                    "owner=COALESCE(EXCLUDED.owner, eval_governance_objects.owner), "
                    "validator=COALESCE(EXCLUDED.validator, eval_governance_objects.validator), "
                    "next_review_at=COALESCE(CAST(:review AS date), eval_governance_objects.next_review_at), "
                    "note=COALESCE(EXCLUDED.note, eval_governance_objects.note), "
                    "change_seq=eval_governance_objects.change_seq + 1, updated_at=now() "
                    "RETURNING *"
                ),
                {
                    "ot": object_type,
                    "oid": object_id,
                    "t": tenant_id,
                    "tier": tier,
                    "owner": owner,
                    "validator": validator,
                    "review": review,
                    "note": note,
                },
            )
        ).mappings().first()
        await append_event(
            object_type=object_type,
            object_id=object_id,
            tenant_id=tenant_id,
            event_type="upsert",
            from_status=(current or {}).get("status"),
            to_status=row["status"] if row else None,
            actor=actor,
            reason=note,
            payload={"risk_tier": tier, "owner": owner, "validator": validator},
            session=session,
        )
        await session.commit()
    return _row_to_dict(row) if row else {}


async def transition(
    *,
    object_type: str,
    object_id: str,
    to_status: str,
    actor: str,
    tenant_id: str = "default",
    reason: str | None = None,
    approvals: list[str] | None = None,
) -> dict[str, Any]:
    """状态迁移（校验合法迁移与角色）。"""
    await ensure_tables()
    current = await get_object(object_type, object_id, tenant_id=tenant_id)
    if not current:
        raise GovernanceError("治理对象不存在，请先 upsert（分级/owner/validator）")
    from_status = str(current.get("status") or "draft")
    allowed = TRANSITIONS.get(from_status, set())
    if to_status not in allowed:
        raise GovernanceError(f"非法状态迁移：{from_status} → {to_status}")
    if to_status == "validated":
        validator = str(current.get("validator") or "")
        owner = str(current.get("owner") or "")
        if not validator:
            raise GovernanceError("未指定 validator，不能提交独立验证")
        if validator and owner and validator == owner:
            raise GovernanceError("validator 不能与 owner 相同（独立验证）")
    if to_status == "approved":
        from backend.shared.eval_governance import required_approvals

        required = set(required_approvals(current.get("risk_tier") or "T2"))
        given = set(approvals or [])
        given.add(actor)
        missing = sorted(required - given)
        if missing:
            raise GovernanceError(f"审批角色不足：{missing}")
    if to_status == "production" and current.get("kill_switch"):
        raise GovernanceError("急停开关开启中，不能进入 production")
    return await _apply_transition(
        object_type=object_type,
        object_id=object_id,
        tenant_id=tenant_id,
        from_status=from_status,
        to_status=to_status,
        actor=actor,
        reason=reason,
    )


async def _apply_transition(
    *,
    object_type: str,
    object_id: str,
    tenant_id: str,
    from_status: str,
    to_status: str,
    actor: str,
    reason: str | None,
) -> dict[str, Any]:
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    async with get_session() as session:
        row = (
            await session.execute(
                _text(
                    "UPDATE eval_governance_objects SET status=:st, "
                    "approved_by=CASE WHEN :is_approved THEN :actor "
                    "ELSE approved_by END, "
                    "approved_at=CASE WHEN :is_approved THEN now() "
                    "ELSE approved_at END, "
                    "change_seq=change_seq+1, updated_at=now() "
                    "WHERE object_type=:ot AND object_id=:oid AND tenant_id=:t "
                    "RETURNING *"
                ),
                {
                    "st": to_status,
                    "is_approved": to_status == "approved",
                    "actor": actor,
                    "ot": object_type,
                    "oid": object_id,
                    "t": tenant_id,
                },
            )
        ).mappings().first()
        await append_event(
            object_type=object_type,
            object_id=object_id,
            tenant_id=tenant_id,
            event_type=f"status:{to_status}",
            from_status=from_status,
            to_status=to_status,
            actor=actor,
            reason=reason,
            session=session,
        )
        await session.commit()
    return _row_to_dict(row) if row else {}


async def set_kill_switch(
    *,
    object_type: str,
    object_id: str,
    enabled: bool,
    actor: str,
    tenant_id: str = "default",
    reason: str | None = None,
) -> dict[str, Any]:
    """急停开关（双人解除由调用方传 approvals 判定；此处记录 actor）。"""
    await ensure_tables()
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    current = await get_object(object_type, object_id, tenant_id=tenant_id)
    if not current:
        raise GovernanceError("治理对象不存在")
    async with get_session() as session:
        row = (
            await session.execute(
                _text(
                    "UPDATE eval_governance_objects SET kill_switch=:enabled, "
                    "change_seq=change_seq+1, updated_at=now() "
                    "WHERE object_type=:ot AND object_id=:oid AND tenant_id=:t "
                    "RETURNING *"
                ),
                {
                    "enabled": bool(enabled),
                    "ot": object_type,
                    "oid": object_id,
                    "t": tenant_id,
                },
            )
        ).mappings().first()
        await append_event(
            object_type=object_type,
            object_id=object_id,
            tenant_id=tenant_id,
            event_type="kill_switch_on" if enabled else "kill_switch_off",
            from_status=current.get("status"),
            to_status=current.get("status"),
            actor=actor,
            reason=reason,
            session=session,
        )
        await session.commit()
    return _row_to_dict(row) if row else {}


async def has_recent_event(
    *,
    object_type: str,
    object_id: str,
    event_type: str,
    tenant_id: str = "default",
    hours: int = 20,
) -> bool:
    """同一对象/事件类型在窗口内是否已记录（SLO 每日扫描去重）。"""
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    try:
        async with get_session(read_only=True) as session:
            row = (
                await session.execute(
                    _text(
                        "SELECT 1 FROM eval_governance_events "
                        "WHERE object_type=:ot AND object_id=:oid AND tenant_id=:t "
                        "AND event_type=:et AND at >= now() - (CAST(:hours AS text) || ' hours')::interval "
                        "LIMIT 1"
                    ),
                    {
                        "ot": object_type,
                        "oid": object_id,
                        "t": tenant_id,
                        "et": event_type,
                        "hours": str(int(hours)),
                    },
                )
            ).first()
        return row is not None
    except Exception as exc:  # noqa: BLE001 — 去重查询失败按「未记录」继续
        logger.warning("[EvalGovernance] recent event 查询失败: %s", exc)
        return False


async def list_events(
    *,
    object_type: str,
    object_id: str,
    tenant_id: str = "default",
    limit: int = 200,
) -> list[dict[str, Any]]:
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    async with get_session(read_only=True) as session:
        rows = (
            await session.execute(
                _text(
                    "SELECT * FROM eval_governance_events "
                    "WHERE object_type=:ot AND object_id=:oid AND tenant_id=:t "
                    "ORDER BY at DESC LIMIT :n"
                ),
                {
                    "ot": object_type,
                    "oid": object_id,
                    "t": tenant_id,
                    "n": max(1, int(limit)),
                },
            )
        ).mappings().all()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if item.get("at") is not None and hasattr(item["at"], "isoformat"):
            item["at"] = item["at"].isoformat()
        out.append(item)
    return out


async def governance_state(
    object_type: str, object_id: str, *, tenant_id: str = "default"
) -> dict[str, Any]:
    """评分卡 inputs_version.governance 的读取面（缺省为空 dict）。"""
    try:
        return await get_object(object_type, object_id, tenant_id=tenant_id) or {}
    except Exception as exc:  # noqa: BLE001 — 治理缺省不阻断评分
        logger.warning("[EvalGovernance] 状态读取失败: %s", exc)
        return {}
