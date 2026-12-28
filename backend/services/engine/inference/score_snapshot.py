"""同一推理批次的分数读取。快照优先，日截面只补同一 run_id 的缺口。"""

from __future__ import annotations

import re

SNAPSHOT_TABLE = "engine_signal_scores_by_run"
DAILY_TABLE = "engine_signal_scores"

SCORE_COLUMNS = (
    "id, run_id, tenant_id, user_id, trade_date, symbol, model_version, "
    "feature_version, light_score, tft_score, fusion_score, risk_weight, "
    "regime, score_rank, universe_tag, signal_side, expected_price, quality, "
    "created_at"
)


def same_run_scores_sql(
    *,
    run_predicate: str,
    tenant_bind: str = "tenant_id",
    user_bind: str = "user_id",
) -> str:
    """只读给定 run 的分数。不读取其他批次，也不读取可变 pred 文件。"""
    owner = f"tenant_id = :{tenant_bind} AND user_id = :{user_bind}"
    daily_predicate = re.sub(r"(?<![:.])\brun_id\b", "d.run_id", run_predicate)
    return f"""(
        SELECT {SCORE_COLUMNS}
        FROM {SNAPSHOT_TABLE}
        WHERE {run_predicate} AND {owner}
        UNION ALL
        SELECT {SCORE_COLUMNS}
        FROM {DAILY_TABLE} d
        WHERE {daily_predicate}
          AND d.tenant_id = :{tenant_bind}
          AND d.user_id = :{user_bind}
          AND NOT EXISTS (
              SELECT 1 FROM {SNAPSHOT_TABLE} s
              WHERE s.run_id = d.run_id
                AND s.tenant_id = d.tenant_id
                AND s.user_id = d.user_id
                AND s.symbol = d.symbol
          )
    )"""


def owner_score_source_sql(
    *,
    tenant_bind: str = "tenant_id",
    user_bind: str = "user_id",
) -> str:
    """属主下全部批次。日截面只补尚未写入快照的同一 run。"""
    return f"""(
        SELECT {SCORE_COLUMNS}
        FROM {SNAPSHOT_TABLE}
        WHERE tenant_id = :{tenant_bind} AND user_id = :{user_bind}
        UNION ALL
        SELECT {SCORE_COLUMNS}
        FROM {DAILY_TABLE} d
        WHERE d.tenant_id = :{tenant_bind}
          AND d.user_id = :{user_bind}
          AND NOT EXISTS (
              SELECT 1 FROM {SNAPSHOT_TABLE} s
              WHERE s.run_id = d.run_id
                AND s.tenant_id = d.tenant_id
                AND s.user_id = d.user_id
                AND s.symbol = d.symbol
          )
    )"""


def split_leaderboard(signals: list[dict], *, limit: int = 20) -> dict:
    """分数榜与方向榜分开。看多只来自 signal_side=BUY。"""
    size = max(1, int(limit))
    scored = [item for item in signals if item.get("fusion_score") is not None]

    def score_of(item: dict) -> float:
        return float(item["fusion_score"])

    by_score_desc = sorted(
        scored,
        key=lambda item: (-score_of(item), str(item.get("symbol") or "")),
    )

    def side_rows(side: str) -> list[dict]:
        rows = [
            item
            for item in scored
            if str(item.get("signal_side") or "").upper() == side
        ]
        rows.sort(key=lambda item: (-score_of(item), str(item.get("symbol") or "")))
        return rows[:size]

    return {
        "by_score": {
            "label": "融合分前 N",
            "top": by_score_desc[:size],
            "bottom": list(reversed(by_score_desc[-size:])) if by_score_desc else [],
        },
        "by_signal_side": {
            "label": "看多 Top N",
            "buy": side_rows("BUY"),
            "sell": side_rows("SELL"),
        },
    }
