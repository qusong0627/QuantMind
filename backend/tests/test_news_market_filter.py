"""资讯「按市场筛选」的 SQL 构造测试（A股/港股/美股）。

背景（2026-11-29）：移动端资讯页加「全部市场 / A股 / 港股 / 美股」筛选，
口径 = 文章 enrichment 的 tickers 数组（``{603986.SH,3986.HK,JD}``）：
  CN → .SH/.SZ/.BJ；HK → .HK；US → 不带后缀的裸 ticker。

**易错点**：psycopg2 会把 SQL 里未转义的 ``%`` 当参数占位符，LIKE 的百分号
必须写成 ``%%``——否则运行时报 "tuple index out of range" 且查询恒空。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.services.api.routers.news import _build_enrichment_where


def _sql(market: str | None):
    where, params = _build_enrichment_where(market=market)
    return " AND ".join(where), params


def test_cn_matches_sh_sz_bj():
    sql, params = _sql("CN")
    assert ".SH" in sql and ".SZ" in sql and ".BJ" in sql
    assert "unnest(tickers)" in sql
    assert params == []  # 市场过滤不带参数（纯 SQL 字面量）


def test_hk_matches_hk_suffix():
    sql, _ = _sql("HK")
    assert "LIKE '%%.HK'" in sql
    assert ".SH" not in sql


def test_us_matches_bare_tickers():
    sql, _ = _sql("US")
    assert "NOT LIKE '%%.%%'" in sql


def test_futures_matches_key_terms():
    """期货没有稳定的 ticker（裸 CL/GC 会和美股混淆）→ 按 key_terms 关键词过滤。"""
    sql, params = _sql("FUTURES")
    assert "unnest(key_terms)" in sql
    assert len(params) == 1
    words = params[0]
    assert "期货" in words and "原油" in words and "黄金" in words


def test_no_market_no_clause():
    sql, params = _sql(None)
    assert sql == ""
    assert params == []


def test_percent_is_escaped_for_psycopg2():
    """LIKE 的百分号必须是 %%（psycopg2 占位符转义），否则查询恒空。"""
    for market in ("CN", "HK", "US"):
        sql, _ = _sql(market)
        for token in sql.split():
            if "LIKE" in token or "%" in token:
                # 任何出现的 % 都必须成对
                assert token.count("%") % 2 == 0, f"{market}: 未转义的 % → {token}"
