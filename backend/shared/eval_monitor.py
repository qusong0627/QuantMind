"""监控 SLO（P2-4）：IC 衰减 / PSI / 跟踪误差 / 换手 / 滑点 / 拒单率。

规则唯一出处 ``SLO_RULES``；``evaluate_metrics`` 是纯函数。违约只做三件事：
1) 写治理事件（``slo_breach``）；2) 可选把治理对象状态置 ``de_risked``；
3) 写 Redis 建议键 ``qm:eval:derisk:{type}:{id}``（TTL 到人工覆盖）。
**不改交易参数**——交易侧是否读取该键需单独授权接入。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

SLO_VERSION = "eval-slo-v1"
DERISK_KEY = "qm:eval:derisk:{object_type}:{object_id}"
DERISK_TTL_SECONDS = 3 * 24 * 3600

# 规则：metric -> (direction, warn, breach)。direction: "high" 越大越差 / "low" 越小越差
SLO_RULES: dict[str, dict[str, tuple[str, float, float]]] = {
    "model": {
        "ic_mean_20": ("low", 0.01, 0.0),
        "ic_drift": ("low", -0.01, -0.03),
        "psi": ("high", 0.20, 0.30),
        "coverage": ("low", 0.90, 0.80),
    },
    "factor": {
        "mean_ic": ("low", 0.01, 0.0),
        "coverage": ("low", 0.90, 0.80),
        "max_corr": ("high", 0.90, 0.95),
    },
    "strategy": {
        "tracking_error": ("high", 0.10, 0.15),
        "slippage_bps": ("high", 20.0, 30.0),
        "max_drawdown": ("low", -0.20, -0.30),
        "turnover": ("high", 12.0, 24.0),
    },
    "account": {
        "max_drawdown": ("low", -0.20, -0.30),
        "excess_annual": ("low", -0.05, -0.10),
        "reject_rate": ("high", 0.05, 0.10),
    },
    "live_account": {
        "tracking_error": ("high", 0.10, 0.15),
        "max_drawdown": ("low", -0.20, -0.30),
        "reject_rate": ("high", 0.05, 0.10),
        "slippage_bps": ("high", 20.0, 30.0),
    },
    "daily_selection": {
        "mean_excess": ("low", 0.0, -0.02),
        "hit_rate": ("low", 0.45, 0.35),
    },
}


def _status_for(value: float, rule: tuple[str, float, float]) -> str:
    direction, warn, breach = rule
    if direction == "high":
        if value >= breach:
            return "breach"
        if value >= warn:
            return "warn"
    else:
        if value <= breach:
            return "breach"
        if value <= warn:
            return "warn"
    return "ok"


def evaluate_metrics(object_type: str, metrics: dict[str, Any]) -> dict[str, Any]:
    """对象指标 → 逐项 SLO 状态与总体状态（纯函数）。"""
    rules = SLO_RULES.get(str(object_type), {})
    if not rules:
        return {
            "status": "unrated",
            "checks": [],
            "reason": f"{object_type} 无 SLO 规则",
            "policy_version": SLO_VERSION,
        }
    checks: list[dict[str, Any]] = []
    for metric, rule in rules.items():
        raw = metrics.get(metric)
        if raw is None:
            checks.append(
                {
                    "metric": metric,
                    "value": None,
                    "status": "insufficient",
                    "rule": {"direction": rule[0], "warn": rule[1], "breach": rule[2]},
                }
            )
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = None
        if value is None:
            checks.append(
                {
                    "metric": metric,
                    "value": None,
                    "status": "insufficient",
                    "rule": {"direction": rule[0], "warn": rule[1], "breach": rule[2]},
                }
            )
            continue
        checks.append(
            {
                "metric": metric,
                "value": value,
                "status": _status_for(value, rule),
                "rule": {"direction": rule[0], "warn": rule[1], "breach": rule[2]},
            }
        )
    statuses = {c["status"] for c in checks}
    overall = (
        "breach"
        if "breach" in statuses
        else ("warn" if "warn" in statuses else ("ok" if "ok" in statuses else "unrated"))
    )
    return {
        "status": overall,
        "checks": checks,
        "breached": [c["metric"] for c in checks if c["status"] == "breach"],
        "warned": [c["metric"] for c in checks if c["status"] == "warn"],
        "insufficient": [c["metric"] for c in checks if c["status"] == "insufficient"],
        "policy_version": SLO_VERSION,
    }


def extract_metrics(
    object_type: str, dimensions: dict[str, Any], inputs_version: dict[str, Any]
) -> dict[str, Any]:
    """评分卡 dimensions/inputs_version → SLO 指标（缺省 None，不填 0）。"""

    def _detail(dim: str) -> dict[str, Any]:
        return ((dimensions.get(dim) or {}).get("detail") or {})

    metrics: dict[str, Any] = {}
    if object_type == "model":
        health = _detail("rolling_health")
        metrics["ic_mean_20"] = health.get("ic_mean_20")
        if health.get("ic_mean_20") is not None and health.get("ic_mean_60") is not None:
            metrics["ic_drift"] = float(health["ic_mean_20"]) - float(health["ic_mean_60"])
        coverage = health.get("coverage") or {}
        if coverage.get("n_days_total"):
            metrics["coverage"] = float(coverage.get("n_days_ok") or 0) / float(
                coverage["n_days_total"]
            )
        metrics["psi"] = (inputs_version.get("psi") or {}).get("value")
    elif object_type == "factor":
        predictive = _detail("predictive")
        metrics["mean_ic"] = predictive.get("mean_ic")
        metrics["coverage"] = _detail("coverage").get("mean_coverage")
        metrics["max_corr"] = _detail("independence").get("max_corr")
    elif object_type == "strategy":
        metrics["tracking_error"] = _detail("consistency").get("te_ann")
        metrics["max_drawdown"] = _detail("risk").get("max_drawdown")
        metrics["turnover"] = _detail("cost").get("annual_turnover")
        metrics["slippage_bps"] = (inputs_version.get("tca") or {}).get(
            "slippage_bps_median"
        )
    elif object_type in {"account", "live_account"}:
        perf = _detail("performance")
        metrics["max_drawdown"] = perf.get("max_drawdown")
        metrics["excess_annual"] = perf.get("excess_annual")
        execution = _detail("execution")
        metrics["reject_rate"] = execution.get("reject_rate")
        metrics["slippage_bps"] = execution.get("slippage_bps_median")
        parity = inputs_version.get("parity") or {}
        if parity.get("available"):
            metrics["tracking_error"] = parity.get("te_ann")
    elif object_type == "daily_selection":
        realized = _detail("realized")
        metrics["mean_excess"] = realized.get("mean_excess")
        if realized.get("net_excess") is not None:
            metrics["mean_excess"] = realized.get("net_excess")
        metrics["hit_rate"] = realized.get("hit_rate")
    return {k: v for k, v in metrics.items() if v is not None}


async def record_breach(
    *,
    object_type: str,
    object_id: str,
    tenant_id: str,
    evaluation: dict[str, Any],
    apply_derisk: bool,
) -> dict[str, Any]:
    """写治理事件 + 可选 de_risk + Redis 建议键。返回执行摘要。"""
    from backend.shared.eval_governance_store import (
        append_event,
        get_object,
        has_recent_event,
        transition,
    )

    result: dict[str, Any] = {
        "object_type": object_type,
        "object_id": object_id,
        "status": evaluation.get("status"),
        "breached": evaluation.get("breached") or [],
        "derisk_applied": False,
        "redis_written": False,
        "errors": [],
    }
    if evaluation.get("status") not in {"warn", "breach"}:
        return result
    event_type = "slo_breach" if evaluation["status"] == "breach" else "slo_warn"
    try:
        deduped = await has_recent_event(
            object_type=object_type,
            object_id=object_id,
            event_type=event_type,
            tenant_id=tenant_id,
            hours=20,
        )
        result["event_deduped"] = deduped
        if not deduped:
            await append_event(
                object_type=object_type,
                object_id=object_id,
                tenant_id=tenant_id,
                event_type=event_type,
                from_status=None,
                to_status=None,
                actor="eval_monitor",
                reason="；".join(
                    evaluation.get("breached") or evaluation.get("warned") or []
                ),
                payload=evaluation,
            )
    except Exception as exc:  # noqa: BLE001 — 事件写失败要留痕
        result["errors"].append(f"append_event: {exc}")
    if apply_derisk and evaluation["status"] == "breach":
        try:
            current = await get_object(object_type, object_id, tenant_id=tenant_id)
            if current and current.get("status") not in {"retired", "de_risked"}:
                await transition(
                    object_type=object_type,
                    object_id=object_id,
                    to_status="de_risked",
                    actor="eval_monitor",
                    tenant_id=tenant_id,
                    reason="SLO breach 自动降险（人工可覆盖）",
                )
            result["derisk_applied"] = True
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"de_risk: {exc}")
    try:
        from backend.services.trade_shared.redis_client import get_redis as get_trade_redis
        from backend.shared.redis_unwrap import raw_redis_client

        raw = raw_redis_client(get_trade_redis())
        if raw is not None:
            raw.setex(
                DERISK_KEY.format(object_type=object_type, object_id=object_id),
                DERISK_TTL_SECONDS,
                json.dumps(
                    {
                        "status": evaluation.get("status"),
                        "breached": evaluation.get("breached"),
                        "at": datetime.now(timezone.utc).isoformat(),
                        "policy_version": SLO_VERSION,
                    },
                    ensure_ascii=False,
                ),
            )
            result["redis_written"] = True
    except Exception as exc:  # noqa: BLE001 — Redis 不可用不影响事件
        result["errors"].append(f"redis: {exc}")
    return result
