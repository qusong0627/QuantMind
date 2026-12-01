"""因子容量/成本维（P1-1）：日成交额 × 换手 → 容量与成本拖累。

**口径**：容量是**估算**，不是实测。假设：
- 单日参与率 10%（可调），持仓 20 只；
- 日换手取 ``factor_series.parquet`` 的 ``turnover`` 均值；
- 成交额取最近一个 ``daily_forward`` 分区的 ``amount`` 中位（单位万元 → 元）；
- 成本拖累 = 年化换手 × 双边成本率；与 ``q10−q1`` 年化毛收益比较。

任何一项取不到 → 该维缺省并写明缺哪项，不拿 0 冒充「容量无限/成本为零」。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

PARTICIPATION = 0.10
N_POSITIONS = 20
MIN_CAPACITY_AUM = 2e7
FALLBACK_ROUND_TRIP_COST = 0.002
TRADING_DAYS = 252


def latest_amount_stats(quantdb_root: Path | str) -> dict[str, Any]:
    """最近 daily_forward 分区的成交额中位（万元）→ 容量输入。"""
    import pandas as pd

    base = Path(quantdb_root) / "1_kline_data" / "daily_forward"
    parts = sorted(p for p in base.glob("dt=*") if (p / "data.parquet").is_file())
    if not parts:
        return {"note": f"daily_forward 无分区：{base}"}
    last = parts[-1]
    try:
        frame = pd.read_parquet(last / "data.parquet", columns=["symbol", "amount"])
    except (OSError, ValueError) as exc:
        return {"note": f"daily_forward 读取失败（{last.name}）：{exc}"}
    amount = pd.to_numeric(frame.get("amount"), errors="coerce")
    amount = amount[amount > 0]
    if amount.empty:
        return {"note": f"daily_forward {last.name} amount 全为空"}
    return {
        "date": last.name[3:],
        "median_amount_wan": float(amount.median()),
        "n_symbols": int(amount.size),
        "unit": "万元",
    }


def capacity_cost_evidence(
    series: dict[str, np.ndarray], amount_stats: dict[str, Any]
) -> dict[str, Any]:
    """单因子序列 + 市场成交额 → 容量/成本证据（纯函数）。"""
    turnover = series.get("turnover")
    daily_turnover = (
        float(np.nanmean(turnover)) if turnover is not None and len(turnover) else None
    )
    annual_turnover = daily_turnover * TRADING_DAYS if daily_turnover is not None else None
    q1 = series.get("q1")
    q10 = series.get("q10")
    gross_annual = None
    if q1 is not None and q10 is not None and len(q1) and len(q10):
        n = min(len(q1), len(q10))
        spread = np.nanmean(q10[-n:]) - np.nanmean(q1[-n:])
        if np.isfinite(spread):
            gross_annual = float(spread) * TRADING_DAYS
    median_wan = amount_stats.get("median_amount_wan")
    capacity_aum = None
    if (
        median_wan is not None
        and daily_turnover is not None
        and daily_turnover > 0
    ):
        median_yuan = float(median_wan) * 1e4
        capacity_aum = (
            PARTICIPATION * median_yuan * N_POSITIONS / float(daily_turnover)
        )
    round_trip = FALLBACK_ROUND_TRIP_COST
    cost_drag = (
        annual_turnover * round_trip if annual_turnover is not None else None
    )
    cost_over_gross = (
        cost_drag / gross_annual
        if cost_drag is not None and gross_annual is not None and gross_annual > 0
        else None
    )
    sufficient = capacity_aum is not None or cost_drag is not None
    return {
        "sufficient": sufficient,
        "reason": None
        if sufficient
        else (
            "容量与成本均不可算："
            + "；".join(
                part
                for part in (
                    amount_stats.get("note"),
                    "turnover 列缺失" if daily_turnover is None else "",
                )
                if part
            )
        ),
        "daily_turnover": round(daily_turnover, 6) if daily_turnover is not None else None,
        "annual_turnover": round(annual_turnover, 4) if annual_turnover is not None else None,
        "gross_annual_proxy": round(gross_annual, 6) if gross_annual is not None else None,
        "round_trip_cost": round_trip,
        "cost_drag_annual": round(cost_drag, 6) if cost_drag is not None else None,
        "cost_over_gross": round(cost_over_gross, 4) if cost_over_gross is not None else None,
        "median_amount_wan": median_wan,
        "median_amount_date": amount_stats.get("date"),
        "n_symbols": amount_stats.get("n_symbols"),
        "participation": PARTICIPATION,
        "n_positions": N_POSITIONS,
        "capacity_aum": round(capacity_aum, 0) if capacity_aum is not None else None,
        "assumption": (
            f"容量=参与率{PARTICIPATION:.0%}×中位日成交额×{N_POSITIONS}只/日换手；"
            f"毛收益代理=(q10−q1)日均×{TRADING_DAYS}；成本=年化换手×{round_trip:.2%}双边"
        ),
    }


def capacity_cost_dim(evidence: dict[str, Any]) -> tuple[float | None, bool, dict[str, Any]]:
    """容量/成本维分数与红线（容量 < 2000 万 或 成本 > 50% 毛利）。"""
    from backend.shared.eval_scoring import score_from_thresholds

    if not evidence.get("sufficient"):
        return None, False, evidence
    capacity = evidence.get("capacity_aum")
    cost_ratio = evidence.get("cost_over_gross")
    capacity_score = score_from_thresholds(
        capacity, [(0.0, 0.0), (2e7, 40.0), (1e8, 70.0), (5e8, 90.0), (2e9, 100.0)]
    )
    cost_score = score_from_thresholds(
        cost_ratio, [(0.0, 100.0), (0.2, 80.0), (0.5, 50.0), (1.0, 0.0)]
    )
    parts = [
        (capacity_score, 0.5 if capacity_score is not None else 0.0),
        (cost_score, 0.5 if cost_score is not None else 0.0),
    ]
    available = [(s, w) for s, w in parts if s is not None and w > 0]
    total = (
        round(sum(s * w for s, w in available) / sum(w for _, w in available), 2)
        if available
        else None
    )
    red = bool(
        (capacity is not None and float(capacity) < MIN_CAPACITY_AUM)
        or (cost_ratio is not None and float(cost_ratio) > 0.5)
    )
    detail = {**evidence, "capacity_score": capacity_score, "cost_score": cost_score}
    if red:
        detail["red_line"] = (
            f"容量 {float(capacity):.0f} 元 < {MIN_CAPACITY_AUM:.0f}"
            if capacity is not None and float(capacity) < MIN_CAPACITY_AUM
            else f"成本吃掉毛利 {float(cost_ratio):.0%} > 50%"
        )
    return total, red, detail
