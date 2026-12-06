"""新闻事件/信号的 PG 写入（同步 psycopg2）。

只写 ``news_event`` / ``news_event_article`` / ``news_event_entity`` / ``news_signal``，
不碰 ``news_decision_log`` / ``news_brief`` / 决策轮。事件合同与信号分数由
``news_event_producer`` 纯函数产出，本模块只做幂等落库。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any

import psycopg2
from psycopg2.extras import Json, RealDictCursor, execute_batch

logger = logging.getLogger("news.event_store")


def _conn():
    return psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "quantmind-db"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "quantmind"),
        password=os.getenv("POSTGRES_PASSWORD", "quantmind2026"),
        dbname=os.getenv("POSTGRES_DB", "quantmind"),
    )


def _dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _event_params(event: Mapping[str, Any]) -> tuple[Any, ...]:
    payload = dict(event.get("payload") or {})
    payload.setdefault("simhash", event.get("simhash"))
    payload.setdefault("n_articles", event.get("n_articles"))
    return (
        str(event["event_id"]),
        str(event.get("market") or "CN"),
        str(event.get("event_type") or "unknown"),
        str(event.get("category") or "中性"),
        str(event.get("direction") or "中性"),
        str(event.get("certainty") or "reported"),
        str(event.get("status") or "developing"),
        str(event.get("first_source") or "unknown"),
        _dt(event.get("first_published_at")),
        float(event.get("novelty") or 0.0),
        float(event.get("severity_prior") or 0.0),
        str(event.get("schema_version") or "news_event.v1"),
        Json(payload),
    )


_EVENT_SQL = """
    INSERT INTO news_event (
        event_id, market, event_type, category, direction, certainty, status,
        first_source, first_published_at, novelty, severity_prior,
        schema_version, payload, created_at, updated_at
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), now())
    ON CONFLICT (event_id) DO UPDATE SET
        market = EXCLUDED.market,
        event_type = EXCLUDED.event_type,
        category = EXCLUDED.category,
        direction = EXCLUDED.direction,
        certainty = EXCLUDED.certainty,
        status = EXCLUDED.status,
        first_source = EXCLUDED.first_source,
        first_published_at = EXCLUDED.first_published_at,
        novelty = EXCLUDED.novelty,
        severity_prior = EXCLUDED.severity_prior,
        schema_version = EXCLUDED.schema_version,
        payload = EXCLUDED.payload,
        updated_at = now()
