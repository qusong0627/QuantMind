"""P1-1 因子：BY 多重检验 / 中性化 / 容量 / regime。"""

from __future__ import annotations

import numpy as np
import pytest

from backend.scripts.eval.factor_capacity import (
    capacity_cost_dim,
    capacity_cost_evidence,
)
from backend.scripts.eval.factor_multiple_testing import (
    benjamini_yekutieli,
    family_testing,
)
from backend.scripts.eval.factor_neutral import neutralize_cross_section
from backend.scripts.eval.factor_regime import regime_ic_block, score_regime_block


@pytest.mark.unit
def test_by_qvalues_monotone_and_bounded():
    p = [0.001, 0.01, 0.04, 0.2, 0.9]
    q = benjamini_yekutieli(p)
    assert len(q) == len(p)
    assert all(0.0 <= x <= 1.0 for x in q)
    assert all(q[i] <= q[i + 1] + 1e-12 for i in range(len(q) - 1))
    assert q[0] >= p[0]


@pytest.mark.unit
def test_family_testing_flags_noise_family():
    rng = np.random.default_rng(9)
    series = {
        f"f{i}": rng.normal(0, 0.03, 300) for i in range(30)
    }
    out = family_testing(series)
    assert out["f0"]["family_size"] == 30
    assert out["f0"]["method"] == "benjamini_yekutieli"
    # 纯噪声族里不应有大量通过 FDR 的因子
    assert sum(1 for v in out.values() if v["fdr_pass"]) <= 3


@pytest.mark.unit
def test_neutralize_removes_size_proxy():
    rng = np.random.default_rng(12)
    n = 500
    mcap = rng.normal(10, 1, n)
    industry = np.array(["A", "B", "C", "D", "E"] * (n // 5))
    # 因子 = 市值 + 噪声；收益 = 市值 → 原始 IC 高，中性化后显著下降
    factor = mcap + rng.normal(0, 0.05, n)
    ret = 0.02 * (mcap - mcap.mean()) + rng.normal(0, 0.001, n)
    out = neutralize_cross_section(factor, ret, mcap, industry)
    assert out["sufficient"] is True
    assert abs(out["neutral_ic"]) < abs(out["raw_ic"])


@pytest.mark.unit
def test_neutralize_insufficient_cross_section():
    out = neutralize_cross_section(
        np.array([1.0, 2.0]),
        np.array([0.1, 0.2]),
        np.array([10.0, 11.0]),
        np.array(["A", "B"]),
    )
    assert out["sufficient"] is False


@pytest.mark.unit
def test_capacity_evidence_and_dim():
    series = {
        "turnover": np.full(100, 0.1),
        "q1": np.full(100, 0.0001),
        "q10": np.full(100, 0.0011),
    }
    ev = capacity_cost_evidence(
        series, {"median_amount_wan": 10000.0, "date": "20261123"}
    )
    assert ev["sufficient"] is True
    assert ev["capacity_aum"] > 0
    score, red, detail = capacity_cost_dim(ev)
    assert score is not None
    assert "assumption" in detail


@pytest.mark.unit
def test_regime_ic_block_requires_states():
    block = regime_ic_block(
        [("2026-01-05", 0.05), ("2026-01-06", 0.06)],
        market="FUTURES",
        states={},
    )
    assert block["available"] is False
    assert "regime" in block["reason"]


@pytest.mark.unit
def test_regime_score_flags_two_weak_buckets():
    block = {
        "available": True,
        "market": "CN",
        "min_bucket_days": 15,
        "covered_states": ["bull", "bear", "neutral"],
        "weak_states": ["bear", "neutral"],
        "buckets": {
            "bull": {"n_days": 30, "mean_ic": 0.03},
            "bear": {"n_days": 30, "mean_ic": -0.01},
            "neutral": {"n_days": 30, "mean_ic": -0.02},
        },
        "coverage": 0.9,
    }
    score, red, detail = score_regime_block(block)
    assert red is True
    assert "弱区" in detail["red_line"]
