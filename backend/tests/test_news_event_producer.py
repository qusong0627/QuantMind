"""事件 producer 纯函数：标题落地/子句归属/聚类/新颖度/信号。"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pandas as pd

from backend.shared.news_event_producer import (
    build_events,
    build_signals,
    prepare_articles,
)


def _row(
    page_id: int,
    title: str,
    *,
    tickers: list[str] | None = None,
    tags: list[str] | None = None,
    title_symbols: list[str] | None = None,
    title_tags: list[str] | None = None,
    title_symbol_tags: dict[str, list[str]] | None = None,
    published: str = "2026-12-04T10:00:00+08:00",
    domain: str = "news.example.com",
) -> dict:
    return {
        "page_id": page_id,
        "title": title,
        "tickers": ["600519.SH"] if tickers is None else tickers,
        "event_tags": [] if tags is None else tags,
        "sentiment_label": "bullish",
        "sentiment_score": 0.5,
        "published_at": datetime.fromisoformat(published),
        "source_domain": domain,
        "title_symbols": ["600519.SH"] if title_symbols is None else title_symbols,
        "title_event_tags": [] if title_tags is None else title_tags,
        "title_symbol_tags": (
            {"600519.SH": []} if title_symbol_tags is None else title_symbol_tags
        ),
    }


def test_prepare_drops_body_only_entity():
    row = _row(
        1,
        "医药流通行业市场规模同比增长",
        tickers=["600519.SH"],
        title_symbols=[],
        title_symbol_tags={},
    )

    articles, guards = prepare_articles([row], "CN")

    assert articles == []
    assert guards.get("no_title_symbol") == 1


def test_prepare_roundup_without_clause_tag_is_dropped():
    # 比亚迪 clause 没有自己的标签；沃尔沃的“下降”不能挂到比亚迪
    row = _row(
        2,
        "汽车早报｜比亚迪宣布获牌照 沃尔沃汽车销量同比下降17%",
        tickers=["002594.SZ", "600519.SH"],
        tags=["业绩风险"],
        title_symbols=["002594.SZ", "600519.SH"],
        title_tags=["业绩风险"],
        title_symbol_tags={"002594.SZ": [], "600519.SH": []},
    )

    articles, _guards = prepare_articles([row], "CN")

    assert articles == []


def test_prepare_keeps_title_grounded_company_event():
    row = _row(
        3,
        "贵州茅台业绩预增",
        tickers=["600519.SH"],
        tags=["业绩预增"],
        title_symbols=["600519.SH"],
        title_tags=["业绩预增"],
        title_symbol_tags={"600519.SH": ["业绩预增"]},
    )

    articles, guards = prepare_articles([row], "CN")

    assert guards == {}
    assert len(articles) == 1
    art = articles[0]
    assert art.entities == ("600519.SH",)
    assert art.category == "硬利好"
    assert art.event_type == "业绩预增"


def test_build_events_clusters_same_title_and_entity():
    rows = [
        _row(
            10,
            "贵州茅台业绩预增",
            tags=["业绩预增"],
            title_tags=["业绩预增"],
            title_symbol_tags={"600519.SH": ["业绩预增"]},
        ),
        _row(
            11,
            "贵州茅台业绩预增",
            tags=["业绩预增"],
            title_tags=["业绩预增"],
            title_symbol_tags={"600519.SH": ["业绩预增"]},
        ),
    ]
    articles, _ = prepare_articles(rows, "CN")

    events = build_events(articles, "CN", as_of=datetime.now(timezone.utc))

    assert len(events) == 1
    event = events[0]
    assert event["n_articles"] == 2
    assert event["entities"][0]["instrument"] == "600519.SH"
    assert len(event["evidence"]) == 2
    assert event["category"] == "硬利好"


def test_build_events_novelty_uses_prior_simhash():
    row = _row(
        20,
        "贵州茅台业绩预增",
        tags=["业绩预增"],
        title_tags=["业绩预增"],
        title_symbol_tags={"600519.SH": ["业绩预增"]},
    )
    articles, _ = prepare_articles([row], "CN")
    baseline = build_events(articles, "CN", as_of=datetime.now(timezone.utc))
    sim = baseline[0]["simhash"]
    assert baseline[0]["novelty"] == 1.0

    repeat = build_events(
        articles,
        "CN",
        prior_simhashes=[sim],
        as_of=datetime.now(timezone.utc),
    )

    assert repeat[0]["novelty"] < 1.0


def test_build_signals_groups_entity_horizon_and_after_close_date():
    row = _row(
        30,
        "贵州茅台业绩预增",
        tags=["业绩预增"],
        title_tags=["业绩预增"],
        title_symbol_tags={"600519.SH": ["业绩预增"]},
        published="2026-12-04T15:30:00+08:00",  # 收盘后 → 12-07
    )
    articles, _ = prepare_articles([row], "CN")
    events = build_events(articles, "CN", as_of=datetime.now(timezone.utc))

    signals = build_signals(
        events,
        "CN",
        [date(2026, 12, 4), date(2026, 12, 7)],
        as_of=datetime.now(timezone.utc),
    )

    assert {s["horizon"] for s in signals} == {"T+1", "T+5"}
    assert {s["trade_date"] for s in signals} == {"2026-12-07"}
    assert signals[0]["opp_score"] > 0


def test_build_signals_passes_pre5_and_volume_ratio_from_context():
    row = _row(
        40,
        "贵州茅台业绩预增",
        tags=["业绩预增"],
        title_tags=["业绩预增"],
        title_symbol_tags={"600519.SH": ["业绩预增"]},
        published="2026-12-04T15:30:00+08:00",
    )
    articles, _ = prepare_articles([row], "CN")
    events = build_events(articles, "CN", as_of=datetime.now(timezone.utc))
    context = {
        pd.Timestamp("2026-12-07"): pd.DataFrame(
            {"pre5": [0.08], "volume_ratio": [2.0]},
            index=["600519.SH"],
        )
    }

    signals = build_signals(
        events,
        "CN",
        [date(2026, 12, 4), date(2026, 12, 7)],
        as_of=datetime.now(timezone.utc),
        context=context,
    )

    assert signals[0]["components"]["pre5"] == 0.08
    assert signals[0]["components"]["volume_ratio"] == 2.0
