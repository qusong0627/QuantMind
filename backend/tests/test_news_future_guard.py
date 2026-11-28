"""资讯「未来时间条目」过滤回归。

背景（2026-11-29 用户反馈「资讯还是财新周刊的、不更新」）：财新周刊按**下一期发行日**
（次日 00:00）写 connected_at，排序（connected_at DESC）后永久钉在最新第一位，
直到那一天到来。表现为列表头图永远是同一篇。

修复口径：列表与候选 id 查询都加 `connected_at <= 现在（北京墙钟）`，未来条目到点自然出现。
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from backend.services.api.routers import news as news_mod

CST = timezone(timedelta(hours=8))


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
            is_starred INTEGER, thumb_url TEXT
        );
        CREATE TABLE connector (id INTEGER PRIMARY KEY, name TEXT, icon_url TEXT);
        """
    )
    now = datetime.now(CST)
    rows = [
        (1, "过去的新闻", (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S.000")),
        (2, "刚到的新闻", (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S.000")),
        (3, "财新周刊下一期", (now + timedelta(hours=20)).strftime("%Y-%m-%d %H:%M:%S.000")),
    ]
    con.executemany(
        "INSERT INTO page (id, title, description, url, connector_id, source_id, folder_id, "
        "connected_at, created_at, is_mark_read, is_starred) VALUES (?, ?, '', '', 1, 1, 0, ?, ?, 0, 0)",
        [(i, t, ts, ts) for i, t, ts in rows],
    )
    con.commit()
    con.close()
    monkeypatch.setattr(news_mod, "HUNTLY_SQLITE_PATH", str(db))
    return db


def _list(**kw):
    base = dict(
        source_id=None,
        folder_id=None,
        source_ids=None,
        keyword=None,
        only_financial_event=False,
        starred=None,
        since_iso=None,
        until_iso=None,
        only_ids=None,
        offset=0,
        limit=10,
        sort="time_desc",
    )
    base.update(kw)
    return news_mod._list_articles_from_sqlite(**base)


def test_future_dated_article_is_hidden(huntly_db):
    arts, total, _latest = _list()
    titles = [a["title"] for a in arts]
    assert "财新周刊下一期" not in titles
    assert "刚到的新闻" in titles
    assert total == 2


def test_past_news_still_visible(huntly_db):
    arts, _, _ = _list()
    assert arts[0]["title"] == "刚到的新闻"  # 最新在前
    assert "过去的新闻" in [a["title"] for a in arts]


def test_page_ids_exclude_future(huntly_db):
    ids = news_mod._sqlite_page_ids_in_range(
        source_id=None,
        folder_id=None,
        starred=None,
        since_iso=None,
        until_iso=None,
        limit=10,
    )
    assert 3 not in ids
    assert {1, 2} <= set(ids)
