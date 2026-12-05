"""决策日志：append-only 落库 + JSONL 影子兜底（P0）。

机构纪律：
- 一条决策一行，永不 UPDATE/DELETE（DB 触发器强制）；
- 记录必须包含：模型/规则版本、输入文章、证据、评分组件；
- DB 不可用时降级写 JSONL 并告警，不阻断新闻主流程。

表由 ``upgrade_v1.4.0.sql`` 建；``ensure_decision_log_tables_async`` 负责启动自愈。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from backend.shared.news_event_contract import (
    DECISION_LOG_SCHEMA_VERSION,
    validate_decision_record,
)

logger = logging.getLogger("news.decision_log")

TABLE = "news_decision_log"

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS news_decision_log (
    decision_id TEXT PRIMARY KEY,
    as_of TIMESTAMPTZ NOT NULL,
    market VARCHAR(8) NOT NULL DEFAULT 'CN',
    instrument VARCHAR(32) NOT NULL,
    action VARCHAR(24) NOT NULL,
    level VARCHAR(12) NOT NULL,
    confidence DOUBLE PRECISION,
    event_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    input_article_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    score_components JSONB NOT NULL DEFAULT '{}'::jsonb,
    model_versions JSONB NOT NULL DEFAULT '{}'::jsonb,
    evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
    latency_ms INTEGER,
    schema_version VARCHAR(32) NOT NULL DEFAULT 'news_decision_log.v1',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""

_CREATE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_news_decision_log_as_of "
    "ON news_decision_log (as_of DESC)"
)

_CREATE_TRIGGER_FN_SQL = """
CREATE OR REPLACE FUNCTION news_decision_log_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' OR TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'news_decision_log is append-only';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

_DROP_TRIGGER_SQL = (
    "DROP TRIGGER IF EXISTS trg_news_decision_log_append_only "
    "ON news_decision_log"
)

_CREATE_TRIGGER_SQL = """
CREATE TRIGGER trg_news_decision_log_append_only
    BEFORE UPDATE OR DELETE ON news_decision_log
    FOR EACH ROW EXECUTE FUNCTION news_decision_log_append_only()
"""

_DDL_STATEMENTS = (
    _CREATE_TABLE_SQL,
    _CREATE_INDEX_SQL,
    _CREATE_TRIGGER_FN_SQL,
    _DROP_TRIGGER_SQL,
    _CREATE_TRIGGER_SQL,
)

_INSERT_SQL = """
INSERT INTO news_decision_log (
    decision_id, as_of, market, instrument, action, level, confidence,
    event_ids, input_article_ids, score_components, model_versions,
    evidence, latency_ms, schema_version
) VALUES (
    :decision_id, CAST(:as_of AS TIMESTAMPTZ), :market, :instrument,
    :action, :level, :confidence,
    CAST(:event_ids AS JSONB), CAST(:input_article_ids AS JSONB),
    CAST(:score_components AS JSONB), CAST(:model_versions AS JSONB),
    CAST(:evidence AS JSONB), :latency_ms, :schema_version
)
ON CONFLICT (decision_id) DO NOTHING
"""

_INSERT_SYNC_SQL = """
INSERT INTO news_decision_log (
    decision_id, as_of, market, instrument, action, level, confidence,
    event_ids, input_article_ids, score_components, model_versions,
    evidence, latency_ms, schema_version
) VALUES (
    %(decision_id)s, %(as_of)s::timestamptz, %(market)s, %(instrument)s,
    %(action)s, %(level)s, %(confidence)s, %(event_ids)s,
    %(input_article_ids)s, %(score_components)s, %(model_versions)s,
    %(evidence)s, %(latency_ms)s, %(schema_version)s
)
ON CONFLICT (decision_id) DO NOTHING
"""


def _market_of_code(code: str) -> str:
    raw = str(code or "").strip().upper()
    if not raw:
        return "UNKNOWN"
    if raw.endswith(".HK") or raw.startswith("HK") or (
        raw.isdigit() and len(raw) in (4, 5)
    ):
        return "HK"
    if (
        raw.endswith((".SH", ".SZ", ".BJ"))
        or raw.startswith(("SH", "SZ", "BJ"))
        or (raw.isdigit() and len(raw) == 6)
    ):
        return "CN"
    if any(ch.isalpha() for ch in raw) and not raw[:2].isalpha():
        return "US"
    if raw.isalpha():
        return "US"
    return "UNKNOWN"


