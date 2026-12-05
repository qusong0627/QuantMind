"""事件簇 / 来源可靠性 / 期望差单测。"""

from __future__ import annotations

from backend.shared.news_event_cluster import (
    cluster_articles,
    hamming,
    mark_novelty,
    novelty_score,
    simhash,
    tokenize,
)
from backend.shared.news_expectation import (
    opportunity_expectation_multiplier,
    risk_expectation_multiplier,
)
from backend.shared.news_source_reliability import (
    certainty_factor,
    corroboration_factor,
    factor_breakdown,
    novelty_factor,
    reliability_weight,
)


def _article(
    article_id: str,
    *,
    source_id: str = "cls",
    title: str = "证监会决定对某公司立案调查",
    published_at: str = "2026-12-05T09:31:00+08:00",
    entities: list[str] | None = None,
):
    return {
        "article_id": article_id,
        "source_id": source_id,
        "title": title,
        "published_at": published_at,
        "entities": entities if entities is not None else ["600519.SH"],
    }


def test_tokenize_and_simhash_are_stable():
    assert tokenize("宁德时代发布公告") == [
        "宁德",
        "德时",
        "时代",
        "代发",
        "发布",
        "布公",
        "公告",
    ]
    assert simhash(tokenize("同一标题")) == simhash(tokenize("同一标题"))
    assert hamming(0, 0) == 0


def test_same_story_clusters_with_first_source_and_corroboration():
    events = cluster_articles(
        [
            _article("a1", source_id="cls", published_at="2026-12-05T09:31:00+08:00"),
            _article("a2", source_id="sina", published_at="2026-12-05T09:35:00+08:00"),
            _article("a3", source_id="eastmoney", published_at="2026-12-05T09:40:00+08:00"),
        ]
    )
    assert len(events) == 1
    event = events[0]
    assert event["first_source"] == "cls"
    assert event["corroboration"]["n_independent"] == 3
    assert event["corroboration"]["repost_depth"] == 2
    assert event["article_ids"] == ["a1", "a2", "a3"]


def test_different_entities_do_not_cluster():
    events = cluster_articles(
        [
            _article("a1", entities=["600519.SH"]),
            _article("a2", source_id="sina", entities=["000001.SZ"]),
        ]
    )
    assert len(events) == 2


def test_outside_time_window_starts_new_event():
    events = cluster_articles(
        [
            _article("a1", published_at="2026-12-01T09:31:00+08:00"),
            _article("a2", source_id="sina", published_at="2026-12-05T09:31:00+08:00"),
        ],
        window_hours=24,
    )
    assert len(events) == 2


def test_novelty_uses_prior_history_only():
    current = simhash(tokenize("同一条新闻"))
    assert novelty_score(current, []) == 1.0
    assert novelty_score(current, [current]) == 0.0
    events = [
        {"simhash": current, "first_published_at": "2026-12-05T09:00:00+08:00"},
        {"simhash": current, "first_published_at": "2026-12-05T10:00:00+08:00"},
    ]
    marked = mark_novelty(events)
    assert marked[0]["novelty"] == 1.0
    assert marked[1]["novelty"] == 0.0


def test_reliability_and_factors_are_monotonic():
    assert reliability_weight({"hits": 9, "n": 10}) > reliability_weight({"hits": 1, "n": 10})
    assert corroboration_factor(3) > corroboration_factor(1)
    assert novelty_factor(1.0) == 1.0
    assert novelty_factor(0.0) == 0.5
    assert certainty_factor("official") > certainty_factor("rumor")
    breakdown = factor_breakdown(
        source_stats={"hits": 8, "n": 10},
        n_independent=3,
        novelty=1.0,
        certainty="confirmed",
    )
    weak = factor_breakdown(
        source_stats={"hits": 1, "n": 10},
        n_independent=1,
        novelty=0.0,
        certainty="rumor",
    )
    assert breakdown.corroboration > 1.0
    assert breakdown.multiplier > weak.multiplier


def test_expectation_is_asymmetric():
    assert risk_expectation_multiplier(0.08) > 1.0
    assert risk_expectation_multiplier(-0.05) == 1.0
    assert opportunity_expectation_multiplier(0.08) < 1.0
    assert opportunity_expectation_multiplier(-0.05) == 1.0
