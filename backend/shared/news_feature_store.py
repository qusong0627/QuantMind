"""新闻日频特征的 PG 读写（同步 psycopg2，脚本/Celery 共用）。

只负责 ``news_stock_daily`` / ``news_feature_run`` / ``news_feature_state`` 三张表；
特征口径全部在 ``news_features``（纯函数），本模块不计算任何特征。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

import psycopg2
from psycopg2.extras import Json, RealDictCursor, execute_batch

from backend.shared.news_features import (
    COUNT_COLUMNS,
    FEATURE_COLUMNS,
    FEATURE_VERSION,
)

logger = logging.getLogger("news.feature_store")

#: 一次 upsert 的批大小（行数；单行 25 列，500 行 ≈ 1.2 万参数，远低于 PG 上限）
_BATCH_SIZE = 500


def _conn():
    return psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "quantmind-db"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "quantmind"),
        password=os.getenv("POSTGRES_PASSWORD", "quantmind2026"),
        dbname=os.getenv("POSTGRES_DB", "quantmind"),
    )


#: upsert 的列顺序（与 _row 输出一致；event_tag_counts/payload 走 Json）
_UPSERT_COLUMNS = (
    "market",
    "symbol",
    "trade_date",
    "feature_version",
    *FEATURE_COLUMNS,
    "event_tag_counts",
    "payload",
)


def _upsert_sql() -> str:
    cols = ", ".join(_UPSERT_COLUMNS)
    placeholders = ", ".join(["%s"] * len(_UPSERT_COLUMNS))
    sets = ", ".join(
        f"{c} = EXCLUDED.{c}"
        for c in _UPSERT_COLUMNS
        if c not in {"market", "symbol", "trade_date"}
    )
    return (
        f"INSERT INTO news_stock_daily ({cols}) VALUES ({placeholders}) "
        f"ON CONFLICT (market, symbol, trade_date) DO UPDATE SET {sets}"
    )


def _row_params(row: Mapping[str, Any]) -> tuple[Any, ...]:
    out: list[Any] = []
    for col in _UPSERT_COLUMNS:
        value = row.get(col)
        if col == "event_tag_counts":
            value = Json(dict(value or {}))
        elif col == "payload":
            value = Json(dict(value or {}))
        out.append(value)
    return tuple(out)


_INDUSTRY_COLUMNS = (
    "market",
    "industry",
    "trade_date",
    "n_articles",
    "n_pos",
    "n_neg",
    "n_neu",
    "sentiment_mean",
    "bullishness",
    "n_risk",
    "n_pos_strong",
    "n_sources",
    "risk_ratio",
    "payload",
)
_MARKET_COLUMNS = (
    "market",
    "trade_date",
    "n_articles",
    "n_pos",
    "n_neg",
    "n_neu",
    "sentiment_mean",
    "bullishness",
    "n_risk",
    "n_pos_strong",
    "n_sources",
    "risk_ratio",
    "payload",
)


def _upsert_context(table: str, columns: tuple[str, ...], rows: Sequence[Mapping[str, Any]]) -> int:
    if not rows:
        return 0
    keys = ("market", "industry", "trade_date") if "industry" in columns else ("market", "trade_date")
    sql = (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(['%s'] * len(columns))}) "
        f"ON CONFLICT ({', '.join(keys)}) DO UPDATE SET "
        + ", ".join(
            f"{c} = EXCLUDED.{c}" for c in columns if c not in keys
        )
    )
    params = []
    for row in rows:
        values = []
        for col in columns:
            value = row.get(col)
            if col == "payload":
                value = Json(dict(value or {}))
            values.append(value)
        params.append(tuple(values))
    conn = _conn()
    try:
        with conn.cursor() as cur:
            execute_batch(cur, sql, params, page_size=500)
        conn.commit()
    finally:
        conn.close()
    return len(params)


def upsert_industry(rows: Sequence[Mapping[str, Any]]) -> int:
    return _upsert_context("news_industry_daily", _INDUSTRY_COLUMNS, rows)


def upsert_market(rows: Sequence[Mapping[str, Any]]) -> int:
    return _upsert_context("news_market_daily", _MARKET_COLUMNS, rows)


def load_stock_industry_map() -> dict[str, str]:
    """ticker → 行业（stock_aliases；同一票多行时取 priority 最高的一条）。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (ticker) ticker, industry "
                "FROM stock_aliases "
                "WHERE industry IS NOT NULL AND industry <> '' "
                "ORDER BY ticker, priority DESC NULLS LAST, alias_type"
            )
            return {str(r[0]): str(r[1]) for r in cur.fetchall() if r[0] and r[1]}
    finally:
        conn.close()


def load_allowed_industries() -> set[str]:
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT industry FROM stock_aliases "
                "WHERE industry IS NOT NULL AND industry <> ''"
            )
            return {str(r[0]) for r in cur.fetchall() if r[0]}
    finally:
        conn.close()