def build_decision_record(
    decision: Any,
    *,
    market: str | None = None,
    event_ids: Sequence[str] = (),
    input_article_ids: Sequence[str] = (),
    score_components: Mapping[str, Any] | None = None,
    model_versions: Mapping[str, str] | None = None,
    evidence: Sequence[Mapping[str, Any]] = (),
    latency_ms: int | None = None,
) -> dict[str, Any]:
    """从 ``NewsDecision``（或等值 mapping）构造 append-only 记录。

    这里只做字段搬运，不重新判定决策。
    """
    if isinstance(decision, Mapping):
        payload = dict(decision)
    elif hasattr(decision, "to_dict"):
        payload = dict(decision.to_dict())
    else:
        raise TypeError("decision must be NewsDecision or mapping")

    code = str(payload.get("code") or payload.get("instrument") or "")
    components = dict(score_components or {})
    if not components:
        components = {
            "pre5": payload.get("pre5"),
            "pre5_bucket": payload.get("pre5_bucket"),
            "source_quality": payload.get("source_quality"),
            "cluster_size": payload.get("cluster_size"),
            "echo_count": payload.get("echo_count"),
            "n_sources": payload.get("n_sources"),
            "source_hhi": payload.get("source_hhi"),
            "reason_code": payload.get("reason_code"),
        }
    versions = {"decision": "news_decision.v1"}
    versions.update(dict(model_versions or {}))

    return {
        "decision_id": str(payload.get("decision_id") or ""),
        "as_of": str(payload.get("as_of") or ""),
        "market": str(market or _market_of_code(code)),
        "instrument": code,
        "action": str(payload.get("action") or ""),
        "level": str(payload.get("decision") or payload.get("level") or ""),
        "confidence": payload.get("confidence"),
        "event_ids": list(event_ids),
        "input_article_ids": list(input_article_ids),
        "score_components": components,
        "model_versions": versions,
        "evidence": [dict(x) for x in evidence],
        "latency_ms": latency_ms,
        "schema_version": DECISION_LOG_SCHEMA_VERSION,
    }


