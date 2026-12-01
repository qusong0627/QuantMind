"""评分方法统一引擎（T-P4-05b）——**纯函数唯一实现**（设计《评估与打分体系》§三）。

统一算法：
1) 每维度指标 → 得分映射：截面分位模式（本批对象内 winsorize 5%/95% 后分位映射）
   或绝对模式（阈值表线性/阶梯映射，用于跨期与红线）；
2) 总分 = Σ(维度分 × 权重)（权重和按 100 计；维度缺失 → 剩余权重归一，如实标注）；
3) 红线维度不合格 → 总分封顶 min(总分, 59)；
4) 评级：A ≥85 / B 70-84 / C 60-69 / D <60；低置信（样本不足）→ 评级附 "†"。

纪律：分数不是目的——每个维度必须带 ``detail`` 原始指标，可下钻可复现。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from collections.abc import Sequence

GRADE_A_MIN = 85
GRADE_B_MIN = 70
GRADE_C_MIN = 60
RED_LINE_CAP = 59
# 「最高 B」闸：84 仍是 B，85 才是 A——缺失核心证据时不允许摸到 A。
GRADE_A_CAP = GRADE_A_MIN - 1
# 缺失维度权重占比超过此值 → 最高 B（不许靠剩余权重归一伪装成 A）
DEFAULT_MISSING_WEIGHT_CAP = 0.20
# 任何维度缺省都降低置信度（medium/low），不再静默当高分。
CONFIDENCE_MEDIUM_RATIO = 0.10


def winsorize(
    values: Sequence[float], lower: float = 0.05, upper: float = 0.95
) -> list[float]:
    """按分位裁剪（5%/95%，§三 防单一异常值）；空输入原样返回。"""
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return []
    ordered = sorted(vals)
    n = len(ordered)
    lo = ordered[max(0, min(n - 1, int(lower * n)))]
    hi = ordered[max(0, min(n - 1, int(upper * n) - 1))] if n > 1 else ordered[0]
    if lo > hi:
        lo, hi = hi, lo
    return [min(max(v, lo), hi) for v in vals]


def score_from_quantile(values: Sequence[float], value: float) -> float:
    """截面分位映射：value 在本批（winsorize 后）中的百分位 × 100。"""
    vals = winsorize(values)
    if not vals or value is None:
        return 50.0
    below = sum(1 for v in vals if v < float(value))
    equal = sum(1 for v in vals if v == float(value))
    return round((below + 0.5 * equal) / len(vals) * 100.0, 2)


def score_from_thresholds(
    value: float | None,
    thresholds: Sequence[tuple[float, float]],
    *,
    higher_is_better: bool = True,
) -> float | None:
    """绝对模式：阈值表线性映射。

    ``thresholds``：[(指标值, 分数)]，按指标值升序；higher_is_better=True 时
    指标越大得分越高（反之取反）。超出两端按端点截断；value=None → None。
    """
    if value is None or not thresholds:
        return None
    pts = sorted(thresholds, key=lambda x: x[0])
    v = float(value)
    if v <= pts[0][0]:
        return float(pts[0][1])
    if v >= pts[-1][0]:
        return float(pts[-1][1])
    for (v0, s0), (v1, s1) in zip(pts, pts[1:], strict=False):
        if v0 <= v <= v1:
            ratio = (v - v0) / (v1 - v0) if v1 > v0 else 0.0
            score = s0 + ratio * (s1 - s0)
            return round(score if higher_is_better else _mirror(score), 2)
    return None


def _mirror(score: float) -> float:
    return 100.0 - score


@dataclass(frozen=True)
class DimensionScore:
    """单维度评分（带原始指标证据与红线标记）。"""

    key: str
    label: str
    weight: float
    score: float | None  # None = 该维度本期不可评（权重重归一）
    red_line_failed: bool = False
    detail: dict[str, Any] = field(default_factory=dict)


def grade_for(total: float, low_confidence: bool = False) -> str:
    if total >= GRADE_A_MIN:
        grade = "A"
    elif total >= GRADE_B_MIN:
        grade = "B"
    elif total >= GRADE_C_MIN:
        grade = "C"
    else:
        grade = "D"
    return grade + ("†" if low_confidence else "")


def combine_dimension_scores(
    dims: list[DimensionScore],
    *,
    low_confidence: bool = False,
    core_dims: Sequence[str] = (),
    missing_weight_cap: float = DEFAULT_MISSING_WEIGHT_CAP,
    audit_blocked: bool = False,
    grade_cap: float | None = None,
    cap_reasons: Sequence[str] = (),
) -> dict[str, Any]:
    """加权合成 + 证据闸门：缺失维度不得伪装成 A，审计失败不得出货。

    机构级口径（2026-11-24 起）：
    - 任一维度缺省 → `low_confidence=True`（缺失权重 > 10% 记 low，≤10% 记 medium）；
    - **核心维缺省** 或 **缺失权重 > missing_weight_cap** → 总分封顶 84（最高 B）；
    - ``audit_blocked``（Tier0 产物/数据审计失败）→ 封顶 59（D）；
    - ``grade_cap`` 由外部闸门（体检/治理）传入，取所有 cap 的最小值；
    - ``cap_reasons`` 逐条记录封顶理由，前端可下钻。
    """
    available = [d for d in dims if d.score is not None]
    missing = [d.key for d in dims if d.score is None]
    missing_core = [key for key in core_dims if key in missing]
    total_weight = sum(float(d.weight) for d in dims)
    missing_weight = sum(float(d.weight) for d in dims if d.score is None)
    missing_ratio = (
        round(missing_weight / total_weight, 4) if total_weight > 0 else 1.0
    )
    effective_low = bool(low_confidence)
    if missing:
        effective_low = True
    confidence_level = (
        "unrated"
        if not available
        else (
            "low"
            if effective_low and missing_ratio > CONFIDENCE_MEDIUM_RATIO
            else ("medium" if missing else ("low" if low_confidence else "high"))
        )
    )

    reasons = list(cap_reasons)
    caps: list[float] = []
    if missing_core:
        caps.append(float(GRADE_A_CAP))
        reasons.append(
            "核心维度缺省（"
            + "、".join(missing_core)
            + f"）：证据不完整，最高 B（{GRADE_A_CAP:.0f}）"
        )
    if total_weight > 0 and missing_ratio > float(missing_weight_cap):
        caps.append(float(GRADE_A_CAP))
        reasons.append(
            f"缺失维度权重 {missing_ratio:.0%} > {float(missing_weight_cap):.0%}："
            f"剩余权重归一不得伪装 A，最高 B（{GRADE_A_CAP:.0f}）"
        )
    if audit_blocked:
        caps.append(float(RED_LINE_CAP))
        reasons.append(
            f"Tier0 审计失败：产物/数据不可信，总分封顶 {RED_LINE_CAP}（D）"
        )
    if grade_cap is not None:
        caps.append(float(grade_cap))
        reasons.append(f"外部闸门评级上限 {float(grade_cap):.0f}")
    effective_cap = min(caps) if caps else None

    if weight_sum := sum(float(d.weight) for d in available):
        raw_total = sum(float(d.score) * float(d.weight) for d in available) / weight_sum
        red_failed = [d.key for d in dims if d.red_line_failed]
        capped_by_red = bool(red_failed)
        total = min(raw_total, RED_LINE_CAP) if capped_by_red else raw_total
        if effective_cap is not None:
            total = min(total, effective_cap)
        total = round(total, 1)
        gate_capped = bool(effective_cap is not None and total < raw_total)
        return {
            "score": total,
            "raw_score": round(raw_total, 1),
            "grade": grade_for(total, effective_low),
            "red_line_failed": red_failed,
            "capped": bool(capped_by_red or gate_capped),
            "red_line_capped": capped_by_red,
            "gate_capped": gate_capped,
            "grade_cap": effective_cap,
            "cap_reasons": reasons,
            "audit_blocked": bool(audit_blocked),
            "low_confidence": effective_low,
            "confidence_level": confidence_level,
            "missing_dims": missing,
            "missing_core_dims": missing_core,
            "missing_weight_ratio": missing_ratio,
            "weights_used": {
                d.key: round(float(d.weight) / weight_sum, 4) for d in available
            },
            "dimensions": {
                d.key: {
                    "label": d.label,
                    "score": d.score,
                    "weight": d.weight,
                    "red_line_failed": d.red_line_failed,
                    "detail": d.detail,
                }
                for d in dims
            },
        }
    return {
        "score": None,
        "grade": None,
        "low_confidence": True,
        "confidence_level": "unrated",
        "missing_dims": missing,
        "missing_core_dims": missing_core,
        "missing_weight_ratio": missing_ratio,
        "red_line_failed": [d.key for d in dims if d.red_line_failed],
        "capped": False,
        "red_line_capped": False,
        "gate_capped": False,
        "grade_cap": effective_cap,
        "cap_reasons": reasons,
        "audit_blocked": bool(audit_blocked),
        "dimensions": {
            d.key: {
                "label": d.label,
                "score": d.score,
                "weight": d.weight,
                "red_line_failed": d.red_line_failed,
                "detail": d.detail,
            }
            for d in dims
        },
        "detail": {d.key: d.detail for d in dims},
        "note": "全部维度不可评",
    }
