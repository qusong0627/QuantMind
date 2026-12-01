"""eval_scores 写入侧的 action 统一计算（P2-2）。"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from backend.shared import eval_contract


class _FakeSession:
    def __init__(self):
        self.params = None

    async def execute(self, _sql, params=None):
        self.params = params
        return None

    async def commit(self):
        return None


def _install(monkeypatch):
    session = _FakeSession()

    @asynccontextmanager
    async def fake_get_session(*_a, **_k):
        yield session

    async def fake_ensure():
        return True

    monkeypatch.setattr(eval_contract, "ensure_eval_scores_table_async", fake_ensure)
    import backend.shared.database_manager_v2 as db

    monkeypatch.setattr(db, "get_session", fake_get_session)
    return session


@pytest.mark.unit
@pytest.mark.asyncio
async def test_save_computes_promote_for_clean_a(monkeypatch):
    session = _install(monkeypatch)
    ok = await eval_contract.save_eval_score(
        object_type="model",
        object_id="m1",
        snapshot_date="2026-11-24",
        score=92.0,
        grade="A",
        low_confidence=False,
        red_line_failed=[],
        dimensions={},
        inputs_version={"governance": {"risk_tier": "T2"}},
    )
    assert ok is True
    assert session.params["action"] == "promote"
    assert session.params["pv"] == "eval-governance-v1"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_save_blocks_audit_failure(monkeypatch):
    session = _install(monkeypatch)
    await eval_contract.save_eval_score(
        object_type="model",
        object_id="m2",
        snapshot_date="2026-11-24",
        score=92.0,
        grade="A",
        low_confidence=False,
        red_line_failed=[],
        dimensions={},
        inputs_version={
            "audit": {"blocked": True},
            "governance": {"risk_tier": "T2"},
        },
    )
    assert session.params["action"] == "block"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_save_merges_evidence_gate(monkeypatch):
    session = _install(monkeypatch)
    await eval_contract.save_eval_score(
        object_type="factor",
        object_id="f1",
        snapshot_date="2026-11-24",
        score=80.0,
        grade="B",
        low_confidence=True,
        red_line_failed=["coverage"],
        dimensions={},
        inputs_version={"governance": {"risk_tier": "T2"}},
        gate={
            "grade_cap": 84.0,
            "cap_reasons": ["核心维度缺省（coverage）"],
            "missing_weight_ratio": 0.25,
            "confidence_level": "low",
        },
    )
    import json

    payload = json.loads(session.params["ver"])
    assert payload["evidence_gate"]["grade_cap"] == 84.0
    assert payload["evidence_gate"]["missing_weight_ratio"] == 0.25
    assert session.params["action"] == "watch"
