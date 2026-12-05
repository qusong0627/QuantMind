"""期望差因子：新闻前的价格/量能是否已经把事件 price-in。

研究口径（2026-11-18）：
- 硬利空 + pre5>5%：T+1 回避 +186.8bp/事件（t=2.81）；
- 利好 + pre5>5%：5 日 -103bp（不追）。
因此风险与机会使用不对称乘数，绝不共用一个 signed sentiment。
"""

from __future__ import annotations

import math

#: 新闻前异常放量的经验阈值：超过 1.5× 视为「可能已泄露/已交易」。
VOLUME_ATTENTION_RATIO = 1.5


def risk_expectation_multiplier(
    pre5: float | None,
    volume_ratio: float | None = None,
    *,
    price_alpha: float = 2.0,
    volume_gamma: float = 0.2,
    cap: float = 3.0,
) -> float:
    """利空：涨得越多/量越异常，增量风险越大（乘数 ≥1）。"""
    price = max(0.0, float(pre5 or 0.0))
    volume = max(0.0, float(volume_ratio or 0.0) - VOLUME_ATTENTION_RATIO)
    factor = 1.0 + price_alpha * price + volume_gamma * volume
    return max(1.0, min(cap, factor))


def opportunity_expectation_multiplier(
    pre5: float | None,
    volume_ratio: float | None = None,
    *,
    price_beta: float = 2.0,
    volume_gamma: float = 0.3,
) -> float:
    """利好：涨得越多/量越异常，剩余空间越小（乘数 ∈ (0,1]，指数衰减）。"""
    price = max(0.0, float(pre5 or 0.0))
    volume = max(0.0, float(volume_ratio or 0.0) - VOLUME_ATTENTION_RATIO)
    return math.exp(-price_beta * price - volume_gamma * volume)


def expectation_gap(
    pre5: float | None,
    volume_ratio: float | None = None,
) -> dict[str, float]:
    """给信号组件/审计用的期望差读数。"""
    return {
        "pre5": round(float(pre5 or 0.0), 6),
        "volume_ratio": round(float(volume_ratio or 1.0), 4),
        "risk_multiplier": round(risk_expectation_multiplier(pre5, volume_ratio), 4),
        "opportunity_multiplier": round(
            opportunity_expectation_multiplier(pre5, volume_ratio), 4
        ),
    }
