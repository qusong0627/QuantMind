"""LLM 结构化抽取 + 证据门单测。"""

from __future__ import annotations

import json
from pathlib import Path

from backend.shared.news_llm_extract import (
    extract_with_llm,
    normalize_extraction,
    validate_extraction,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"

SOURCE = "公司今晚公告：证监会决定对公司立案调查，后续将积极配合。"


def _payload(**overrides):
    doc = {
        "event_type": "立案调查",
        "category": "硬利空",
        "direction": "利空",
        "certainty": "official",
        "horizon": "T+1",
        "severity_prior": 0.85,
        "entities": [
            {"instrument": "600519.SH", "role": "subject", "match_level": "L1"}
        ],
        "evidence": [{"article_id": "42", "quote": "证监会决定对公司立案调查"}],
    }
    doc.update(overrides)
    return doc


def test_valid_extraction_passes_evidence_gate():
    ok = _payload()
    assert validate_extraction(ok, SOURCE) == []
    normalized = normalize_extraction(ok, article_id="42")
    assert normalized["event_type"] == "regulatory_investigation"
    assert normalized["entities"][0]["instrument"] == "600519.SH"
    assert normalized["evidence"][0]["quote"] == "证监会决定对公司立案调查"


def test_quote_not_in_source_is_rejected():
    payload = _payload(evidence=[{"article_id": "42", "quote": "这句话原文没有"}])
    errs = validate_extraction(payload, SOURCE)
    assert "evidence[0]:quote_not_found" in errs


def test_missing_evidence_is_rejected():
    errs = validate_extraction(_payload(evidence=[]), SOURCE)
    assert "evidence:empty" in errs


def test_extract_with_llm_parses_json_and_normalizes():
    def fake_llm(_prompt: str) -> str:
        return "```json\n" + json.dumps(_payload(), ensure_ascii=False) + "\n```"

    result = extract_with_llm(SOURCE, fake_llm, article_id="42")
    assert result.ok is True
    assert result.payload is not None
    assert result.payload["event_type"] == "regulatory_investigation"


def test_extract_with_llm_rejects_bad_json():
    result = extract_with_llm(SOURCE, lambda _prompt: "not json")
    assert result.ok is False
    assert "json_parse_failed" in result.errors


def test_gold_seed_passes_evidence_gate():
    cases = json.loads((FIXTURES / "news_gold_seed.json").read_text(encoding="utf-8"))
    assert len(cases) >= 5
    for case in cases:
        errors = validate_extraction(case["payload"], case["source_text"])
        assert errors == [], f"{case['name']}: {errors}"


def test_extract_with_llm_rejects_hallucinated_quote():
    bad = _payload(evidence=[{"article_id": "42", "quote": "原文没有的引文"}])

    def fake_llm(_prompt: str) -> str:
        return json.dumps(bad, ensure_ascii=False)

    result = extract_with_llm(SOURCE, fake_llm)
    assert result.ok is False
    assert "evidence[0]:quote_not_found" in result.errors
