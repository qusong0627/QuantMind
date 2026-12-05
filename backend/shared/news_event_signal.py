"""事件 → 证券-周期双轨信号（风险 / 机会分开，纯函数）。

纪律：
- 风险分用概率或（1-Π(1-p)）保留尾部；机会分用 max，不平均稀释事件 alpha；
- 两者永不合并成一个 signed sentiment；
- 置信度不足时调用方应弃权（只进 INFO/WATCH），本模块只给读数。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from backend.shared.news_event_contract import (
    NewsSignal,
)
from backend.shared.news_expectation import (
    opportunity_expectation_multiplier,
    risk_expectation_multiplier,
)
from backend.shared.news_source_reliability import factor_breakdown

RISK_CATEGORIES = {"硬利空", "软利空", "泛利空"}
OPPORTUNITY_CATEGORIES = {"硬利好", "治理利好", "泛利好"}

DEFAULT_SEVERITY = {
    "硬利空": 0.80,
    "软利空": 0.50,
    "泛利空": 0.35,
    "硬利好": 0.60,
    "治理利好": 0.45,
    "泛利好": 0.35,
}


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def _severity(event: Mapping[str, Any]) -> float:
    raw = event.get("severity_prior")
    if raw is None:
        raw = DEFAULT_SEVERITY.get(str(event.get("category") or ""), 0.3)
    return _clamp(float(raw))


def _source_stats(
    event: Mapping[str, Any],
    source_stats: Mapping[str, Any] | None,
    horizon: str,
) -> Mapping[str, Any] | None:
    if not source_stats:
        return None
    source_id = str(event.get("first_source") or "")
    family = str(event.get("event_type") or "")
    for key in (
        f"{source_id}|{family}|{horizon}",
        f"{source_id}|{horizon}",
        source_id,
    ):
        value = source_stats.get(key)
        if isinstance(value, Mapping):
            return value
    return None


def score_event(
    event: Mapping[str, Any],
    *,
    source_stats: Mapping[str, Any] | None = None,
    tier: str | None = None,
    pre5: float | None = None,
    volume_ratio: float | None = None,
    horizon: str = "T+1",
) -> dict[str, Any]:
    """单事件 → 风险分/机会分 + 可审计分解。"""
    category = str(event.get("category") or "中性")
    corroboration = event.get("corroboration") or {}
    n_independent = int(corroboration.get("n_independent") or 1)
    repost_depth = int(corroboration.get("repost_depth") or 0)
    novelty = float(event.get("novelty") or 0.0)
    certainty = str(event.get("certainty") or "reported")

    factors = factor_breakdown(
        source_stats=_source_stats(event, source_stats, horizon),
        tier=tier,
        n_independent=n_independent,
        novelty=novelty,
        certainty=certainty,
        repost_depth=repost_depth,
    )
    severity = _severity(event)
    base = severity * factors.multiplier

    risk = 0.0
    opportunity = 0.0
    if category in RISK_CATEGORIES:
        risk = _clamp(base * risk_expectation_multiplier(pre5, volume_ratio))
    elif category in OPPORTUNITY_CATEGORIES:
        opportunity = _clamp(
            base * opportunity_expectation_multiplier(pre5, volume_ratio)
        )

    confidence = _event_confidence(
        n_independent=n_independent,
        novelty=novelty,
        certainty=certainty,
        evidence_count=len(event.get("evidence") or []),
    )
    return {
        "risk": round(risk, 6),
        "opportunity": round(opportunity, 6),
        "confidence": round(confidence, 4),
        "severity": round(severity, 4),
        "novelty": round(float(novelty), 4),
        "n_independent": int(n_independent),
        "factors": factors.to_dict(),
        "expectation": {
            "pre5": None if pre5 is None else round(float(pre5), 6),
            "volume_ratio": None
            if volume_ratio is None
            else round(float(volume_ratio), 4),
        },
    }


def _event_confidence(
    *,
    n_independent: int,
    novelty: float,
    certainty: str,
    evidence_count: int,
) -> float:
    source = min(1.0, max(0, n_independent) / 3.0)
    certainty_map = {"official": 1.0, "confirmed": 0.9, "reported": 0.7, "rumor": 0.35}
    evidence = min(1.0, evidence_count / 2.0)
    score = (
        0.30
        + 0.25 * source
        + 0.15 * _clamp(novelty)
        + 0.20 * certainty_map.get(certainty, 0.6)
        + 0.10 * evidence
    )
    return _clamp(score)


def aggregate_risk(probabilities: Sequence[float], *, cap: float = 0.99) -> float:
    """风险概率或：保留尾部，不因多篇同题而线性堆高。"""
    miss = 1.0
    for value in probabilities:
        miss *= 1.0 - _clamp(value)
    return min(cap, 1.0 - miss)


def aggregate_opportunity(scores: Sequence[float]) -> float:
    """机会取最大：事件 alpha 稀疏，求和/平均都会稀释。"""
    return max((_clamp(x) for x in scores), default=0.0)


def build_signal(
    *,
    instrument: str,
    trade_date: str,
    horizon: str,
    events: Sequence[Mapping[str, Any]],
    source_stats: Mapping[str, Any] | None = None,
    tier: str | None = None,
    pre5: float | None = None,
    volume_ratio: float | None = None,
    model_versions: Mapping[str, str] | None = None,
) -> NewsSignal:
    """多事件 → 一个证券-周期信号（风险/机会双轨）。"""
    scored = [
        score_event(
            event,
            source_stats=source_stats,
            tier=tier,
            pre5=pre5,
            volume_ratio=volume_ratio,
            horizon=horizon,
        )
        for event in events
    ]
    risk = aggregate_risk([x["risk"] for x in scored])
    opportunity = aggregate_opportunity([x["opportunity"] for x in scored])
    confidence = max((x["confidence"] for x in scored), default=0.0)
    return NewsSignal(
        instrument=instrument,
        trade_date=trade_date,
        horizon=horizon,
        risk_score=risk,
        opp_score=opportunity,
        confidence=confidence,
        components={
            "n_events": len(scored),
            "events": scored,
            "pre5": None if pre5 is None else round(float(pre5), 6),
            "volume_ratio": None
            if volume_ratio is None
            else round(float(volume_ratio), 4),
        },
        model_versions={
            "signal": "news_event_signal.v1",
            **dict(model_versions or {}),
        },
    )
