"""来源可靠性与事件强度因子（纯函数，无 IO）。

机构口径：
- 来源不是「好/坏」标签，而是按事件族 × 周期估计的命中率；
- 小样本向层级先验收缩（Beta），避免一条独家稿把权重打满；
- 证据不足时宁可降权/弃权，不把来源名气当 alpha。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: 来源层级先验：官方 > 通讯社 > 主流财经 > 聚合/社交。
#: (alpha, beta) 等价于「先验命中 hits / 先验样本 n」。
TIER_PRIORS: dict[str, tuple[float, float]] = {
    "S": (8.0, 2.0),   # 交易所/监管/公司公告
    "A": (6.0, 3.0),   # 通讯社/一线财经
    "B": (4.0, 4.0),   # 主流媒体/垂直媒体
    "C": (3.0, 5.0),   # 聚合/转载
    "D": (2.0, 6.0),   # 社交/未验证
}

DEFAULT_TIER = "C"


def beta_weight(
    hits: int,
    n: int,
    *,
    alpha: float = 4.0,
    beta: float = 4.0,
) -> float:
    """Beta 后验均值；n=0 时等于先验均值。"""
    h = max(0, int(hits))
    total = max(h, int(n))
    return (h + alpha) / (total + alpha + beta)


def tier_prior(tier: str | None) -> tuple[float, float]:
    return TIER_PRIORS.get(str(tier or DEFAULT_TIER).upper(), TIER_PRIORS[DEFAULT_TIER])


def reliability_weight(
    stats: Mapping[str, Any] | None,
    *,
    tier: str | None = None,
) -> float:
    """从 ``{hits, n}`` 估计来源权重；缺失时退层级先验。"""
    alpha, beta = tier_prior(tier)
    if not stats:
        return beta_weight(0, 0, alpha=alpha, beta=beta)
    return beta_weight(
        int(stats.get("hits") or 0),
        int(stats.get("n") or 0),
        alpha=alpha,
        beta=beta,
    )


def ewma_update(previous: float | None, outcome: float, *, alpha: float = 0.05) -> float:
    """结果反馈的指数滑动平均；首个样本直接取结果。"""
    if previous is None:
        return float(outcome)
    a = min(1.0, max(0.0, float(alpha)))
    return (1.0 - a) * float(previous) + a * float(outcome)


def update_stats(
    stats: Mapping[str, Any] | None,
    *,
    outcome: float,
    weight: float = 1.0,
) -> dict[str, Any]:
    """返回新的 ``{hits, n, ewma}``（不可变；不修改入参）。"""
    current = dict(stats or {})
    hits = float(current.get("hits") or 0.0) + (1.0 if outcome >= 0.5 else 0.0)
    n = float(current.get("n") or 0.0) + 1.0
    ewma = ewma_update(
        current.get("ewma"),
        float(outcome),
        alpha=0.05 * max(0.0, float(weight)),
    )
    return {"hits": int(round(hits)), "n": int(round(n)), "ewma": round(ewma, 6)}


def corroboration_factor(n_independent: int) -> float:
    """独立信源数 → 置信乘数；1 家=1.0，2 家≈1.25，4 家≈1.5，封顶 1.6。"""
    n = max(0, int(n_independent))
    return min(1.6, 1.0 + 0.25 * math.log2(1 + n))


def novelty_factor(novelty: float) -> float:
    """新颖度 → 置信乘数；首次出现=1.0，旧闻重炒最低 0.5。"""
    value = min(1.0, max(0.0, float(novelty)))
    return 0.5 + 0.5 * value


def certainty_factor(certainty: str | None) -> float:
    """确定性 → 置信乘数；传闻不参与高风险决策。"""
    return {
        "official": 1.0,
        "confirmed": 0.9,
        "reported": 0.75,
        "rumor": 0.45,
    }.get(str(certainty or "reported").lower(), 0.6)


def repost_penalty(repost_depth: int) -> float:
    """转载层越深越降权；3 层以上明显折价（研究口径：泛利好 3+ 层 -107bp）。"""
    depth = max(0, int(repost_depth))
    if depth <= 1:
        return 1.0
    if depth == 2:
        return 0.85
    return max(0.5, 0.85 - 0.1 * (depth - 2))


@dataclass(frozen=True, slots=True)
class FactorBreakdown:
    source: float
    corroboration: float
    novelty: float
    certainty: float
    repost: float

    @property
    def multiplier(self) -> float:
        return self.source * self.corroboration * self.novelty * self.certainty * self.repost

    def to_dict(self) -> dict[str, float]:
        return {
            "source": round(self.source, 4),
            "corroboration": round(self.corroboration, 4),
            "novelty": round(self.novelty, 4),
            "certainty": round(self.certainty, 4),
            "repost": round(self.repost, 4),
            "multiplier": round(self.multiplier, 4),
        }


def factor_breakdown(
    *,
    source_stats: Mapping[str, Any] | None = None,
    tier: str | None = None,
    n_independent: int = 1,
    novelty: float = 1.0,
    certainty: str = "reported",
    repost_depth: int = 0,
) -> FactorBreakdown:
    return FactorBreakdown(
        source=reliability_weight(source_stats, tier=tier),
        corroboration=corroboration_factor(n_independent),
        novelty=novelty_factor(novelty),
        certainty=certainty_factor(certainty),
        repost=repost_penalty(repost_depth),
    )
