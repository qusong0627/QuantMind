"""新闻中台 3.0 事件契约 / 决策日志记录单测。"""

from __future__ import annotations

from backend.shared.news_decision_log import build_decision_record
from backend.shared.news_event_contract import (
    canonical_event_type,
    event_fingerprint,
    validate_decision_record,
    validate_event,
    validate_signal,
)


def _event(**overrides):
    doc = {
        "event_id": "evt_1",
        "market": "CN",
        "event_type": "立案调查",
        "category": "硬利空",
        "direction": "利空",
        "certainty": "confirmed",
        "status": "developing",
        "first_source": "财联社",
        "first_published_at": "2026-12-05T09:31:00+08:00",
        "novelty": 1.0,
        "severity_prior": 0.8,
        "entities": [
            {"instrument": "600519.SH", "role": "subject", "match_level": "L1"}
        ],
        "evidence": [{"article_id": "1", "quote": "证监会决定对公司立案调查"}],
    }
    doc.update(overrides)
    return doc


def test_valid_event_has_no_errors():
    assert validate_event(_event()) == []


def test_event_rejects_missing_first_source_and_bad_enum():
    errs = validate_event(_event(first_source="", certainty="maybe"))
    assert "first_source:empty" in errs
    assert any(x.startswith("certainty:invalid") for x in errs)


def test_event_rejects_out_of_range_scores():
    errs = validate_event(_event(novelty=1.2, severity_prior=-0.1))
    assert any(x.startswith("novelty:out_of_range") for x in errs)
    assert any(x.startswith("severity_prior:out_of_range") for x in errs)


def test_canonical_event_type_maps_legacy_chinese():
    assert canonical_event_type("立案调查") == "regulatory_investigation"
    assert canonical_event_type("custom_type") == "custom_type"
    assert canonical_event_type("") == ""


def test_event_fingerprint_is_stable_and_order_independent():
    a = event_fingerprint(
        market="CN",
        event_type="立案调查",
        instruments=["600519.SH", "000001.SZ"],
        first_published_at="2026-12-05T09:31:00+08:00",
    )
    b = event_fingerprint(
        market="CN",
        event_type="regulatory_investigation",
        instruments=["000001.SZ", "600519.SH"],
        first_published_at="2026-12-05T09:31:00+08:00",
    )
    assert a == b
    assert a.startswith("evt_")


def test_signal_validation():
    good = {
        "instrument": "600519.SH",
        "trade_date": "20261205",
        "horizon": "T+1",
        "risk_score": 0.7,
        "opp_score": 0.1,
        "confidence": 0.8,
    }
    assert validate_signal(good) == []
    assert any(x.startswith("horizon:invalid") for x in validate_signal({**good, "horizon": "T+2"}))
    assert any(x.startswith("risk_score") for x in validate_signal({**good, "risk_score": 1.2}))


def test_build_decision_record_from_mapping():
    decision = {
        "decision_id": "20261205-600519.SH-1",
        "code": "600519.SH",
        "as_of": "2026-12-05T10:01:00+08:00",
        "decision": "P0",
        "action": "reduce",
        "confidence": 0.78,
        "pre5": 0.07,
        "source_quality": -0.2,
        "reason_code": "hard_risk_high_pre5",
    }
    record = build_decision_record(
        decision,
        event_ids=["evt_1"],
        input_article_ids=["1", "2"],
        evidence=[{"article_id": "1", "quote": "立案调查"}],
    )
    assert record["market"] == "CN"
    assert record["instrument"] == "600519.SH"
    assert record["level"] == "P0"
    assert record["model_versions"]["decision"] == "news_decision.v1"
    assert validate_decision_record(record) == []


def test_log_decisions_sync_falls_back_to_jsonl(monkeypatch, tmp_path):
    import backend.shared.news_decision_log as log_mod

    def _no_db():
        raise RuntimeError("db down")

    monkeypatch.setattr(log_mod, "_connect_sync", _no_db)
    decision = {
        "decision_id": "20261205-600519.SH-1",
        "code": "600519.SH",
        "as_of": "2026-12-05T10:01:00+08:00",
        "decision": "P0",
        "action": "reduce",
        "confidence": 0.78,
    }
    fallback = tmp_path / "decision_log.jsonl"
    assert log_mod.log_decisions_sync([decision], fallback_path=fallback) == 1
    assert fallback.exists()
    assert "20261205-600519.SH-1" in fallback.read_text(encoding="utf-8")


def test_decision_record_rejects_bad_action():
    record = {
        "decision_id": "d1",
        "as_of": "2026-12-05T10:01:00+08:00",
        "action": "buy",
        "level": "P0",
        "instrument": "600519.SH",
    }
    assert any(x.startswith("action:invalid") for x in validate_decision_record(record))
