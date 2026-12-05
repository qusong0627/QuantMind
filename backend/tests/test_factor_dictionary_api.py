"""Factor dictionary endpoint: SQL filtering, pagination and shaping."""

import asyncio

import pytest

from backend.services.api.routers.admin import quantdb_factor_catalog as catalog


class _FakeResult:
    def __init__(self, *, scalar=None, rows=None):
        self._scalar = scalar
        self._rows = rows or []

    def scalar(self):
        return self._scalar

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, results):
        self._results = list(results)
        self.statements: list[tuple[str, dict]] = []

    async def execute(self, statement, params=None):
        self.statements.append((str(statement), dict(params or {})))
        return self._results.pop(0)


class _FakeSessionCtx:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        return False


def _patch(monkeypatch, session):
    async def _noop_schema(_session):
        return None

    async def _active_version(_session, source_dataset, market):
        return {"version_id": "qdb-cn-l1_factors-demo", "version_name": "V1 测试"}

    monkeypatch.setattr(catalog, "get_session", lambda **_: _FakeSessionCtx(session))
    monkeypatch.setattr(catalog, "_ensure_schema", _noop_schema)
    monkeypatch.setattr(catalog, "_active_version", _active_version)
    monkeypatch.setattr(
        catalog, "_feature_explanations", lambda: {"mom_ret_1d": "管理员编辑释义"}
    )


def test_factor_dictionary_filters_in_sql_and_shapes_rows(monkeypatch):
    session = _FakeSession(
        [
            _FakeResult(scalar=120),
            _FakeResult(
                rows=[
                    {
                        "category_id": "momentum",
                        "category_name": "动量",
                        "feature_count": 38,
                    }
                ]
            ),
            _FakeResult(
                rows=[
                    {
                        "feature_key": "mom_ret_1d",
                        "source_column": "mom_ret_1d",
                        "display_name": "我的动量",
                        "category_id": "momentum",
                        "category_name": "动量",
                        "enabled": True,
                        "default_selected": True,
                        "required": False,
                    }
                ]
            ),
        ]
    )
    _patch(monkeypatch, session)

    result = asyncio.run(
        catalog.load_factor_dictionary(
            market="CN",
            category=" momentum ",
            keyword=" ret_1% ",
            limit=500,
            offset=20,
        )
    )

    assert result["catalog_status"] == "published"
    assert result["total"] == 120
    assert result["returned"] == 1
    assert result["limit"] == 200  # clamped
    assert result["offset"] == 20
    assert result["categories"] == [
        {"id": "momentum", "name": "动量", "feature_count": 38}
    ]

    factor = result["factors"][0]
    assert factor["key"] == "mom_ret_1d"
    assert factor["feature_name"] == "我的动量"  # admin-edited name wins
    assert factor["explanation"] == "管理员编辑释义"
    assert factor["formula"]  # V5 dictionary supplies the formula
    assert factor["default_selected"] is True

    count_sql, count_params = session.statements[0]
    assert "category_id = :category" in count_sql
    assert count_params["category"] == "momentum"
    assert count_params["kw"] == r"%ret\_1\%%"  # LIKE metacharacters escaped

    list_sql, list_params = session.statements[2]
    assert "ILIKE :kw ESCAPE" in list_sql
    assert "LIMIT :limit OFFSET :offset" in list_sql
    assert list_params["limit"] == 200
    assert list_params["offset"] == 20


def test_factor_dictionary_unpublished_is_not_an_error(monkeypatch):
    async def _active_version(_session, source_dataset, market):
        return None

    session = _FakeSession([])
    _patch(monkeypatch, session)
    monkeypatch.setattr(catalog, "_active_version", _active_version)

    result = asyncio.run(catalog.load_factor_dictionary(market="CN"))

    assert result["catalog_status"] == "unpublished"
    assert result["total"] == 0
    assert result["factors"] == []
    assert session.statements == []


def test_factor_dictionary_rejects_source_from_another_market(monkeypatch):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            catalog.load_factor_dictionary(market="CN", source_dataset="ccass_factors")
        )
    assert exc.value.status_code == 422
