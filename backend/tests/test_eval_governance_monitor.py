"""P2-2/P2-3/P2-4 治理动作、SLO 与评分校准。"""

from __future__ import annotations

import pytest

from backend.shared.eval_governance import (
    decide_action,
    default_risk_tier,
    required_approvals,
)
from backend.shared.eval_monitor import evaluate_metrics, extract_metrics
from backend.scripts.eval.score_calibration import calibrate_rows
from backend.scripts.eval.daily_selection import calibration_from_history


@pytest.mark.unit
def test_action_a_promote_needs_approvals():
    out = decide_action(
        object_type="model",
        score=92.0,
        grade="A",
        red_line_failed=[],
        low_confidence=False,
        audit_blocked=False,
        health_verdict="A",
    )
    assert out["action"] == "promote"
    assert out["risk_tier"] == "T2"
    assert out["approved"] is False
    assert set(out["missing_approvals"]) == set(required_approvals("T2"))


@pytest.mark.unit
def test_action_blocking_rules():
    assert decide_action(
        object_type="model", score=None, grade=None
    )["action"] == "block"
    assert decide_action(
        object_type="model", score=90, grade="A", audit_blocked=True
    )["action"] == "block"
    assert decide_action(
        object_type="model", score=20, grade="D"
    )["action"] == "block"
    assert decide_action(
        object_type="model", score=90, grade="A", kill_switch=True
    )["action"] == "block"


@pytest.mark.unit
def test_action_derisk_and_watch():
    assert decide_action(
        object_type="strategy", score=65, grade="C"
    )["action"] == "de_risk"
    assert decide_action(
        object_type="model", score=90, grade="A", low_confidence=True
    )["action"] == "watch"
    assert decide_action(
        object_type="model", score=90, grade="A", health_verdict="L"
    )["action"] == "watch"
    assert decide_action(
        object_type="model", score=80, grade="B"
    )["action"] == "hold"


@pytest.mark.unit
def test_review_due_blocks_promote():
    out = decide_action(
        object_type="model", score=92, grade="A", review_due=True
    )
    assert out["action"] == "watch"
    assert any("年审" in r for r in out["reasons"])


@pytest.mark.unit
def test_default_tiers():
    assert default_risk_tier("live_account") == "T1"
    assert default_risk_tier("daily_selection") == "T3"
    assert default_risk_tier("unknown") == "T2"


@pytest.mark.unit
def test_slo_model_breach_and_warn():
    breach = evaluate_metrics(
        "model", {"ic_mean_20": -0.01, "ic_drift": -0.05, "coverage": 0.7}
    )
    assert breach["status"] == "breach"
    assert "ic_mean_20" in breach["breached"]
    warn = evaluate_metrics("model", {"ic_mean_20": 0.005, "coverage": 0.95})
    assert warn["status"] == "warn"
    assert "ic_mean_20" in warn["warned"]


@pytest.mark.unit
def test_extract_metrics_from_dimensions():
    dims = {
        "performance": {
            "detail": {"max_drawdown": -0.35, "excess_annual": -0.12}
        },
        "execution": {"detail": {"reject_rate": 0.02, "slippage_bps_median": 12.0}},
    }
    metrics = extract_metrics("account", dims, {})
    assert metrics["max_drawdown"] == -0.35
    assert metrics["excess_annual"] == -0.12
    assert "tracking_error" not in metrics


@pytest.mark.unit
def test_score_calibration_buckets():
    rows = [
        {"score": 90 + i, "dimensions": {"realized": {"detail": {"mean_excess": 0.05}}}}
        for i in range(10)
    ] + [
        {"score": 40 + i, "dimensions": {"realized": {"detail": {"mean_excess": -0.05}}}}
        for i in range(10)
    ]
    out = calibrate_rows(rows, dim_key="realized", metric_key="mean_excess")
    assert out["sufficient"] is True
    assert out["monotonic"] is True
    assert out["spearman"] > 0.8


@pytest.mark.unit
def test_daily_selection_calibration_insufficient():
    dim = calibration_from_history(
        [
            {
                "snapshot_date": f"2026-01-{i + 1:02d}",
                "dimensions": {
                    "quality": {"detail": {"top_rank_pct": 0.9}},
                    "realized": {"detail": {"mean_excess": 0.02}},
                },
            }
            for i in range(3)
        ]
    )
    assert dim.score is None
    assert dim.detail["insufficient"] is True


@pytest.mark.unit
def test_daily_selection_calibration_monotone():
    history = []
    for i in range(12):
        history.append(
            {
                "snapshot_date": f"2026-01-{i + 1:02d}",
                "dimensions": {
                    "quality": {"detail": {"top_rank_pct": 0.5 + i * 0.03}},
                    "realized": {"detail": {"mean_excess": -0.01 + i * 0.002}},
                },
            }
        )
    dim = calibration_from_history(history)
    assert dim.score is not None
    assert dim.detail["monotonic"] is True
    assert dim.detail["spearman"] > 0.9
