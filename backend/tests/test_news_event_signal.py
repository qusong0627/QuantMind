"""双轨信号：风险概率或 / 机会 max / 事件分解单测。"""

from __future__ import annotations

from backend.shared.news_event_contract import validate_signal
from backend.shared.news_event_signal import (
    aggregate_opportunity,
    aggregate_risk,
    build_signal,
    score_event,
)


def _event(**overrides):
    doc = {
        "event_id": "evt_1",
        "event_type": "regulatory_investigation",
        "category": "硬利空",
        "certainty": "confirmed",
        "novelty": 1.0,
        "severity_prior": 0.8,
        "first_source": "cls",
        "corroboration": {"n_independent": 3, "repost_depth": 1},
        "evidence": [{"article_id": "1", "quote": "立案调查"}],
        "entities": [{"instrument": "600519.SH"}],
    }
    doc.update(overrides)
    return doc


def test_risk_aggregation_preserves_tail_without_linear_sum():
    assert aggregate_risk([0.5, 0.5]) == 0.75
    assert aggregate_risk([0.0, 0.0]) == 0.0
    assert aggregate_risk([0.99, 0.99]) <= 0.99


def test_opportunity_uses_max_not_average():
    assert aggregate_opportunity([0.2, 0.6, 0.3]) == 0.6
    assert aggregate_opportunity([]) == 0.0


def test_hard_negative_scores_risk_only():
    scored = score_event(_event(), pre5=0.08)
    assert scored["risk"] > 0.0
    assert scored["opportunity"] == 0.0
    assert scored["factors"]["corroboration"] > 1.0


def test_positive_event_scores_opportunity_with_pre5_discount():
    hot = score_event(
        _event(category="硬利好", event_type="earnings_guidance_up", severity_prior=0.6),
        pre5=0.10,
    )
    cold = score_event(
        _event(category="硬利好", event_type="earnings_guidance_up", severity_prior=0.6),
        pre5=0.0,
    )
    assert hot["opportunity"] < cold["opportunity"]


def test_build_signal_is_contract_valid():
    signal = build_signal(
        instrument="600519.SH",
        trade_date="20261205",
        horizon="T+1",
        events=[_event()],
        pre5=0.06,
    )
    doc = signal.to_dict()
    assert validate_signal(doc) == []
    assert doc["risk_score"] > 0
    assert doc["opp_score"] == 0
    assert doc["components"]["n_events"] == 1


def test_neutral_event_produces_zero_signal():
    signal = build_signal(
        instrument="600519.SH",
        trade_date="20261205",
        horizon="T+5",
        events=[_event(category="中性", severity_prior=0.2)],
    )
    assert signal.risk_score == 0.0
    assert signal.opp_score == 0.0
