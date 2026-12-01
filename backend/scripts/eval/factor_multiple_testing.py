"""因子多重检验（P1-1）：HAC t → p 值 → Benjamini–Yekutieli q 值。

**为什么必须做**：一个因子库动辄几百个因子，按 |t|>2 挑出来的「显著」里，
期望有 5% 是纯噪声；再叠加参数/窗口搜索，假阳性会成倍放大。BY 控制
任意相关结构下的 FDR（比 BH 更保守），适合因子间高相关的场景。

口径：
- p 值来自日 IC 的 **HAC t**（``stat_tools.hac_t_stat``），不是普通 t；
- 家族 = 同一次评分里的**全部因子**（不是只评的前 N 个）——
  只对 top 20 做校正会把「从 400 个里挑 20 个」的选择偏差洗掉；
- q ≤ 0.10 视为通过 FDR；q > 0.20 触发预测力红线候选（是否红线由卡片决定）。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import numpy as np
from scipy import stats as _stats

from backend.scripts.eval.stat_tools import hac_t_stat

FDR_ALPHA = 0.10
FDR_RED_ALPHA = 0.20


def p_value_from_series(series: Iterable[float], *, lag: int | None = None) -> dict[str, Any]:
    """日 IC 序列 → 双侧 p（HAC t）。"""
    stat = hac_t_stat(list(series), lag=lag)
    if not stat.get("sufficient"):
        return {
            "sufficient": False,
            "reason": stat.get("reason"),
            "p_value": None,
            "t": None,
        }
    t = float(stat["t"])
    p = float(2.0 * (1.0 - _stats.norm.cdf(abs(t))))
    return {
        "sufficient": True,
        "t": round(t, 4),
        "lag": stat.get("lag"),
        "p_value": round(p, 8),
        "n": stat.get("n"),
    }


def benjamini_yekutieli(p_values: list[float]) -> list[float]:
    """BY q 值（与输入同序）。``c(m)=Σ 1/i``；空/全无效返回原长 NaN 列表。"""
    m = len(p_values)
    if m == 0:
        return []
    order = np.argsort(p_values)
    ranked = np.asarray(p_values, dtype=float)[order]
    c_m = float(np.sum(1.0 / np.arange(1, m + 1)))
    q = np.empty(m, dtype=float)
    prev = 1.0
    for idx in range(m - 1, -1, -1):
        rank = idx + 1
        value = ranked[idx] * m / (rank * c_m)
        prev = min(prev, value)
        q[idx] = prev
    out = np.empty(m, dtype=float)
    out[order] = np.clip(q, 0.0, 1.0)
    return out.tolist()


def family_testing(
    ic_series: dict[str, Iterable[float]],
    *,
    alpha: float = FDR_ALPHA,
    red_alpha: float = FDR_RED_ALPHA,
) -> dict[str, dict[str, Any]]:
    """因子族 → 每因子 ``{p_value, q_value, fdr_pass, fdr_red}``。

    不显著的因子也返回 ``p_value=None`` + reason；q 值只对可算 p 的因子做校正，
    其余保持 None（不拿 1.0 冒充「最不显著」）。
    """
    raw: dict[str, dict[str, Any]] = {}
    pvals: list[float] = []
    names: list[str] = []
    for name, series in ic_series.items():
        stat = p_value_from_series(series)
        raw[str(name)] = stat
        if stat.get("sufficient"):
            pvals.append(float(stat["p_value"]))
            names.append(str(name))
    qvals = benjamini_yekutieli(pvals) if pvals else []
    out: dict[str, dict[str, Any]] = {}
    qmap = dict(zip(names, qvals, strict=False))
    for name, stat in raw.items():
        q = qmap.get(name)
        out[name] = {
            **stat,
            "q_value": round(float(q), 8) if q is not None else None,
            "fdr_pass": bool(q is not None and float(q) <= alpha),
            "fdr_red": bool(q is not None and float(q) > red_alpha),
            "family_size": len(pvals),
            "method": "benjamini_yekutieli",
            "alpha": alpha,
            "red_alpha": red_alpha,
        }
    return out


def fdr_detail(entry: dict[str, Any] | None) -> dict[str, Any]:
    """卡片 detail 的统一片段（缺省也带 method 说明，避免读成「没校正」）。"""
    if not entry:
        return {
            "insufficient": True,
            "method": "benjamini_yekutieli",
            "note": "该因子未参与 FDR 家族（p 值不可算或未在家族内）",
        }
    return {
        "p_value": entry.get("p_value"),
        "q_value": entry.get("q_value"),
        "t_hac": entry.get("t"),
        "hac_lag": entry.get("lag"),
        "family_size": entry.get("family_size"),
        "fdr_pass": entry.get("fdr_pass"),
        "fdr_red": entry.get("fdr_red"),
        "method": entry.get("method"),
        "alpha": entry.get("alpha"),
        "note": (
            "p 值来自日 IC 的 HAC t；q 为 BY 校正后的 FDR。"
            "q>0.10 未通过，q>0.20 触发红线候选。"
        ),
    }
