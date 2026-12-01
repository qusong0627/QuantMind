"""执行质量（P1-4）：成交率 / 撤单 / 拒单 / 滑点 / 成交时效。

数据源：模拟盘 ``sim_orders``；实盘 ``orders``（``trading_mode='REAL'``）。
**不拿成交价倒推滑点**：只有 ``ref_price``（决策时点看到的价格）存在才算滑点，
老单/缺 ref 的进 ``unpriced``；成交价 vs ref 的方向按买卖归一（正数=吃亏）。

纪律：样本 < ``MIN_EXEC_ORDERS`` 不评（execution 维缺省，由缺失权重闸门降置信），
缺数据时 note 写清缺哪一项，绝不填 0 冒充「完美执行」。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np

MIN_EXEC_ORDERS = 20
FILL_RATE_RED = 0.50
SLIPPAGE_RED_BPS = 30.0

STATUS_FILLED = {"filled", "partially_filled", "partial_filled"}
STATUS_CANCELLED = {"cancelled", "canceled", "expired"}
STATUS_REJECTED = {"rejected", "failed"}


def _as_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _slippage_bps(side: str, ref: float, fill: float) -> float:
    """买卖归一的执行损耗 bps（正数=比决策价吃亏）。"""
    if ref <= 0:
        return 0.0
    if str(side).lower() in {"sell", "short"}:
        return (ref - fill) / ref * 10000.0
    return (fill - ref) / ref * 10000.0


def execution_quality(orders: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """订单行 → 执行质量证据（纯函数）。

    行字段（缺字段按 None 处理）：``status``、``side``、``quantity``、
    ``filled_quantity``、``average_price``、``ref_price``、``submitted_at``、
    ``filled_at``。``status`` 大小写不敏感。
    """
    rows = [r for r in (orders or []) if isinstance(r, dict)]
    n = len(rows)
    if n == 0:
        return {
            "sufficient": False,
            "reason": "无订单记录（sim_orders / orders 均为空）",
            "n_orders": 0,
        }
    statuses = [str(r.get("status") or "").strip().lower() for r in rows]
    filled = sum(1 for s in statuses if s in STATUS_FILLED)
    cancelled = sum(1 for s in statuses if s in STATUS_CANCELLED)
    rejected = sum(1 for s in statuses if s in STATUS_REJECTED)
    active = sum(1 for s in statuses if s not in STATUS_CANCELLED | STATUS_REJECTED)
    fill_rate = filled / n
    cancel_rate = cancelled / n
    reject_rate = rejected / n

    slippages: list[float] = []
    unpriced = 0
    latencies: list[float] = []
    for row in rows:
        ref = _as_float(row.get("ref_price"))
        avg = _as_float(row.get("average_price"))
        if ref is None or avg is None or avg <= 0:
            unpriced += 1
        else:
            slippages.append(_slippage_bps(str(row.get("side") or "buy"), ref, avg))
        submitted = row.get("submitted_at")
        filled_at = row.get("filled_at")
        if submitted is not None and filled_at is not None:
            try:
                delta = (filled_at - submitted).total_seconds()
            except (TypeError, AttributeError):
                delta = None
            if delta is not None and delta >= 0:
                latencies.append(float(delta))
    slip_med = float(np.median(slippages)) if slippages else None
    slip_p90 = float(np.percentile(slippages, 90)) if slippages else None
    latency_med = float(np.median(latencies)) if latencies else None
    return {
        "sufficient": n >= MIN_EXEC_ORDERS,
        "reason": None if n >= MIN_EXEC_ORDERS else f"订单样本不足（{n} < {MIN_EXEC_ORDERS}）",
        "n_orders": n,
        "n_filled": filled,
        "n_cancelled": cancelled,
        "n_rejected": rejected,
        "n_active": active,
        "fill_rate": round(fill_rate, 4),
        "cancel_rate": round(cancel_rate, 4),
        "reject_rate": round(reject_rate, 4),
        "n_priced": len(slippages),
        "n_unpriced": unpriced,
        "slippage_bps_median": round(slip_med, 2) if slip_med is not None else None,
        "slippage_bps_p90": round(slip_p90, 2) if slip_p90 is not None else None,
        "latency_median_sec": round(latency_med, 1) if latency_med is not None else None,
        "price_source": "ref_price（决策时点价）；缺 ref 的订单不计滑点",
    }


def score_execution(evidence: dict[str, Any]) -> tuple[float | None, bool, dict[str, Any]]:
    """执行维分数与红线（成交率 <50% 或 滑点中位 >30bp）。"""
    from backend.shared.eval_scoring import score_from_thresholds

    if not evidence.get("sufficient"):
        return None, False, {
            "insufficient": True,
            "note": evidence.get("reason") or "执行证据不足",
            **{
                k: evidence.get(k)
                for k in ("n_orders", "n_unpriced", "fill_rate", "cancel_rate")
                if evidence.get(k) is not None
            },
        }
    fill_score = score_from_thresholds(
        evidence["fill_rate"],
        [(0.0, 0.0), (0.5, 40.0), (0.8, 70.0), (0.95, 90.0), (1.0, 100.0)],
    )
    slip = evidence.get("slippage_bps_median")
    slip_score = score_from_thresholds(
        slip, [(0.0, 100.0), (10.0, 85.0), (20.0, 65.0), (30.0, 40.0), (60.0, 0.0)]
    )
    reject_score = score_from_thresholds(
        evidence["reject_rate"],
        [(0.0, 100.0), (0.05, 85.0), (0.10, 60.0), (0.25, 25.0), (0.50, 0.0)],
    )
    latency = evidence.get("latency_median_sec")
    latency_score = score_from_thresholds(
        latency, [(0.0, 100.0), (5.0, 85.0), (30.0, 60.0), (120.0, 25.0), (600.0, 0.0)]
    )
    parts = [
        (fill_score, 0.30),
        (slip_score, 0.40 if slip_score is not None else 0.0),
        (reject_score, 0.20),
        (latency_score, 0.10 if latency_score is not None else 0.0),
    ]
    available = [(s, w) for s, w in parts if s is not None and w > 0]
    total = (
        round(sum(s * w for s, w in available) / sum(w for _, w in available), 2)
        if available
        else None
    )
    red = bool(
        evidence["fill_rate"] < FILL_RATE_RED
        or (slip is not None and float(slip) > SLIPPAGE_RED_BPS)
    )
    detail = {
        "insufficient": False,
        **evidence,
        "fill_score": fill_score,
        "slippage_score": slip_score,
        "reject_score": reject_score,
        "latency_score": latency_score,
    }
    if red:
        detail["red_line"] = (
            f"成交率 {evidence['fill_rate']:.0%} < {FILL_RATE_RED:.0%}"
            if evidence["fill_rate"] < FILL_RATE_RED
            else f"滑点中位 {slip:.1f}bp > {SLIPPAGE_RED_BPS:.0f}bp"
        )
    return total, red, detail
