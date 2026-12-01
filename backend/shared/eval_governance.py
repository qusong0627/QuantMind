"""评估治理：**评分 → 动作**的唯一执行点（P2-2）。

任何晋级/降权/停用/观察的判定都必须调用 :func:`decide_action`，禁止各页面
各写一套阈值。输入是评分卡结果（score/grade/red_lines/low_confidence）+
Tier0 审计 + 体检结论 + 治理状态；输出是动作、风险级、所需审批与理由。

动作语义（机构口径）：
- ``promote``：可进入生产/晋级流程（仍需治理审批）；
- ``hold``：维持现状（B 级/证据基本齐但不足以加码）；
- ``watch``：列入观察（低置信/证据缺失/体检 B），不新增资金；
- ``de_risk``：降险（C 级/红线/连续弱化），模型降权、策略减仓、账户限制新增；
- ``block``：禁止（D 级/审计失败/急停/无评分）。

**只给建议与状态，不直接改交易参数**——实际减仓由治理审批后由交易链接线
（本批不碰交易执行链）。
"""

from __future__ import annotations

from typing import Any

POLICY_VERSION = "eval-governance-v1"
ACTIONS = ("promote", "hold", "watch", "de_risk", "block")
RISK_TIERS = ("T1", "T2", "T3")

DEFAULT_TIER_BY_TYPE = {
    "live_account": "T1",
    "strategy": "T1",
    "account": "T2",
    "model": "T2",
    "factor": "T2",
    "daily_selection": "T3",
    "strategy_health": "T2",
}

REQUIRED_APPROVALS = {
    "T1": ("owner", "validator", "risk_owner", "admin"),
    "T2": ("owner", "validator", "admin"),
    "T3": ("owner",),
}


def default_risk_tier(object_type: str) -> str:
    return DEFAULT_TIER_BY_TYPE.get(str(object_type), "T2")


def required_approvals(risk_tier: str) -> list[str]:
    return list(REQUIRED_APPROVALS.get(str(risk_tier), REQUIRED_APPROVALS["T2"]))


def decide_action(
    *,
    object_type: str,
    score: float | None,
    grade: str | None,
    red_line_failed: list[str] | None = None,
    low_confidence: bool = False,
    audit_blocked: bool = False,
    health_verdict: str | None = None,
    risk_tier: str | None = None,
    kill_switch: bool = False,
    review_due: bool = False,
    slo_breach: bool = False,
    approvals: list[str] | None = None,
) -> dict[str, Any]:
    """评分卡结果 → 动作（纯函数，规则唯一出处）。"""
    tier = str(risk_tier or default_risk_tier(object_type)).upper()
    if tier not in RISK_TIERS:
        tier = "T2"
    grade_key = str(grade or "").replace("†", "").strip().upper()
    reds = list(red_line_failed or [])
    reasons: list[str] = []
    action = "hold"

    if kill_switch:
        action = "block"
        reasons.append("治理急停开关已开启：禁止任何新增/晋级，需双人解除")
    elif score is None or not grade_key:
        action = "block"
        reasons.append("无评分/评级：未评估对象不得进入生产")
    elif audit_blocked:
        action = "block"
        reasons.append("Tier0 审计失败：产物/数据不可信")
    elif grade_key == "D":
        action = "block"
        reasons.append("评级 D：不具备投资/生产资格")
    elif str(health_verdict or "").upper() in {"L", "E"}:
        action = "watch"
        reasons.append(f"回测体检 {health_verdict}：统计上站不住/证据不足，不新增资金")
    elif grade_key == "C":
        action = "de_risk"
        reasons.append("评级 C：降险使用（模型降权/策略减仓/账户限制新增）")
    elif low_confidence or reds:
        action = "watch"
        if low_confidence:
            reasons.append("低置信：样本/证据不足")
        if reds:
            reasons.append(f"红线：{'、'.join(reds[:3])}")
    elif grade_key == "B":
        action = "hold"
        reasons.append("评级 B：维持现状（收益来源/证据仍需观察）")
    elif grade_key == "A":
        action = "promote"
        reasons.append("评级 A + 无红线 + 非低置信：可进入晋级审批")
    else:
        action = "watch"
        reasons.append(f"未知评级 {grade!r}：保守列入观察")

    if review_due and action == "promote":
        action = "watch"
        reasons.append("年审到期：先完成年度复核再晋级")
    if slo_breach and action in {"promote", "hold"}:
        action = "de_risk"
        reasons.append("SLO 违约：先降险，人工确认后再恢复")

    required = required_approvals(tier)
    approved = set(approvals or [])
    missing = [role for role in required if role not in approved]
    if action == "promote" and missing:
        # 审批不齐不改变动作（动作仍是 promote），但明确「未批准」状态
        reasons.append(f"待审批：{missing}")
    return {
        "action": action,
        "risk_tier": tier,
        "policy_version": POLICY_VERSION,
        "reasons": reasons,
        "required_approvals": required,
        "missing_approvals": missing,
        "approved": not missing,
        "score": score,
        "grade": grade,
        "low_confidence": bool(low_confidence),
        "red_line_failed": reds,
        "audit_blocked": bool(audit_blocked),
        "health_verdict": health_verdict,
        "kill_switch": bool(kill_switch),
        "review_due": bool(review_due),
        "slo_breach": bool(slo_breach),
        "note": "动作是建议与治理状态，不直接改交易参数；执行需审批后接线",
    }


def action_from_result(result: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    """评分卡结果 → 动作（便捷入口；状态字段从 inputs_version 自动提取）。"""
    inputs = result.get("inputs_version") or {}
    audit = inputs.get("audit") or {}
    health = inputs.get("health") or {}
    governance = inputs.get("governance") or {}
    return decide_action(
        object_type=str(result.get("object_type") or ""),
        score=result.get("score"),
        grade=result.get("grade"),
        red_line_failed=result.get("red_line_failed") or [],
        low_confidence=bool(result.get("low_confidence")),
        audit_blocked=bool(audit.get("blocked") or result.get("audit_blocked")),
        health_verdict=health.get("verdict"),
        risk_tier=governance.get("risk_tier"),
        kill_switch=bool(governance.get("kill_switch")),
        review_due=bool(governance.get("review_due")),
        slo_breach=bool(governance.get("slo_breach")),
        approvals=governance.get("approvals"),
        **overrides,
    )
