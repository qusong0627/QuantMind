"""资讯单篇正文快路径回归。

背景（2026-11-29 用户反馈「资讯文章点开有些慢」）：详情接口原先一律代理 Huntly
`/api/page/{id}`，部分来源由 Huntly 现场抓取/解析，实测单篇 3~9 秒；列表接口却
早已直读 Huntly SQLite（毫秒级）。修复：详情优先直读 SQLite（与列表同源），
查不到该 id 或 SQLite 不可用时才回落 Huntly API。
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
from fastapi import HTTPException

from backend.services.api.routers import news as news_mod


@pytest.fixture()
def huntly_db(tmp_path, monkeypatch):
    db = tmp_path / "db.sqlite"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE page (
            id INTEGER PRIMARY KEY, title TEXT, description TEXT, url TEXT,
            connector_id INTEGER, source_id INTEGER, folder_id INTEGER,
            connected_at TEXT, created_at TEXT, is_mark_read INTEGER,
            is_starred INTEGER, thumb_url TEXT, content TEXT
        );
        CREATE TABLE connector (id INTEGER PRIMARY KEY, name TEXT, icon_url TEXT);
        CREATE TABLE page_article_content (id INTEGER PRIMARY KEY, page_id INTEGER, content TEXT);
        """
    )
    con.execute("INSERT INTO connector (id, name, icon_url) VALUES (3, '来源A', NULL)")
    con.execute(
        "INSERT INTO page (id, title, description, url, connector_id, source_id, folder_id, "
        "connected_at, created_at, is_mark_read, is_starred, thumb_url, content) "
        "VALUES (7, '标题', '摘要', 'https://x', 3, 3, 0, "
        "'2026-11-29 08:00:00.000', '2026-11-29 08:00:00.000', 1, 0, NULL, '')"
    )
    con.execute(
        "INSERT INTO page_article_content (id, page_id, content) VALUES (1, 7, '<p>全文正文</p>')"
    )
    con.commit()
    con.close()
    monkeypatch.setattr(news_mod, "HUNTLY_SQLITE_PATH", str(db))
    return db


def test_detail_reads_sqlite_first(huntly_db):
    detail = news_mod._article_detail_from_sqlite(7)
    assert detail is not None
    assert detail["id"] == 7
    assert detail["title"] == "标题"
    assert "全文正文" in detail["content"]
    assert detail["source_name"] == "来源A"
    assert detail["read"] is True


def test_get_article_prefers_sqlite(huntly_db, monkeypatch):
    async def boom(*_a, **_k):
        raise AssertionError("不应回落 Huntly API")

    monkeypatch.setattr(news_mod, "_huntly_request", boom)
    monkeypatch.setattr(news_mod, "_load_enrichments", lambda _ids: {})
    detail = asyncio.run(news_mod.get_article(7))
    assert detail["id"] == 7
    assert "全文正文" in detail["content"]
    assert detail["enrichment"] == news_mod._empty_enrichment()


def test_get_article_falls_back_when_missing(huntly_db, monkeypatch):
    class _Resp:
        status_code = 200

        def json(self):
            return {"id": 999, "title": "远程", "content": "远端正文"}

    calls: dict[str, str] = {}

    async def fake(method, path, **_kw):
        calls["path"] = path
        return _Resp()

    monkeypatch.setattr(news_mod, "_huntly_request", fake)
    monkeypatch.setattr(news_mod, "_load_enrichments", lambda _ids: {})
    detail = asyncio.run(news_mod.get_article(999))
    assert calls["path"] == "/api/page/999"
    assert detail["content"] == "远端正文"


def test_get_article_404_when_missing_everywhere(huntly_db, monkeypatch):
    class _Resp:
        status_code = 404

        def json(self):
            return {}

    async def fake(_method, _path, **_kw):
        return _Resp()

    monkeypatch.setattr(news_mod, "_huntly_request", fake)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(news_mod.get_article(999))
    assert ei.value.status_code == 404
