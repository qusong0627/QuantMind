"""账户/策略收益风险统一口径（P0-5）：TWR、Sharpe、回撤、超额、VaR/CVaR。

**为什么单开**：账户卡原来只有「暴露/归因/风控/资金效率」，没有一维回答
「这账户到底赚不赚钱、赚的是不是风险的补偿」。归因维的窗口超额只是首尾净值差，
遇到出入金就会失真；本模块给出可解释的日度 TWR 与风险调整指标。

纪律：
- 快照净值 ≤0 / today_pnl 缺失 → 该日跳过并计数，绝不填 0（0 会变成 -100%）；
- 样本 < 20 个交易日 → ``sufficient=False``（账户序列天生薄，5 天不谈 Sharpe）；
- 基准缺省 → 超额/信息比率如实缺省，不拿 0 冒充；
- VaR/CVaR 用历史法（95%/99%），样本 < 60 → 缺省。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np

TRADING_DAYS = 252
MIN_PERFORMANCE_DAYS = 20
MIN_VAR_DAYS = 60
# 账户卡/实盘卡 performance 维红线
MAX_DRAWDOWN_RED = -0.30
NEGATIVE_EXCESS_RED = -0.10


def _as_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def daily_returns_from_snapshots(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """日度 TWR 收益：优先 ``today_pnl / 前日 total_asset``，缺失回退净值比。

    返回 ``{returns: [(date, ret)], skipped: n, convention: str}``。
    出入金没有单独字段时，净值比口径会把入金当成收益（MWR 偏差）——在
    ``convention`` 里如实说明，并由调用方带进 detail。
    """
    clean = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        day = str(row.get("date") or "").strip()
        value = _as_float(row.get("total_asset"))
        if day and value is not None and value > 0:
            clean.append((day, value, _as_float(row.get("today_pnl"))))
    clean.sort(key=lambda x: x[0])
    out: list[tuple[str, float]] = []
    skipped = 0
    pnl_used = 0
    for prev, cur in zip(clean, clean[1:], strict=False):
        prev_value, cur_value = prev[1], cur[1]
        pnl = cur[2]
        if pnl is not None:
            ret = float(pnl) / prev_value
            pnl_used += 1
        else:
            ret = cur_value / prev_value - 1.0
        if not math.isfinite(ret):
            skipped += 1
            continue
        # 单日 ±50% 的净值跳变通常是出入金/数据错误，不当收益参与统计
        if abs(ret) > 0.5:
            skipped += 1
            continue
        out.append((cur[0], ret))
    return {
        "returns": out,
        "skipped": skipped + max(0, len(rows or []) - len(clean)),
        "convention": (
            "today_pnl/前日总资产" if pnl_used and pnl_used >= len(out) // 2 else "净值比（未扣出入金，MWR 偏差）"
        ),
        "pnl_days": pnl_used,
        "n_points": len(clean),
    }


def _max_drawdown(returns: np.ndarray) -> float:
    if returns.size == 0:
        return 0.0
    equity = np.cumprod(1.0 + returns)
    peak = np.maximum.accumulate(equity)
    return float(np.min(equity / peak - 1.0))


def var_cvar(returns: np.ndarray, confidence: float = 0.95) -> dict[str, Any]:
    """历史法 VaR/CVaR（正数=损失幅度）；样本 < 60 → 缺省。"""
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    if r.size < MIN_VAR_DAYS:
        return {
            "sufficient": False,
            "reason": f"样本不足（{r.size} < {MIN_VAR_DAYS}）",
            "var": None,
            "cvar": None,
        }
    q = float(np.quantile(r, 1.0 - confidence))
    tail = r[r <= q]
    return {
        "sufficient": True,
        "confidence": confidence,
        "var": round(max(0.0, -q), 6),
        "cvar": round(max(0.0, -float(tail.mean())), 6) if tail.size else None,
        "n": int(r.size),
    }


def performance_metrics(
    rows: Sequence[dict[str, Any]],
    *,
    benchmark: Sequence[tuple[str, float]] | None = None,
    min_days: int = MIN_PERFORMANCE_DAYS,
) -> dict[str, Any]:
    """账户快照 → 收益/风险指标（TWR 口径）。"""
    daily = daily_returns_from_snapshots(rows)
    pairs = daily["returns"]
    r = np.asarray([ret for _d, ret in pairs], dtype=float)
    if r.size < int(min_days):
        return {
            "sufficient": False,
            "reason": f"有效收益天数不足（{r.size} < {min_days}）",
            "n_days": int(r.size),
            "convention": daily["convention"],
            "skipped": daily["skipped"],
        }
    total = float(np.prod(1.0 + r) - 1.0)
    years = r.size / TRADING_DAYS
    annual = float((1.0 + total) ** (1.0 / years) - 1.0) if total > -1.0 and years > 0 else None
    vol = float(np.std(r, ddof=1)) * math.sqrt(TRADING_DAYS)
    std_daily = float(np.std(r, ddof=1))
    # 恒定收益 / 浮点噪声：Sharpe 无定义（不是 0，更不是 1e16）
    sharpe = (
        float(np.mean(r) / std_daily * math.sqrt(TRADING_DAYS))
        if std_daily > 1e-12
        else None
    )
    mdd = _max_drawdown(r)
    calmar = float(annual / abs(mdd)) if annual is not None and mdd < 0 else None
    win_rate = float(np.mean(r > 0))
    worst = sorted(pairs, key=lambda x: x[1])[:5]

    excess_annual = None
    info_ratio = None
    common_days = 0
    if benchmark:
        # 基准收盘 → 日收益，再与账户日收益按日期对齐
        closes = sorted((str(d), float(v)) for d, v in benchmark if v is not None)
        bret: dict[str, float] = {}
        for prev, cur in zip(closes, closes[1:], strict=False):
            if prev[1] > 0:
                bret[cur[0]] = cur[1] / prev[1] - 1.0
        acc = dict(pairs)
        common = sorted(set(acc) & set(bret))
        common_days = len(common)
        if len(common) >= int(min_days):
            diff = np.asarray([acc[d] - bret[d] for d in common], dtype=float)
            excess_annual = float(np.mean(diff) * TRADING_DAYS)
            std_diff = float(np.std(diff, ddof=1))
            info_ratio = float(np.mean(diff) / std_diff * math.sqrt(TRADING_DAYS)) if std_diff > 0 else None

    var95 = var_cvar(r, 0.95)
    var99 = var_cvar(r, 0.99)
    return {
        "sufficient": True,
        "reason": None,
        "n_days": int(r.size),
        "convention": daily["convention"],
        "skipped": daily["skipped"],
        "total_return": round(total, 6),
        "annual_return": round(annual, 6) if annual is not None else None,
        "annual_vol": round(vol, 6),
        "sharpe": round(sharpe, 4) if sharpe is not None else None,
        "max_drawdown": round(mdd, 6),
        "calmar": round(calmar, 4) if calmar is not None else None,
        "win_rate": round(win_rate, 4),
        "worst_days": [
            {"date": d, "return": round(float(v), 6)} for d, v in worst
        ],
        "excess_annual": round(excess_annual, 6) if excess_annual is not None else None,
        "information_ratio": round(info_ratio, 4) if info_ratio is not None else None,
        "var95": var95,
        "var99": var99,
        "benchmark_days": common_days,
    }


def score_performance(metrics: dict[str, Any]) -> tuple[float | None, bool, dict[str, Any]]:
    """收益风险维分数（0-100）与红线判定（纯函数，不依赖 eval_scoring 的阈值语义）。

    合成：Sharpe 35% + 超额 35% + 回撤 20% + 胜率 10%。
    红线：MDD ≤ -30%，或 样本 ≥20 且年化超额 ≤ -10%。
    """
    from backend.shared.eval_scoring import score_from_thresholds

    if not metrics.get("sufficient"):
        return None, False, {"insufficient": True, "note": metrics.get("reason")}
    sharpe = metrics.get("sharpe")
    excess = metrics.get("excess_annual")
    mdd = metrics.get("max_drawdown")
    win = metrics.get("win_rate")
    sharpe_score = score_from_thresholds(
        sharpe, [(-0.5, 0.0), (0.0, 30.0), (0.5, 55.0), (1.0, 80.0), (2.0, 100.0)]
    )
    excess_score = score_from_thresholds(
        excess, [(-0.20, 0.0), (-0.10, 25.0), (0.0, 50.0), (0.10, 80.0), (0.25, 100.0)]
    )
    mdd_score = score_from_thresholds(
        abs(float(mdd or 0.0)),
        [(0.05, 100.0), (0.15, 85.0), (0.30, 60.0), (0.50, 30.0), (0.80, 0.0)],
    )
    win_score = score_from_thresholds(
        win, [(0.3, 0.0), (0.45, 45.0), (0.55, 65.0), (0.7, 90.0), (1.0, 100.0)]
    )
    parts = [
        (sharpe_score, 0.35),
        (excess_score, 0.35 if excess_score is not None else 0.0),
        (mdd_score, 0.20),
        (win_score, 0.10),
    ]
    available = [(s, w) for s, w in parts if s is not None and w > 0]
    total = (
        round(sum(s * w for s, w in available) / sum(w for _, w in available), 2)
        if available
        else None
    )
    red = bool(
        (mdd is not None and float(mdd) <= MAX_DRAWDOWN_RED)
        or (
            excess is not None
            and int(metrics.get("n_days") or 0) >= MIN_PERFORMANCE_DAYS
            and float(excess) <= NEGATIVE_EXCESS_RED
        )
    )
    detail = {
        "insufficient": False,
        "sharpe": sharpe,
        "excess_annual": excess,
        "max_drawdown": mdd,
        "win_rate": win,
        "annual_return": metrics.get("annual_return"),
        "annual_vol": metrics.get("annual_vol"),
        "calmar": metrics.get("calmar"),
        "information_ratio": metrics.get("information_ratio"),
        "var95": metrics.get("var95"),
        "var99": metrics.get("var99"),
        "n_days": metrics.get("n_days"),
        "convention": metrics.get("convention"),
        "sharpe_score": sharpe_score,
        "excess_score": excess_score,
        "mdd_score": mdd_score,
        "win_score": win_score,
    }
    if red:
        detail["red_line"] = (
            f"最大回撤 {mdd:.0%} ≤ {MAX_DRAWDOWN_RED:.0%}"
            if mdd is not None and float(mdd) <= MAX_DRAWDOWN_RED
            else f"年化超额 {excess:.0%} ≤ {NEGATIVE_EXCESS_RED:.0%}（样本 {metrics.get('n_days')} 天）"
        )
    return total, red, detail
