"""市场资金背景（日频，本地 QuantDB）。

数据源：``6_ml_datasets/l1_l2_factors`` 日频分区（最新分区为上一交易日收盘后数据）。
主力净额口径 = 超大单净额 + 大单净额（``flow_super_net + flow_large_net``，
原始单位万元，聚合后折算为亿元）。用于：
- 市场环境降档规则中的资金面闸门（近 5 日主力持续净流出 / 净流入家数过少）；
- 前端「市场宽度」卡片展示资金背景摘要。

盘中没有逐笔主动买卖数据，因此这里只提供日频背景，不冒充盘中实时资金流。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_FUND_REL = "6_ml_datasets/l1_l2_factors"
_CACHE_TTL_SEC = 600.0
_CACHE: dict[str, Any] = {"ts": 0.0, "data": None, "stamp": None}


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _fund_dir() -> Path | None:
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        return Path(QuantDBDataHub().data_dir) / _FUND_REL
    except Exception as exc:  # noqa: BLE001
        logger.debug("fund background dir unavailable: %s", exc)
        return None


def _partition_dirs(base: Path) -> list[Path]:
    try:
        items = [
            p
            for p in base.iterdir()
            if p.is_dir() and p.name.startswith("dt=") and (p / "data.parquet").exists()
        ]
    except OSError:
        return []
    items.sort(key=lambda p: p.name, reverse=True)
    return items


def _query_day(day: str, file_path: Path) -> dict[str, Any] | None:
    """读取单日资金流聚合并规范化单位。"""
    import duckdb

    con = duckdb.connect()
    try:
        row = con.execute(
            """
            SELECT
              count(*) AS n,
              coalesce(sum(amount), 0) / 10000.0 AS amount_yi,
              coalesce(sum(coalesce(flow_super_net, 0) + coalesce(flow_large_net, 0)), 0) / 10000.0 AS main_yi,
              sum(
                CASE WHEN coalesce(flow_super_net, 0) + coalesce(flow_large_net, 0) > 0 THEN 1 ELSE 0 END
              ) AS main_pos
            FROM read_parquet(?)
            """,
            [str(file_path)],
        ).fetchone()
    finally:
        con.close()
    if not row or not row[0]:
        return None
    n = int(row[0])
    amount_yi = float(row[1] or 0.0)
    main_yi = float(row[2] or 0.0)
    main_pos = int(row[3] or 0)
    return {
        "trade_date": f"{day[:4]}-{day[4:6]}-{day[6:8]}",
        "stock_count": n,
        "amount_yi": round(amount_yi, 1),
        "main_net_yi": round(main_yi, 1),
        "main_net_ratio_pct": round(main_yi / amount_yi * 100.0, 2) if amount_yi > 0 else 0.0,
        "inflow_breadth_pct": round(main_pos / n * 100.0, 1) if n > 0 else 0.0,
    }


def _compute(days: int) -> dict[str, Any] | None:
    base = _fund_dir()
    if base is None:
        return None
    parts = _partition_dirs(base)[: max(1, int(days))]
    if not parts:
        return None
    rows: list[dict[str, Any]] = []
    for part in parts:
        day = part.name.split("=", 1)[1][:8]
        if len(day) != 8 or not day.isdigit():
            continue
        try:
            item = _query_day(day, part / "data.parquet")
        except Exception as exc:  # noqa: BLE001
            logger.debug("fund background partition failed (%s): %s", part.name, exc)
            item = None
        if item:
            rows.append(item)
    if not rows:
        return None
    rows.sort(key=lambda r: r["trade_date"])
    latest = rows[-1]
    amount_total = sum(float(r["amount_yi"]) for r in rows)
    main_total = sum(float(r["main_net_yi"]) for r in rows)
    main_ratio_5d = (main_total / amount_total * 100.0) if amount_total > 0 else 0.0
    inflow_5d = sum(float(r["inflow_breadth_pct"]) for r in rows) / len(rows)

    # 综合分：单日主力净占比 45% + 单日净流入家数占比 25% + 近 5 日主力净占比 30%
    s_ratio = _clamp(float(latest["main_net_ratio_pct"]) / 1.5, -1.0, 1.0)
    s_breadth = _clamp((float(latest["inflow_breadth_pct"]) - 50.0) / 25.0, -1.0, 1.0)
    s_5d = _clamp(main_ratio_5d / 1.5, -1.0, 1.0)
    score = 0.45 * s_ratio + 0.25 * s_breadth + 0.30 * s_5d

    return {
        "trade_date": latest["trade_date"],
        "latest_main_net_yi": latest["main_net_yi"],
        "latest_main_ratio_pct": latest["main_net_ratio_pct"],
        "latest_inflow_breadth_pct": latest["inflow_breadth_pct"],
        "latest_amount_yi": latest["amount_yi"],
        "main_net_5d_yi": round(main_total, 1),
        "main_ratio_5d_pct": round(main_ratio_5d, 2),
        "inflow_breadth_5d_pct": round(inflow_5d, 1),
        "window_days": len(rows),
        "score": round(score, 4),
        "days": rows,
        "source": "quantdb_l1_l2_main_force",
        "unit": "亿元",
    }


def load_fund_background(days: int = 5, *, use_cache: bool = True) -> dict[str, Any] | None:
    """读取近 N 个交易日的主力资金背景（超时缓存 10 分钟）。"""
    if use_cache and _CACHE["data"] is not None and time.time() - _CACHE["ts"] < _CACHE_TTL_SEC:
        return _CACHE["data"]
    try:
        data = _compute(days)
    except Exception as exc:  # noqa: BLE001
        logger.warning("fund background load failed: %s", exc)
        data = None
    _CACHE["ts"] = time.time()
    _CACHE["data"] = data
    return data
