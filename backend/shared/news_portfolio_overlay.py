"""新闻风险 overlay：只减仓/禁买，不加仓（纯函数）。

机构纪律：
- 新闻层不发起买入；
- overlay 只对已有持仓做「风险减仓」建议，且单标的有上限；
- 机会分不进入 overlay（机会只影响排序 tilt，由调用方另行处理）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

DEFAULT_RISK_THRESHOLD = 0.60
DEFAULT_MAX_REDUCE_RATIO = 0.30


def _signal_map(signals: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    out: dict[str, Mapping[str, Any]] = {}
    for signal in signals:
        instrument = str(signal.get("instrument") or "").strip()
        if instrument:
            out[instrument] = signal
    return out


def apply_news_overlay(
    positions: Sequence[Mapping[str, Any]],
    signals: Sequence[Mapping[str, Any]],
    *,
    risk_threshold: float = DEFAULT_RISK_THRESHOLD,
    max_reduce_ratio: float = DEFAULT_MAX_REDUCE_RATIO,
) -> list[dict[str, Any]]:
    """返回新的持仓建议列表（不修改入参）。

    输入 position: {instrument, weight, [market_value]}
    输入 signal:   {instrument, risk_score, [confidence]}
    """
    by_instrument = _signal_map(signals)
    out: list[dict[str, Any]] = []
    for position in positions:
        current = dict(position)
        instrument = str(current.get("instrument") or "").strip()
        weight = float(current.get("weight") or 0.0)
        signal = by_instrument.get(instrument)
        risk = float(signal.get("risk_score") or 0.0) if signal else 0.0
        if risk < risk_threshold or weight <= 0:
            current.update(
                {
                    "risk_score": round(risk, 4),
                    "action": "hold",
                    "reduce_ratio": 0.0,
                    "target_weight": weight,
                }
            )
            out.append(current)
            continue

        # 风险越高减得越多，但单标的减仓比例有上限。
        ratio = min(max_reduce_ratio, max_reduce_ratio * risk)
        current.update(
            {
                "risk_score": round(risk, 4),
                "action": "reduce",
                "reduce_ratio": round(ratio, 4),
                "target_weight": round(weight * (1.0 - ratio), 6),
                "reason": "news_risk_overlay",
            }
        )
        out.append(current)
    return out


def overlay_summary(overlaid: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """给决策/审计用的汇总读数。"""
    reduces = [row for row in overlaid if row.get("action") == "reduce"]
    return {
        "n_positions": len(overlaid),
        "n_reduce": len(reduces),
        "instruments": [str(row.get("instrument") or "") for row in reduces],
        "max_reduce_ratio": max(
            (float(row.get("reduce_ratio") or 0.0) for row in reduces),
            default=0.0,
        ),
    }
