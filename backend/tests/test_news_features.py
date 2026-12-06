"""新闻 → 个股日频特征（纯函数）口径锁。

重点锁三件事：
1. 有效交易日/ session：收盘后归次日 pre_open，未来时间戳丢弃；
2. 标的归一：CN 前缀→后缀、港美只认本市场形态；
3. 聚合：守卫/近重复折叠/情绪/事件方向/来源 HHI/缺失 NaN 语义。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from backend.shared.news_features import (
    FEATURE_COLUMNS,
    aggregate_daily,
    aggregate_industry,
    aggregate_market,
    assign_trade_date,
    market_targets,
    normalize_symbol,
)

CN = ZoneInfo("Asia/Shanghai")
DAYS = [date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 7)]


def _article(
    page_id: int,
    *,
    title: str = "贵州茅台业绩预增",
    tickers: list[str] | None = None,
    tags: list[str] | None = None,
    score: float | None = 0.6,
    label: str | None = "bullish",
    conf: float | None = 0.8,
    published: datetime | None = None,
    domain: str = "news.example.com",
    session: str = "intraday",
    industries: list[str] | None = None,
) -> dict:
    return {
        "page_id": page_id,
        "title": title,
        "tickers": ["600519.SH"] if tickers is None else tickers,
        "industries": [] if industries is None else industries,
        "event_tags": [] if tags is None else tags,
        "sentiment_score": score,
        "sentiment_label": label,
        "sentiment_confidence": conf,
        "published_at": published or datetime(2026, 12, 4, 10, 0, tzinfo=CN),
        "source_domain": domain,
        "session": session,
    }


# ---------------------------------------------------------------- 时间归属


def test_intraday_article_belongs_to_same_trade_date():
    got = assign_trade_date(datetime(2026, 12, 4, 10, 0, tzinfo=CN), "CN", DAYS)
    assert got == (date(2026, 12, 4), "intraday")


def test_after_close_article_moves_to_next_trading_day_pre_open():
    # 周五 15:30 → 下周一（12-07）pre_open，不能算进周五
    got = assign_trade_date(datetime(2026, 12, 4, 15, 30, tzinfo=CN), "CN", DAYS)
    assert got == (date(2026, 12, 7), "pre_open")


def test_weekend_article_moves_to_monday_pre_open():
    got = assign_trade_date(datetime(2026, 12, 5, 12, 0, tzinfo=CN), "CN", DAYS)
    assert got == (date(2026, 12, 7), "pre_open")


def test_utc_input_is_converted_to_market_timezone():
    # 02:00 UTC = 10:00 上海 → 当日 intraday
    got = assign_trade_date(
        datetime(2026, 12, 4, 2, 0, tzinfo=timezone.utc), "CN", DAYS
    )
    assert got == (date(2026, 12, 4), "intraday")


def test_future_timestamp_is_dropped():
    got = assign_trade_date(
        datetime(2026, 12, 8, 10, 0, tzinfo=CN),
        "CN",
        DAYS,
        as_of=datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc),
    )
    assert got is None


# ---------------------------------------------------------------- 标的归一


@pytest.mark.parametrize(
    ("raw", "market", "expected"),
    [
        ("SH600036", "CN", "600036.SH"),
        ("600036.SH", "CN", "600036.SH"),
        ("830001.BJ", "CN", "830001.BJ"),
        ("0700.HK", "HK", "0700.HK"),
        ("00700.HK", "HK", "00700.HK"),
        ("AAPL", "US", "AAPL"),
        ("BRK", "US", "BRK"),
        ("A0.CN", "FUTURES", "A0.CN"),
        ("BTC.FUT", "FUTURES", "BTC.FUT"),
    ],
)
def test_normalize_symbol_accepts_market_shape(raw, market, expected):
    assert normalize_symbol(raw, market) == expected


@pytest.mark.parametrize(
    ("raw", "market"),
    [
        ("600036.SH", "HK"),  # A 股不能进港股面板
        ("FDX", "CN"),  # 美股不能进 A 股面板
        ("IP", "US"),  # 1~2 位裸字母拒绝
        ("0700.HK", "US"),
        ("AAPL", "FUTURES"),
    ],
)
def test_normalize_symbol_rejects_foreign_or_ambiguous(raw, market):
    assert normalize_symbol(raw, market) is None


def test_market_targets_keeps_only_market_symbols():
    assert market_targets(["SH600036", "FDX", "0700.HK"], "CN") == ["600036.SH"]
    assert market_targets(["SH600036", "FDX", "0700.HK"], "US") == ["FDX"]


# ---------------------------------------------------------------- 聚合


def test_aggregate_counts_sentiment_directions_and_sources():
    arts = [
        _article(1, tags=["业绩预增"], score=0.6, label="bullish", domain="a.com"),
        _article(
            2,
            title="贵州茅台被立案调查",
            tags=["立案调查"],
            score=-0.7,
            label="bearish",
            domain="b.com",
        ),
    ]

    rows, guards = aggregate_daily(arts, "CN", date(2026, 12, 4))

    assert guards == {}
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "600519.SH"
    assert row["n_articles"] == 2
    assert (row["n_pos"], row["n_neg"], row["n_neu"]) == (1, 1, 0)
    assert row["n_pos_strong"] == 1
    assert row["n_risk"] == 1
    assert row["sentiment_mean"] == pytest.approx(-0.05)
    assert row["source_hhi"] == pytest.approx(0.5)
    assert row["n_sources"] == 2
    # ln((1+1)/(1+1)) = 0
    assert row["bullishness"] == pytest.approx(0.0)


def test_aggregate_collapses_near_duplicates_before_counting():
    arts = [
        _article(1, domain="a.com"),
        _article(2, domain="b.com"),
    ]

    rows, guards = aggregate_daily(arts, "CN", date(2026, 12, 4))

    assert guards["near_duplicate"] == 1
    assert rows[0]["n_articles"] == 1


def test_aggregate_drops_noise_domain_and_negated_tag():
    arts = [
        _article(1, title="公司招标公告", domain="bid.powerchina.cn"),
        _article(
            2,
            title="公司均未涉嫌内幕交易",
            tags=["内幕交易"],
            score=0.0,
            label="neutral",
        ),
    ]

    rows, guards = aggregate_daily(arts, "CN", date(2026, 12, 4))

    assert guards.get("noise") == 1
    assert len(rows) == 1
    assert rows[0]["n_risk"] == 0
    assert rows[0]["event_tag_counts"] == {}


def test_aggregate_requires_subject_confirmation_for_ambiguous_names():
    # 同花顺是媒体名，标题没以正文主体出现 → 不能挂到 300033.SZ
    arts = [
        _article(
            1,
            title="某财经媒体发布行业观察",
            tickers=["300033.SZ"],
            score=0.1,
            label="neutral",
        )
    ]

    rows, _guards = aggregate_daily(arts, "CN", date(2026, 12, 4))

    assert rows == []


def test_aggregate_missing_sentiment_is_none_not_zero():
    arts = [
        _article(
            1,
            tags=["立案调查"],
            score=None,
            label=None,
            conf=None,
        )
    ]

    rows, _guards = aggregate_daily(arts, "CN", date(2026, 12, 4))

    row = rows[0]
    assert row["sentiment_mean"] is None
    assert row["sentiment_max_abs"] is None
    assert row["sentiment_conf_mean"] is None
    assert row["bullishness"] is None
    assert row["n_risk"] == 1


def test_aggregate_pre_open_counts_are_separate():
    arts = [
        _article(1, tags=["立案调查"], score=-0.8, label="bearish", session="pre_open"),
        _article(
            2, title="另一条公告", tickers=["600519.SH"], score=0.5, session="intraday"
        ),
    ]

    rows, _guards = aggregate_daily(arts, "CN", date(2026, 12, 4))

    row = rows[0]
    assert row["n_pre_open"] == 1
    assert row["n_intraday"] == 1
    assert row["n_pre_open_risk"] == 1


def test_feature_columns_are_unique_and_include_counts():
    assert len(FEATURE_COLUMNS) == len(set(FEATURE_COLUMNS))
    for col in ("n_articles", "bullishness", "n_risk", "source_hhi"):
        assert col in FEATURE_COLUMNS


def test_aggregate_industry_covers_no_ticker_and_filters_unknown_industries():
    arts = [
        _article(1, industries=["白酒", "半导体"], score=0.6, label="bullish"),
        _article(
            2,
            tickers=[],
            industries=["白酒"],
            score=-0.4,
            label="bearish",
            domain="b.example.com",
        ),
        _article(3, industries=["省份"], score=0.1, label="neutral"),
        _article(4, title="招标公告", industries=["白酒"], domain="bid.powerchina.cn"),
    ]

    rows = aggregate_industry(
        arts, "CN", date(2026, 12, 4), allowed_industries={"白酒", "半导体"}
    )

    by_ind = {r["industry"]: r for r in rows}
    assert set(by_ind) == {"白酒", "半导体"}
    assert by_ind["白酒"]["n_articles"] == 2  # 无 ticker 的行业稿也算；噪声稿被丢弃
    assert by_ind["白酒"]["n_pos"] == 1
    assert by_ind["白酒"]["n_neg"] == 1
    assert by_ind["白酒"]["bullishness"] == pytest.approx(0.0)
    assert by_ind["半导体"]["n_articles"] == 1


def test_aggregate_market_includes_all_articles_after_guards():
    arts = [
        _article(1, score=0.5, label="bullish"),
        _article(2, tickers=[], score=-0.5, label="bearish"),
        _article(3, title="招标公告", domain="bid.powerchina.cn"),
    ]

    row = aggregate_market(arts, "CN", date(2026, 12, 4))

    assert row["n_articles"] == 2
    assert row["n_pos"] == 1
    assert row["n_neg"] == 1
    assert row["bullishness"] == pytest.approx(0.0)
