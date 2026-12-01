"""eval_scores 契约（T-P4-05b）：评分结果唯一落表——自愈迁移安全三纪律。

表结构（设计《评估与打分体系》§四）：对象类型/对象ID/日期/维度明细 JSONB/总分/评级/
置信/输入版本；UNIQUE(object_type, object_id, snapshot_date, tenant_id, user_id) 保幂等。

迁移纪律（同 signal/order/ledger 契约）：information_schema/to_regclass 预检 → 零 DDL
快路径；仅缺表才 CREATE（lock_timeout=3s）；异常不阻断业务。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_EVAL_SCORES_COLUMNS: dict[str, str] = {
    "object_type": "VARCHAR(32)",
    "object_id": "VARCHAR(128)",
    "snapshot_date": "DATE",
    "tenant_id": "VARCHAR(64)",
    "user_id": "VARCHAR(64)",
    "score": "DOUBLE PRECISION",
    "grade": "VARCHAR(8)",
    "low_confidence": "BOOLEAN",
    "red_line_failed": "JSONB",
    "dimensions": "JSONB",
    "inputs_version": "JSONB",
    "policy_version": "VARCHAR(32)",
    "action": "VARCHAR(16)",
    "action_reason": "JSONB",
    "created_at": "TIMESTAMPTZ",
}

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS eval_scores (
    id SERIAL PRIMARY KEY,
    object_type VARCHAR(32) NOT NULL,
    object_id VARCHAR(128) NOT NULL,
    snapshot_date DATE NOT NULL,
    tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id VARCHAR(64) NOT NULL DEFAULT '',
    score DOUBLE PRECISION,
    grade VARCHAR(8),
    low_confidence BOOLEAN NOT NULL DEFAULT FALSE,
    red_line_failed JSONB NOT NULL DEFAULT '[]'::jsonb,
    dimensions JSONB NOT NULL DEFAULT '{}'::jsonb,
    inputs_version JSONB NOT NULL DEFAULT '{}'::jsonb,
    policy_version VARCHAR(32),
    action VARCHAR(16),
    action_reason JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (object_type, object_id, snapshot_date, tenant_id, user_id)
)
"""

# 已存在旧表时补列（自愈；与 upgrade_v1.2.0.sql 同口径）
_ADD_COLUMNS_SQL = (
    "ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS policy_version VARCHAR(32)",
    "ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS action VARCHAR(16)",
    "ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS action_reason JSONB NOT NULL DEFAULT '{}'::jsonb",
)
# 进程内只补一次列（每张卡每条 save 都 ALTER 会拖慢 EOD 批量）
_COLUMNS_READY = False


def decide_eval_action(
    *,
    object_type: str,
    object_id: str,
    score: float | None,
    grade: str | None,
    low_confidence: bool,
    red_line_failed: list[str],
    inputs_version: dict,
) -> dict:
    """唯一动作执行点（写入侧）：从评分卡结果推导 action。

    调用方不得自行传 action——所有评分卡经 ``save_eval_score`` 落表时统一计算。
    """
    from backend.shared.eval_governance import decide_action

    inputs = inputs_version or {}
    audit = inputs.get("audit") or {}
    health = inputs.get("health") or {}
    governance = inputs.get("governance") or {}
    return decide_action(
        object_type=object_type,
        score=score,
        grade=grade,
        red_line_failed=red_line_failed,
        low_confidence=low_confidence,
        audit_blocked=bool(audit.get("blocked") or inputs.get("audit_blocked")),
        health_verdict=health.get("verdict"),
        risk_tier=governance.get("risk_tier"),
        kill_switch=bool(governance.get("kill_switch")),
        review_due=bool(governance.get("review_due")),
        slo_breach=bool(governance.get("slo_breach")),
        approvals=governance.get("approvals"),
    )


async def ensure_eval_scores_table_async() -> bool:
    """自愈创建 eval_scores（存在 + 列已补齐 → 零 DDL 快路径；失败仅告警不抛出）。"""
    global _COLUMNS_READY
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    try:
        async with get_session(read_only=True) as session:
            exists = (
                await session.execute(_text("SELECT to_regclass('public.eval_scores')"))
            ).scalar()
        if exists is not None:
            if _COLUMNS_READY:
                return True
            # 旧表补列（幂等；与 upgrade_v1.2.0.sql 同口径，进程内只做一次）
            async with get_session() as session:
                await session.execute(_text("SET LOCAL lock_timeout = '3s'"))
                for stmt in _ADD_COLUMNS_SQL:
                    await session.execute(_text(stmt))
                await session.commit()
            _COLUMNS_READY = True
            return True
        async with get_session() as session:
            await session.execute(_text("SET LOCAL lock_timeout = '3s'"))
            await session.execute(_text(_CREATE_SQL))
            for stmt in _ADD_COLUMNS_SQL:
                await session.execute(_text(stmt))
            await session.commit()
        _COLUMNS_READY = True
        logger.info("[EvalContract] eval_scores 表已创建")
        return True
    except Exception as exc:  # noqa: BLE001 - 不阻断业务
        logger.warning("[EvalContract] eval_scores 自愈失败（不阻断）: %s", exc)
        return False