def append_decision_file(record: Mapping[str, Any], path: str | Path) -> Path:
    """JSONL 兜底：DB 不可用/影子验证时写本地文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(record), ensure_ascii=False) + "\n")
    return target


def _record_params(record: Mapping[str, Any]) -> dict[str, Any]:
    doc = dict(record)
    return {
        "decision_id": doc["decision_id"],
        "as_of": doc["as_of"],
        "market": doc.get("market") or "CN",
        "instrument": doc["instrument"],
        "action": doc["action"],
        "level": doc["level"],
        "confidence": doc.get("confidence"),
        "event_ids": list(doc.get("event_ids") or []),
        "input_article_ids": list(doc.get("input_article_ids") or []),
        "score_components": dict(doc.get("score_components") or {}),
        "model_versions": dict(doc.get("model_versions") or {}),
        "evidence": list(doc.get("evidence") or []),
        "latency_ms": doc.get("latency_ms"),
        "schema_version": doc.get("schema_version") or DECISION_LOG_SCHEMA_VERSION,
    }


def _connect_sync():
    import psycopg2

    return psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "quantmind-db"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "quantmind"),
        password=os.getenv("POSTGRES_PASSWORD", "quantmind2026"),
        dbname=os.getenv("POSTGRES_DB", "quantmind"),
    )


def _json_params(params: Mapping[str, Any]) -> dict[str, Any]:
    from psycopg2.extras import Json

    return {
        **params,
        "event_ids": Json(params["event_ids"]),
        "input_article_ids": Json(params["input_article_ids"]),
        "score_components": Json(params["score_components"]),
        "model_versions": Json(params["model_versions"]),
        "evidence": Json(params["evidence"]),
    }


def append_decision_sync(
    record: Mapping[str, Any],
    *,
    fallback_path: str | Path | None = None,
) -> bool:
    """同步版 append-only 写入（脚本/Celery 用）；失败回退 JSONL。"""
    errs = validate_decision_record(record)
    if errs:
        logger.warning("决策日志记录非法，拒绝写入: %s", "; ".join(errs[:5]))
        return False
    params = _json_params(_record_params(record))
    try:
        conn = _connect_sync()
        try:
            with conn.cursor() as cur:
                cur.execute(_INSERT_SYNC_SQL, params)
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("决策日志同步落库失败: %s", str(exc)[:200])
        path = fallback_path or os.getenv("NEWS_DECISION_LOG_FALLBACK", "")
        if path:
            try:
                append_decision_file(record, path)
                return True
            except OSError as file_exc:
                logger.warning("决策日志 JSONL 兜底失败: %s", file_exc)
        return False


def log_decisions_sync(
    decisions: Sequence[Any],
    *,
    fallback_path: str | Path | None = None,
    market: str | None = None,
    model_versions: Mapping[str, str] | None = None,
) -> int:
    """批量记录新闻决策（影子），单连接批量写入；失败回退 JSONL。"""
    full_records: list[dict[str, Any]] = []
    params_list: list[dict[str, Any]] = []
    for decision in decisions:
        try:
            record = build_decision_record(
                decision,
                market=market,
                model_versions=model_versions,
            )
        except (TypeError, ValueError) as exc:
            logger.warning("决策记录构造失败: %s", str(exc)[:120])
            continue
        errs = validate_decision_record(record)
        if errs:
            logger.warning("决策日志记录非法，跳过: %s", "; ".join(errs[:3]))
            continue
        full_records.append(record)
        params_list.append(_record_params(record))
    if not full_records:
        return 0

    try:
        from psycopg2.extras import execute_batch

        conn = _connect_sync()
        try:
            with conn.cursor() as cur:
                execute_batch(
                    cur,
                    _INSERT_SYNC_SQL,
                    [_json_params(p) for p in params_list],
                    page_size=200,
                )
            conn.commit()
        finally:
            conn.close()
        return len(full_records)
    except Exception as exc:  # noqa: BLE001
        logger.warning("决策日志批量落库失败: %s", str(exc)[:200])
        path = fallback_path or os.getenv("NEWS_DECISION_LOG_FALLBACK", "")
        if not path:
            return 0
        written = 0
        for record in full_records:
            try:
                append_decision_file(record, path)
                written += 1
            except OSError as file_exc:
                logger.warning("决策日志 JSONL 兜底失败: %s", file_exc)
                break
        return written


async def ensure_decision_log_tables_async() -> bool:
    """幂等自愈建表；失败只告警，不阻断启动。"""
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    try:
        async with get_session() as session:
            for stmt in _DDL_STATEMENTS:
                await session.execute(_text(stmt))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("决策日志建表失败（将降级 JSONL）: %s", str(exc)[:200])
        return False


async def append_decision_async(
    record: Mapping[str, Any],
    *,
    fallback_path: str | Path | None = None,
) -> bool:
    """append-only 写一条决策；DB 失败时回退 JSONL。

    返回 True 表示已落库或已落文件，False 表示两条路都失败。
    """
    errs = validate_decision_record(record)
    if errs:
        logger.warning("决策日志记录非法，拒绝写入: %s", "; ".join(errs[:5]))
        return False

    doc = dict(record)
    params = {
        "decision_id": doc["decision_id"],
        "as_of": doc["as_of"],
        "market": doc.get("market") or "CN",
        "instrument": doc["instrument"],
        "action": doc["action"],
        "level": doc["level"],
        "confidence": doc.get("confidence"),
        "event_ids": json.dumps(list(doc.get("event_ids") or []), ensure_ascii=False),
        "input_article_ids": json.dumps(
            list(doc.get("input_article_ids") or []), ensure_ascii=False
        ),
        "score_components": json.dumps(
            dict(doc.get("score_components") or {}), ensure_ascii=False
        ),
        "model_versions": json.dumps(
            dict(doc.get("model_versions") or {}), ensure_ascii=False
        ),
        "evidence": json.dumps(list(doc.get("evidence") or []), ensure_ascii=False),
        "latency_ms": doc.get("latency_ms"),
        "schema_version": doc.get("schema_version") or DECISION_LOG_SCHEMA_VERSION,
    }
    try:
        from sqlalchemy import text as _text

        from backend.shared.database_manager_v2 import get_session

        async with get_session() as session:
            await session.execute(_text(_INSERT_SQL), params)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("决策日志落库失败: %s", str(exc)[:200])
        path = fallback_path or os.getenv("NEWS_DECISION_LOG_FALLBACK", "")
        if path:
            try:
                append_decision_file(doc, path)
                return True
            except OSError as file_exc:
                logger.warning("决策日志 JSONL 兜底失败: %s", file_exc)
        return False
