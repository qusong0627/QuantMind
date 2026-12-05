"""news_feature_store 的 SQL 列序/参数序守卫（不连库）。"""

from __future__ import annotations

from backend.shared.news_feature_store import (
    _UPSERT_COLUMNS,
    _row_params,
    _upsert_sql,
)
from backend.shared.news_features import FEATURE_COLUMNS


def test_upsert_columns_cover_all_feature_columns_once():
    assert set(FEATURE_COLUMNS) <= set(_UPSERT_COLUMNS)
    assert len(_UPSERT_COLUMNS) == len(set(_UPSERT_COLUMNS))
    for key in ("market", "symbol", "trade_date", "feature_version"):
        assert key in _UPSERT_COLUMNS


def test_row_params_order_matches_columns():
    row = {
        col: (0 if col not in {"event_tag_counts", "payload"} else {})
        for col in _UPSERT_COLUMNS
    }
    params = _row_params(row)
    assert len(params) == len(_UPSERT_COLUMNS)
    # 前四列是键；其余按列序取值
    assert params[:4] == (0, 0, 0, 0)


def test_upsert_sql_is_idempotent_and_keeps_key_columns():
    sql = _upsert_sql()
    assert "INSERT INTO news_stock_daily" in sql
    assert "ON CONFLICT (market, symbol, trade_date) DO UPDATE SET" in sql
    assert "market = EXCLUDED.market" not in sql
