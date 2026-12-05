"""新闻决策结果标签：T+1/T+5 实际收益写入 ``news_outcome``（P0）。

结果表可变（后续可补 T+20/修正），但每次重算都覆盖同一 ``decision_id``；
决策日志本身仍 append-only，审计链不受影响。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from typing import Any

logger = logging.getLogger("news.outcome")


def _f(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def build_outcome_records(
    items: Sequence[Mapping[str, Any]],
    trade_date: str,
) -> list[dict[str, Any]]:
    """审计行 → ``news_outcome`` 记录（纯函数）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        decision_id = str(item.get("decision_id") or "")
        if not decision_id or decision_id in seen:
            continue
        seen.add(decision_id)
        ret1 = _f(item.get("ret1"))
        ret5 = _f(item.get("ret5"))
        out.append(
            {
                "decision_id": decision_id,
                "instrument": str(item.get("code") or item.get("instrument") or ""),
                "trade_date": str(trade_date)[:8],
                "car_t1": ret1,
                "car_t5": ret5,
                "car_t20": _f(item.get("ret20")),
                "max_drawdown": _f(item.get("max_dd")),
                "hit": None if ret5 is None else bool(ret5 > 0),
                "label": str(item.get("decision") or ""),
                "payload": dict(item),
            }
        )
    return out


def upsert_outcomes_sync(records: Sequence[Mapping[str, Any]]) -> int:
    """覆盖写 ``news_outcome``；DB 不可用只告警，不阻断审计脚本。"""
    if not records:
        return 0
    try:
        import psycopg2
        from psycopg2.extras import Json, execute_batch
    except ModuleNotFoundError:
        return 0

    sql = """
        INSERT INTO news_outcome (
            decision_id, instrument, trade_date, car_t1, car_t5, car_t20,
            max_drawdown, hit, label, payload, computed_at
        ) VALUES (
            %(decision_id)s, %(instrument)s, %(trade_date)s, %(car_t1)s,
            %(car_t5)s, %(car_t20)s, %(max_drawdown)s, %(hit)s, %(label)s,
            %(payload)s, now()
        )
        ON CONFLICT (decision_id) DO UPDATE SET
            instrument = EXCLUDED.instrument,
            trade_date = EXCLUDED.trade_date,
            car_t1 = EXCLUDED.car_t1,
            car_t5 = EXCLUDED.car_t5,
            car_t20 = EXCLUDED.car_t20,
            max_drawdown = EXCLUDED.max_drawdown,
            hit = EXCLUDED.hit,
            label = EXCLUDED.label,
            payload = EXCLUDED.payload,
            computed_at = now()
    """
    rows = [{**dict(r), "payload": Json(dict(r.get("payload") or {}))} for r in records]
    try:
        conn = psycopg2.connect(
            host=os.getenv("POSTGRES_HOST", "quantmind-db"),
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            user=os.getenv("POSTGRES_USER", "quantmind"),
            password=os.getenv("POSTGRES_PASSWORD", "quantmind2026"),
            dbname=os.getenv("POSTGRES_DB", "quantmind"),
        )
        try:
            with conn.cursor() as cur:
                execute_batch(cur, sql, rows, page_size=500)
            conn.commit()
        finally:
            conn.close()
        return len(rows)
    except Exception as exc:  # noqa: BLE001 - 审计脚本不应因 DB 断连整体失败
        logger.warning("news_outcome 写入失败: %s", str(exc)[:200])
        return 0