def load_industry_daily(market: str, dates: Sequence[date]) -> list[dict[str, Any]]:
    if not dates:
        return []
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM news_industry_daily "
                "WHERE market = %s AND trade_date = ANY(%s)",
                (str(market).upper(), list(dates)),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def load_market_daily(market: str, dates: Sequence[date]) -> list[dict[str, Any]]:
    if not dates:
        return []
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM news_market_daily "
                "WHERE market = %s AND trade_date = ANY(%s)",
                (str(market).upper(), list(dates)),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def load_articles(
    start_utc: datetime, end_utc: datetime
) -> list[dict[str, Any]]:
    """取区间内 enrichment 行（join 发布时间）；特征构建与事件 producer 共用。"""
    sql = """
        SELECT e.huntly_page_id AS page_id, e.title, e.tickers, e.event_tags,
               e.industries, e.sentiment_score, e.sentiment_label,
               e.sentiment_confidence, e.enriched_at, p.published_at,
               p.source_domain
        FROM news_article_enrichment e
        JOIN huntly_publish_index p ON p.huntly_page_id = e.huntly_page_id
        WHERE p.published_at >= %s AND p.published_at < %s
        ORDER BY p.published_at
    """
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (start_utc, end_utc))
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def upsert_daily(rows: Sequence[Mapping[str, Any]]) -> int:
    """幂等覆盖写 ``news_stock_daily``；空输入返回 0。"""
    if not rows:
        return 0
    sql = _upsert_sql()
    params = [_row_params(r) for r in rows]
    conn = _conn()
    try:
        with conn.cursor() as cur:
            execute_batch(cur, sql, params, page_size=_BATCH_SIZE)
        conn.commit()
    finally:
        conn.close()
    return len(params)


def record_run(
    *,
    market: str,
    trade_date: date,
    feature_version: str = FEATURE_VERSION,
    status: str,
    n_articles: int | None = None,
    n_symbols: int | None = None,
    guard_counts: Mapping[str, Any] | None = None,
    error: str | None = None,
    started_at: datetime | None = None,
) -> None:
    """写一条构建审计；DB 不可用时只告警，不阻断主流程。"""
    try:
        conn = _conn()
    except Exception as exc:  # noqa: BLE001 - 审计不是主链路
        logger.warning("news_feature_run 连接失败: %s", str(exc)[:200])
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO news_feature_run (
                    market, trade_date, feature_version, status,
                    n_articles, n_symbols, guard_counts, error,
                    started_at, finished_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s,
                          COALESCE(%s, now()), now())
                """,
                (
                    market,
                    trade_date,
                    feature_version,
                    status,
                    n_articles,
                    n_symbols,
                    Json(dict(guard_counts or {})),
                    error,
                    started_at,
                ),
            )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("news_feature_run 写入失败: %s", str(exc)[:200])
    finally:
        conn.close()


def get_state(market: str) -> dict[str, Any] | None:
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT market, feature_version, last_enriched_at, "
                "last_success_at, updated_at FROM news_feature_state "
                "WHERE market = %s",
                (str(market).upper(),),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def set_state(
    market: str,
    *,
    feature_version: str = FEATURE_VERSION,
    last_enriched_at: datetime | None = None,
    last_success_at: datetime | None = None,
) -> None:
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO news_feature_state (
                    market, feature_version, last_enriched_at, last_success_at, updated_at
                ) VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (market) DO UPDATE SET
                    feature_version = EXCLUDED.feature_version,
                    last_enriched_at = COALESCE(
                        EXCLUDED.last_enriched_at,
                        news_feature_state.last_enriched_at
                    ),
                    last_success_at = COALESCE(
                        EXCLUDED.last_success_at,
                        news_feature_state.last_success_at
                    ),
                    updated_at = now()
                """,
                (
                    str(market).upper(),
                    feature_version,
                    last_enriched_at,
                    last_success_at,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def load_daily(
    market: str,
    start: date | None = None,
    end: date | None = None,
) -> list[dict[str, Any]]:
    """按市场/日期区间读特征行（物化/评估用）。"""
    sql = (
        "SELECT market, symbol, trade_date, feature_version, "
        + ", ".join(FEATURE_COLUMNS)
        + ", event_tag_counts, payload FROM news_stock_daily WHERE market = %s"
    )
    params: list[Any] = [str(market).upper()]
    if start is not None:
        sql += " AND trade_date >= %s"
        params.append(start)
    if end is not None:
        sql += " AND trade_date <= %s"
        params.append(end)
    sql += " ORDER BY trade_date, symbol"
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def recent_trade_dates(market: str, limit: int) -> list[date]:
    """该市场已有特征的最新 N 个交易日（物化 ``--last`` 用）。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT trade_date FROM news_stock_daily "
                "WHERE market = %s ORDER BY trade_date DESC LIMIT %s",
                (str(market).upper(), max(1, int(limit))),
            )
            return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


def status(market: str) -> dict[str, Any]:
    """市场级状态：最新 run / 行数 / 最新交易日 / 标的数 / 水位。"""
    key = str(market).upper()
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT count(*) AS rows,
                       count(DISTINCT trade_date) AS dates,
                       min(trade_date) AS first_date,
                       max(trade_date) AS last_date,
                       count(DISTINCT symbol) AS symbols
                FROM news_stock_daily WHERE market = %s
                """,
                (key,),
            )
            summary = dict(cur.fetchone() or {})
            cur.execute(
                """
                SELECT trade_date, status, n_articles, n_symbols,
                       guard_counts, error, finished_at
                FROM news_feature_run
                WHERE market = %s
                ORDER BY finished_at DESC NULLS LAST, run_id DESC
                LIMIT 1
                """,
                (key,),
            )
            latest = cur.fetchone()
            cur.execute(
                "SELECT feature_version, last_enriched_at, last_success_at "
                "FROM news_feature_state WHERE market = %s",
                (key,),
            )
            state = cur.fetchone()
        out: dict[str, Any] = {
            "market": key,
            **summary,
            "latest_run": dict(latest) if latest else None,
            "state": dict(state) if state else None,
        }
        return out
    finally:
        conn.close()


__all__ = [
    "COUNT_COLUMNS",
    "FEATURE_COLUMNS",
    "FEATURE_VERSION",
    "get_state",
    "load_daily",
    "recent_trade_dates",
    "record_run",
    "set_state",
    "status",
    "upsert_daily",
]