"""


def upsert_events(events: Sequence[Mapping[str, Any]]) -> int:
    """幂等覆盖事件 + 成员/实体；同一 event_id 的旧成员先删后插。"""
    if not events:
        return 0
    conn = _conn()
    try:
        with conn.cursor() as cur:
            execute_batch(
                cur, _EVENT_SQL, [_event_params(e) for e in events], page_size=200
            )
            for event in events:
                eid = str(event["event_id"])
                cur.execute(
                    "DELETE FROM news_event_article WHERE event_id = %s", (eid,)
                )
                cur.execute("DELETE FROM news_event_entity WHERE event_id = %s", (eid,))
                links = event.get("articles") or []
                if links:
                    execute_batch(
                        cur,
                        "INSERT INTO news_event_article "
                        "(event_id, article_id, source_id, is_first, similarity, published_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s) "
                        "ON CONFLICT (event_id, article_id) DO NOTHING",
                        [
                            (
                                eid,
                                str(link.get("article_id") or ""),
                                str(link.get("source_id") or "") or None,
                                bool(link.get("is_first")),
                                None,
                                _dt(link.get("published_at")),
                            )
                            for link in links
                            if link.get("article_id")
                        ],
                        page_size=200,
                    )
                entities = event.get("entities") or []
                if entities:
                    execute_batch(
                        cur,
                        "INSERT INTO news_event_entity "
                        "(event_id, instrument, role, match_level, name) "
                        "VALUES (%s, %s, %s, %s, %s) "
                        "ON CONFLICT (event_id, instrument, role) DO UPDATE SET "
                        "match_level = EXCLUDED.match_level, name = EXCLUDED.name",
                        [
                            (
                                eid,
                                str(ent.get("instrument") or ""),
                                str(ent.get("role") or "subject"),
                                str(ent.get("match_level") or "L2"),
                                str(ent.get("name") or ""),
                            )
                            for ent in entities
                            if ent.get("instrument")
                        ],
                        page_size=200,
                    )
        conn.commit()
    finally:
        conn.close()
    return len(events)


_SIGNAL_SQL = """
    INSERT INTO news_signal (
        instrument, trade_date, horizon, risk_score, opp_score, confidence,
        components, model_versions, schema_version, created_at
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
    ON CONFLICT (instrument, trade_date, horizon) DO UPDATE SET
        risk_score = EXCLUDED.risk_score,
        opp_score = EXCLUDED.opp_score,
        confidence = EXCLUDED.confidence,
        components = EXCLUDED.components,
        model_versions = EXCLUDED.model_versions,
        schema_version = EXCLUDED.schema_version
"""


def upsert_signals(signals: Sequence[Mapping[str, Any]]) -> int:
    if not signals:
        return 0
    rows = [
        (
            str(s["instrument"]),
            str(s["trade_date"]),
            str(s["horizon"]),
            float(s.get("risk_score") or 0.0),
            float(s.get("opp_score") or 0.0),
            float(s.get("confidence") or 0.0),
            Json(dict(s.get("components") or {})),
            Json(dict(s.get("model_versions") or {})),
            str(s.get("schema_version") or "news_signal.v1"),
        )
        for s in signals
    ]
    conn = _conn()
    try:
        with conn.cursor() as cur:
            execute_batch(cur, _SIGNAL_SQL, rows, page_size=500)
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def load_signals_for_dates(dates: Sequence[date]) -> list[dict[str, Any]]:
    """按交易日取双轨信号（物化时并入 news_factors）。"""
    if not dates:
        return []
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT instrument, trade_date, horizon, risk_score, opp_score, "
                "confidence, components FROM news_signal "
                "WHERE trade_date = ANY(%s)",
                (list(dates),),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def load_source_stats() -> dict[str, dict[str, Any]]:
    """来源 × 事件族 × horizon 的 Beta/EWMA 统计（表空则返回 {}）。

    key 口径与 ``news_event_signal._source_stats`` 对齐：
    ``f"{source_id}|{event_family}|{horizon}"``。
    """
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT source_id, event_family, horizon, hits, n, weight "
                "FROM news_source_reliability"
            )
            out: dict[str, dict[str, Any]] = {}
            for row in cur.fetchall():
                key = f"{row['source_id']}|{row['event_family']}|{row['horizon']}"
                out[key] = {
                    "hits": int(row.get("hits") or 0),
                    "n": int(row.get("n") or 0),
                    "ewma": row.get("weight"),
                }
            return out
    finally:
        conn.close()


def load_recent_simhashes(market: str, *, days: int = 90) -> list[int]:
    """历史事件 SimHash（新颖度只看向前；payload->>'simhash'）。"""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload->>'simhash' FROM news_event "
                "WHERE market = %s AND first_published_at >= %s "
                "AND payload ? 'simhash'",
                (str(market).upper(), cutoff),
            )
            out: list[int] = []
            for (raw,) in cur.fetchall():
                try:
                    out.append(int(raw))
                except (TypeError, ValueError):
                    continue
            return out
    finally:
        conn.close()


def status(market: str) -> dict[str, Any]:
    key = str(market).upper()
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*), max(first_published_at) FROM news_event WHERE market = %s",
                (key,),
            )
            n_events, latest_event = cur.fetchone()
            cur.execute(
                "SELECT count(DISTINCT s.id), max(s.trade_date) "
                "FROM news_signal s WHERE EXISTS ("
                "  SELECT 1 FROM news_event_entity e "
                "  JOIN news_event ev ON ev.event_id = e.event_id "
                "  WHERE e.instrument = s.instrument AND ev.market = %s)",
                (key,),
            )
            n_signals, latest_signal = cur.fetchone()
        return {
            "market": key,
            "events": int(n_events or 0),
            "latest_event": latest_event,
            "signals": int(n_signals or 0),
            "latest_signal_date": latest_signal,
        }
    finally:
        conn.close()


__all__ = [
    "load_recent_simhashes",
    "status",
    "upsert_events",
    "upsert_signals",
]
