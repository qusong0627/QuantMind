"""QuantDB 特征列缺列容错（2026-12-03）。

上游 ``qdb_features_daily`` 缺任一 ``return_*`` 列时，旧实现无条件拼全列，
每批 DuckDB 查询报「列不存在」→ 所有批次 continue → ``stock_daily_latest``
长期 0 行。这里锁：缺列写 NULL 并在 missing 中上报，不再整批失败。
"""

from __future__ import annotations

from backend.scripts.quantdb_daily_sync import (
    _FEATURE_COLS,
    _build_feature_select,
)


def test_missing_optional_columns_become_null():
    sql, missing = _build_feature_select(True, {"pe_ttm", "pb"})

    assert ", f.pe_ttm AS pe_ttm" in sql
    assert ", f.pb AS pb" in sql
    assert ", NULL AS return_1d" in sql
    assert "return_1d" in missing
    assert "pe_ttm" not in missing


def test_all_columns_present_has_no_missing():
    sql, missing = _build_feature_select(True, set(_FEATURE_COLS))

    assert missing == []
    assert "NULL AS" not in sql


def test_no_view_emits_all_null():
    sql, missing = _build_feature_select(False, set())

    assert sql.count("NULL AS") == len(_FEATURE_COLS)
    assert set(missing) == set(_FEATURE_COLS)