async def save_eval_score(
    *,
    object_type: str,
    object_id: str,
    snapshot_date: str,
    score: float | None,
    grade: str | None,
    low_confidence: bool,
    red_line_failed: list[str],
    dimensions: dict,
    inputs_version: dict,
    tenant_id: str = "default",
    user_id: str = "",
    gate: dict | None = None,
) -> bool:
    """幂等落表（UNIQUE 冲突 → 更新），失败仅告警。

    ``gate`` 是评分卡合成后的闸门字段（grade_cap/cap_reasons/missing_core_dims/
    missing_weight_ratio/confidence_level/audit_blocked）；写入 ``inputs_version.evidence_gate``，
    前端据此解释「为什么不是 A」。
    """
    import json

    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    if not await ensure_eval_scores_table_async():
        return False
    if gate:
        inputs_version = {
            **(inputs_version or {}),
            "evidence_gate": {
                key: gate.get(key)
                for key in (
                    "score",
                    "raw_score",
                    "grade",
                    "grade_cap",
                    "cap_reasons",
                    "gate_capped",
                    "missing_dims",
                    "missing_core_dims",
                    "missing_weight_ratio",
                    "confidence_level",
                    "audit_blocked",
                )
            },
        }
    from datetime import date as _date_cls

    try:
        bound_date = (
            snapshot_date
            if isinstance(snapshot_date, _date_cls)
            else _date_cls.fromisoformat(str(snapshot_date))
        )
    except ValueError:
        logger.warning("[EvalContract] snapshot_date 非法: %r", snapshot_date)
        return False
    try:
        inputs_for_action = dict(inputs_version or {})
        if not inputs_for_action.get("governance"):
            try:
                from backend.shared.eval_governance_store import governance_state

                inputs_for_action["governance"] = await governance_state(
                    object_type, object_id, tenant_id=tenant_id
                )
            except Exception as exc:  # noqa: BLE001 — 治理读取失败不阻断评分
                logger.warning("[EvalContract] governance 状态读取失败: %s", exc)
        decision = decide_eval_action(
            object_type=object_type,
            object_id=object_id,
            score=score,
            grade=grade,
            low_confidence=low_confidence,
            red_line_failed=red_line_failed,
            inputs_version=inputs_for_action,
        )
    except Exception as exc:  # noqa: BLE001 — 动作推导失败不阻断评分落表
        logger.warning("[EvalContract] action 推导失败（不阻断）: %s", exc)
        decision = {
            "action": "watch",
            "policy_version": "eval-governance-v1",
            "reasons": [f"action 推导失败: {exc}"],
        }
    try:
        async with get_session() as session:
            await session.execute(
                _text(
                    "INSERT INTO eval_scores (object_type, object_id, snapshot_date, "
                    "tenant_id, user_id, score, grade, low_confidence, red_line_failed, "
                    "dimensions, inputs_version, policy_version, action, action_reason) VALUES "
                    "(:ot, :oid, :d, :tid, :uid, :score, :grade, :lc, "
                    "CAST(:rlf AS jsonb), CAST(:dims AS jsonb), CAST(:ver AS jsonb), "
                    ":pv, :action, CAST(:reason AS jsonb)) "
                    "ON CONFLICT (object_type, object_id, snapshot_date, tenant_id, user_id) "
                    "DO UPDATE SET score=EXCLUDED.score, grade=EXCLUDED.grade, "
                    "low_confidence=EXCLUDED.low_confidence, red_line_failed=EXCLUDED.red_line_failed, "
                    "dimensions=EXCLUDED.dimensions, inputs_version=EXCLUDED.inputs_version, "
                    "policy_version=EXCLUDED.policy_version, action=EXCLUDED.action, "
                    "action_reason=EXCLUDED.action_reason, created_at=now()"
                ),
                {
                    "ot": object_type,
                    "oid": object_id,
                    "d": bound_date,
                    "tid": tenant_id,
                    "uid": user_id,
                    "score": score,
                    "grade": grade,
                    "lc": bool(low_confidence),
                    "rlf": json.dumps(red_line_failed, ensure_ascii=False),
                    "dims": json.dumps(dimensions, ensure_ascii=False, default=str),
                    "ver": json.dumps(inputs_version, ensure_ascii=False, default=str),
                    "pv": decision.get("policy_version"),
                    "action": decision.get("action"),
                    "reason": json.dumps(decision, ensure_ascii=False, default=str),
                },
            )
            await session.commit()
        return True
    except Exception as exc:  # noqa: BLE001 - 不阻断
        logger.warning("[EvalContract] eval_scores 写入失败（不阻断）: %s", exc)
        return False
