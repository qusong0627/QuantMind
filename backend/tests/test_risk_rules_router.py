import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from backend.services.api.routers import risk_rules
from backend.services.api.user_app.middleware.auth import get_current_user
from backend.services.trade_shared.schemas.risk_rule import RiskRuleCreate, RiskRuleUpdate


class _FakeRiskService:
    def __init__(self, _db, _redis):
        self.created_payloads: list[RiskRuleCreate] = []
        self.updated_payloads: list[tuple[int, RiskRuleUpdate]] = []
        self._existing_rule = SimpleNamespace(
            id=1,
            rule_name="existing",
            rule_type="position_stop_loss",
            description="",
            is_active=True,
            parameters={"pct": -0.08, "trading_mode": "SIMULATION", "markets": ["CN"]},
            applies_to_all=False,
            user_ids=[42],
            priority=10,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

    async def get_rule_by_name(self, _name: str):
        return None

    async def get_rule(self, rule_id: int):
        if rule_id == 1:
            return self._existing_rule
        return None

    async def create_rule(self, payload: RiskRuleCreate):
        assert isinstance(payload, RiskRuleCreate)
        self.created_payloads.append(payload)
        return SimpleNamespace(
            id=2,
            rule_name=payload.rule_name,
            rule_type=payload.rule_type,
            description=payload.description,
            is_active=payload.is_active,
            parameters=payload.parameters,
            applies_to_all=payload.applies_to_all,
            user_ids=payload.user_ids,
            priority=payload.priority,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

    async def update_rule(self, rule_id: int, payload: RiskRuleUpdate):
        assert isinstance(payload, RiskRuleUpdate)
        self.updated_payloads.append((rule_id, payload))
        return SimpleNamespace(
            id=rule_id,
            rule_name=payload.rule_name or self._existing_rule.rule_name,
            rule_type=payload.rule_type or self._existing_rule.rule_type,
            description=(
                payload.description
                if payload.description is not None
                else self._existing_rule.description
            ),
            is_active=(
                payload.is_active
                if payload.is_active is not None
                else self._existing_rule.is_active
            ),
            parameters=(
                payload.parameters
                if payload.parameters is not None
                else self._existing_rule.parameters
            ),
            applies_to_all=self._existing_rule.applies_to_all,
            user_ids=self._existing_rule.user_ids,
            priority=(
                payload.priority
                if payload.priority is not None
                else self._existing_rule.priority
            ),
            created_at=self._existing_rule.created_at,
            updated_at=datetime.now(timezone.utc),
        )


def _make_app(monkeypatch):
    holder: list[_FakeRiskService] = []

    def _service_factory(db, redis):
        svc = _FakeRiskService(db, redis)
        holder.append(svc)
        return svc

    @asynccontextmanager
    async def _fake_session():
        yield object()

    monkeypatch.setattr(risk_rules, "RiskService", _service_factory)
    monkeypatch.setattr(risk_rules, "get_session", _fake_session)
    monkeypatch.setattr(risk_rules, "_ensure_redis", lambda: object())

    app = FastAPI()
    app.include_router(risk_rules.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: {"user_id": 42}
    return app, holder


def _request(app: FastAPI, method: str, url: str, **kwargs) -> httpx.Response:
    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url, **kwargs)

    return asyncio.run(_run())


def test_create_risk_rule_accepts_legacy_null_user_ids(monkeypatch):
    app, holder = _make_app(monkeypatch)
    resp = _request(
        app,
        "POST",
        "/api/v1/risk-rules",
        json={
            "rule_name": "t1",
            "rule_type": "position_stop_loss",
            "applies_to_all": False,
            "user_ids": None,
            "parameters": {"pct": -0.08},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    data = body["data"]
    assert data["applies_to_all"] is False
    assert data["user_ids"] == [42]
    assert data["parameters"]["trading_mode"] == "SIMULATION"
    assert data["parameters"]["markets"] == ["CN"]

    saved = holder[-1].created_payloads[0]
    assert saved.applies_to_all is False
    assert saved.user_ids == [42]


def test_create_risk_rule_without_scope_fields_and_overrides_spoofed_scope(monkeypatch):
    app, holder = _make_app(monkeypatch)

    resp1 = _request(
        app,
        "POST",
        "/api/v1/risk-rules",
        json={
            "rule_name": "t2",
            "rule_type": "position_stop_loss",
            "parameters": {"pct": -0.05},
        },
    )
    assert resp1.status_code == 200, resp1.text
    assert holder[-1].created_payloads[0].applies_to_all is False
    assert holder[-1].created_payloads[0].user_ids == [42]

    resp2 = _request(
        app,
        "POST",
        "/api/v1/risk-rules",
        json={
            "rule_name": "t3",
            "rule_type": "position_stop_loss",
            "applies_to_all": True,
            "user_ids": [999],
            "parameters": {"pct": -0.06},
        },
    )
    assert resp2.status_code == 200, resp2.text
    spoofed = holder[-1].created_payloads[0]
    assert spoofed.applies_to_all is False
    assert spoofed.user_ids == [42]


def test_update_risk_rule_accepts_legacy_null_user_ids(monkeypatch):
    app, holder = _make_app(monkeypatch)
    resp = _request(
        app,
        "PATCH",
        "/api/v1/risk-rules/1",
        json={
            "rule_name": "t1-edited",
            "rule_type": "position_stop_loss",
            "applies_to_all": False,
            "user_ids": None,
            "parameters": {"pct": -0.1},
        },
    )
    assert resp.status_code == 200, resp.text
    _, payload = holder[-1].updated_payloads[0]
    assert payload.applies_to_all is None
    assert payload.user_ids is None
    assert payload.parameters["trading_mode"] == "SIMULATION"
    assert payload.parameters["markets"] == ["CN"]


def test_update_risk_rule_toggle_and_invalid_params(monkeypatch):
    app, holder = _make_app(monkeypatch)
    resp_toggle = _request(app, "PATCH", "/api/v1/risk-rules/1", json={"is_active": False})
    assert resp_toggle.status_code == 200, resp_toggle.text
    assert holder[-1].updated_payloads[0][1].is_active is False

    resp_bad = _request(
        app,
        "PATCH",
        "/api/v1/risk-rules/1",
        json={"parameters": {"pct": 0.08}},
    )
    assert resp_bad.status_code == 400, resp_bad.text


def test_create_risk_rule_rejects_invalid_params_with_422(monkeypatch):
    app, _ = _make_app(monkeypatch)
    resp = _request(
        app,
        "POST",
        "/api/v1/risk-rules",
        json={
            "rule_name": "bad",
            "rule_type": "position_stop_loss",
            "applies_to_all": False,
            "user_ids": None,
            "parameters": {"pct": 0.08},
        },
    )
    assert resp.status_code == 422


def test_domain_schema_validation_remains_strict():
    with pytest.raises(ValidationError, match="user_ids is required"):
        RiskRuleCreate(
            rule_name="t1",
            rule_type="position_stop_loss",
            applies_to_all=False,
            user_ids=None,
            parameters={"pct": -0.08},
        )
