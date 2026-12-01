"""P0-1 评分闸门：缺失维度不得伪装 A。"""

from __future__ import annotations

import pytest

from backend.shared.eval_scoring import DimensionScore, combine_dimension_scores


def _dim(key: str, score: float | None, weight: float = 25.0) -> DimensionScore:
    return DimensionScore(key, key, weight, score, False, {})


@pytest.mark.unit
def test_missing_core_dim_caps_at_b():
    dims = [
        _dim("predictive", 95.0),
        _dim("coverage", 95.0),
        _dim("stability", None),
        _dim("independence", 95.0),
    ]
    out = combine_dimension_scores(dims, core_dims=("predictive", "stability"))
    assert out["score"] <= 84
    assert out["grade"] != "A"
    assert out["low_confidence"] is True
    assert "stability" in out["missing_core_dims"]
    assert out["gate_capped"] is True
    assert any("核心维度缺省" in r for r in out["cap_reasons"])


@pytest.mark.unit
def test_missing_weight_over_20pct_caps():
    dims = [
        _dim("a", 95.0, 30.0),
        _dim("b", 95.0, 30.0),
        _dim("c", None, 40.0),
    ]
    out = combine_dimension_scores(dims)
    assert out["score"] <= 84
    assert out["missing_weight_ratio"] == 0.4
    assert any("缺失维度权重" in r for r in out["cap_reasons"])


@pytest.mark.unit
def test_small_missing_weight_downgrades_confidence_only():
    dims = [_dim("a", 90.0, 90.0), _dim("b", None, 10.0)]
    out = combine_dimension_scores(dims)
    assert out["score"] == pytest.approx(90.0)
    assert out["low_confidence"] is True
    assert out["confidence_level"] == "medium"
    assert not out["gate_capped"]


@pytest.mark.unit
def test_audit_blocked_caps_at_d():
    dims = [_dim("a", 95.0)]
    out = combine_dimension_scores(dims, audit_blocked=True)
    assert out["score"] == 59.0
    assert out["grade"].startswith("D")
    assert out["audit_blocked"] is True


@pytest.mark.unit
def test_external_grade_cap_is_min_of_caps():
    dims = [_dim("a", 95.0)]
    out = combine_dimension_scores(dims, grade_cap=70.0, cap_reasons=["体检 B"])
    assert out["score"] == 70.0
    assert out["grade"].startswith("B")
    assert "体检 B" in out["cap_reasons"]


@pytest.mark.unit
def test_all_missing_stays_unrated():
    out = combine_dimension_scores([_dim("a", None)])
    assert out["score"] is None
    assert out["grade"] is None
    assert out["confidence_level"] == "unrated"
