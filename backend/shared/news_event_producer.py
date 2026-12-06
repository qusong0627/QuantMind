"""新闻事件 producer 的纯函数层（无 IO）。

把 ``news_article_enrichment`` 行变成 ``news_event`` / ``news_signal`` 合同对象：

- 逐篇守卫 → ``news_event_rules.classify_event`` → 按事件类型分组 →
  ``news_event_cluster.cluster_articles``（SimHash + 实体重叠 + 时间窗）；
- 新颖度：与历史 90 天事件 + 本批已处理事件的最大 SimHash 相似度；
- 信号：同一 instrument × trade_date × horizon 的多事件 → 风险概率或 / 机会 max。

**影子纪律**：本模块只产出事件/信号数据，不写决策日志、不影响现有
``news_fast_risk`` / ``news_brief`` / 决策轮。IO 在 ``news_event_build``。
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from backend.shared.news_event_cluster import (
    cluster_articles,
    novelty_score,
    parse_published,
)
from backend.shared.news_event_contract import (
    EVENT_SCHEMA_VERSION,
    Evidence,
    validate_event,
)
from backend.shared.news_event_rules import classify_event
from backend.shared.news_event_signal import DEFAULT_SEVERITY, build_signal
from backend.shared.news_features import (
    assign_trade_date,
    get_market_profile,
    market_targets,
)
from backend.shared.news_market_context import lookup as context_lookup
from backend.shared.news_tagging import (
    article_is_noise,
    subject_is_confirmed,
    tag_is_negated,
)

PRODUCER_VERSION = "news_event_producer.v1"
HORIZONS = ("T+1", "T+5")
#: 多公司合集稿：标题里常把 A 公司的利空词和 B 公司的名字放在同一行；
#: 这类标题只认「同一子句内」的标题级证据，不回退到全文标签。
_ROUNDUP_RE = re.compile(r"早报|日报|晚报|精选|盘点|汇总|速览|一览|要闻|午报|合集")


@dataclass(frozen=True, slots=True)
class PreparedArticle:
    article_id: str
    title: str
    published_at: datetime
    source_id: str
    entities: tuple[str, ...]
    category: str
    direction: str
    event_type: str
    certainty: str
    raw: Mapping[str, Any]


def _certainty(title: str, domain: str) -> str:
    text = str(title or "")
    dom = str(domain or "").lower()
    if any(k in text for k in ("传闻", "网传", "据悉", "消息人士", "知情人士")):
        return "rumor"
    if any(k in text for k in ("公告", "披露", "官方", "批复", "核准")) or dom.endswith(
        ("cninfo.com.cn", "sse.com.cn", "szse.cn", "hkexnews.hk")
    ):
        return "official"
    if "确认" in text:
        return "confirmed"
    return "reported"


def prepare_articles(
    rows: Iterable[Mapping[str, Any]], market: str
) -> tuple[list[PreparedArticle], dict[str, int]]:
    """enrichment 行 → 可聚类文章（逐篇守卫 + 标的归一 + 事件分类）。"""
    profile = get_market_profile(market)
    out: list[PreparedArticle] = []
    guards: defaultdict[str, int] = defaultdict(int)
    for row in rows:
        title = str(row.get("title") or "").strip()
        domain = str(row.get("source_domain") or "").strip().lower()
        if not title:
            guards["empty_title"] += 1
            continue
        if article_is_noise(title, domain):
            guards["noise"] += 1
            continue
        published = parse_published(row.get("published_at"))
        if published is None:
            guards["no_published_at"] += 1
            continue
        # parse_published 无时区按 CN 墙钟；这里统一到市场时区，保证 trade_date 口径
        if published.tzinfo is None:
            published = published.replace(tzinfo=profile.tz)
        published = published.astimezone(profile.tz)
        symbols = [
            s
            for s in market_targets(row.get("tickers") or [], market)
            if subject_is_confirmed(s, title)
        ]
        if not symbols:
            guards["no_symbol"] += 1
            continue
        article_id = str(row.get("page_id") or row.get("huntly_page_id") or "")
        if not article_id:
            guards["no_article_id"] += 1
            continue
        title_tags = row.get("title_event_tags")
        body_tags = row.get("event_tags") or []
        base_tags = title_tags if title_tags is not None else body_tags
        certainty = _certainty(title, domain)

        # 事件证据是标题原文，所以主体/标签也必须在**标题**里落地（P1 精度优先）。
        # 上游 enrichment 的 tickers/event_tags 来自标题+正文；宏观看行业稿常把
        # 正文提到的公司挂成主体，标题却完全没提它 —— 这类事件不进入事件轴。
        # ``title_symbol_tags`` 由调用方按子句调用 matcher 预计算：
        #   {symbol: [该子句里与它同现的 event_tag]}
        # 多主体标题按主体拆条，避免“比亚迪...沃尔沃下降”把利空挂到比亚迪。
        per_symbol = row.get("title_symbol_tags")
        if per_symbol is not None:
            allowed: dict[str, list[str]] = defaultdict(list)
            for raw_symbol, raw_tags in per_symbol.items():
                for code in market_targets([raw_symbol], market):
                    allowed[code].extend(str(t) for t in (raw_tags or []))
            symbols = [s for s in symbols if s in allowed]
            if not symbols:
                guards["no_title_symbol"] += 1
                continue
            kept = 0
            for symbol in symbols:
                sym_tags = allowed.get(symbol) or []
                if not sym_tags and (len(symbols) > 1 or _ROUNDUP_RE.search(title)):
                    # 多主体/合集稿里这个票没有自己的标题级证据 → 不挂事件
                    continue
                tag_source = sym_tags or base_tags
                tags = [
                    str(t)
                    for t in tag_source
                    if str(t).strip() and not tag_is_negated(title, str(t))
                ]
                category, direction, event_type = classify_event(
                    title, tags, str(row.get("sentiment_label") or "")
                )
                if category == "中性":
                    continue
                out.append(
                    PreparedArticle(
                        article_id=article_id,
                        title=title,
                        published_at=published,
                        source_id=domain or "unknown",
                        entities=(symbol,),
                        category=category,
                        direction=direction,
                        event_type=str(event_type or "unknown"),
                        certainty=certainty,
                        raw=dict(row),
                    )
                )
                kept += 1
            if kept == 0:
                guards["neutral"] += 1
            continue

        tags = [
            str(t)
            for t in base_tags
            if str(t).strip() and not tag_is_negated(title, str(t))
        ]
        category, direction, event_type = classify_event(
            title, tags, str(row.get("sentiment_label") or "")
        )
        if category == "中性":
            guards["neutral"] += 1
            continue
        out.append(
            PreparedArticle(
                article_id=article_id,
                title=title,
                published_at=published,
                source_id=domain or "unknown",
                entities=tuple(symbols),
                category=category,
                direction=direction,
                event_type=str(event_type or "unknown"),
                certainty=certainty,
                raw=dict(row),
            )
        )
    return out, dict(sorted(guards.items()))


def _certainty_of(articles: Sequence[PreparedArticle]) -> str:
    rank = {"official": 4, "confirmed": 3, "reported": 2, "rumor": 1}
    return max(
        (a.certainty for a in articles),
        key=lambda x: rank.get(x, 0),
        default="reported",
    )


def build_events(
    articles: Sequence[PreparedArticle],
    market: str,
    *,
    prior_simhashes: Iterable[int] = (),
    window_hours: float = 72.0,
    similarity_threshold: float = 0.85,
    as_of: datetime | None = None,
) -> list[dict[str, Any]]:
    """按事件类型分组聚类 → 合同事件 dict（已通过 validate_event）。"""
    groups: dict[tuple[str, str, str], list[PreparedArticle]] = defaultdict(list)
    for article in articles:
        groups[(article.event_type, article.category, article.direction)].append(
            article
        )

    prior = [int(x) for x in prior_simhashes if x is not None]
    processed: list[int] = []
    events: list[dict[str, Any]] = []
    for (event_type, category, direction), group in sorted(groups.items()):
        raw_articles = [
            {
                "article_id": a.article_id,
                "title": a.title,
                "published_at": a.published_at,
                "entities": list(a.entities),
                "source_id": a.source_id,
                "raw": a.raw,
            }
            for a in group
        ]
        clusters = cluster_articles(
            raw_articles,
            market=market,
            event_type=event_type,
            window_hours=window_hours,
            similarity_threshold=similarity_threshold,
        )
        by_id = {a.article_id: a for a in group}
        for cluster in clusters:
            article_ids = [str(x) for x in cluster.get("article_ids") or []]
            members = [by_id[x] for x in article_ids if x in by_id]
            if not members:
                continue
            sim = int(cluster.get("simhash") or 0)
            novelty = novelty_score(sim, prior + processed)
            processed.append(sim)
            entities = [
                {
                    "instrument": str(ent.get("instrument") or ""),
                    "role": "subject",
                    "match_level": "L2",
                    "name": "",
                }
                for ent in cluster.get("entities") or []
                if str(ent.get("instrument") or "")
            ]
            if not entities:
                continue
            evidence = [
                Evidence(
                    article_id=a.article_id,
                    quote=a.title,
                    char_start=0,
                    char_end=len(a.title),
                    source_id=a.source_id,
                ).to_dict()
                for a in members
            ]
            event = {
                "event_id": cluster["event_id"],
                "market": market,
                "event_type": event_type,
                "category": category,
                "direction": direction,
                "certainty": _certainty_of(members),
                "status": "developing",
                "first_source": cluster.get("first_source") or "unknown",
                "first_published_at": cluster["first_published_at"],
                "novelty": round(float(novelty), 4),
                "severity_prior": float(DEFAULT_SEVERITY.get(category, 0.3)),
                "entities": entities,
                "evidence": evidence,
                "corroboration": dict(cluster.get("corroboration") or {}),
                "article_ids": article_ids,
                "n_articles": len(article_ids),
                "simhash": sim,
                "articles": [
                    {
                        "article_id": a.article_id,
                        "source_id": a.source_id,
                        "published_at": a.published_at.isoformat(timespec="seconds"),
                        "is_first": i == 0,
                    }
                    for i, a in enumerate(members)
                ],
                "payload": {
                    "simhash": sim,
                    "article_ids": article_ids,
                    "n_articles": len(article_ids),
                    "event_type_raw": event_type,
                    "producer": PRODUCER_VERSION,
                },
                "as_of": (as_of or datetime.now(timezone.utc))
                .astimezone(timezone.utc)
                .isoformat(timespec="seconds"),
                "schema_version": EVENT_SCHEMA_VERSION,
            }
            errors = validate_event(event)
            if errors:
                continue
            events.append(event)
    return events


def build_signals(
    events: Sequence[Mapping[str, Any]],
    market: str,
    trading_days: Sequence[date],
    *,
    as_of: datetime | None = None,
    context: Mapping[Any, Any] | None = None,
    source_stats: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """事件 × 标的 × 交易日 × horizon → 双轨信号 dict。

    ``context`` 是 ``news_market_context.load_context`` 的产物；给定时把
    pre5 / volume_ratio 传入 ``build_signal``，让期望差乘数真正生效。
    """
    ref = as_of or datetime.now(timezone.utc)
    groups: dict[tuple[str, date, str], list[Mapping[str, Any]]] = defaultdict(list)
    for event in events:
        assigned = assign_trade_date(
            parse_published(event.get("first_published_at")) or ref,
            market,
            trading_days,
            as_of=ref,
        )
        if assigned is None:
            continue
        trade_day, _session = assigned
        for entity in event.get("entities") or []:
            instrument = str(entity.get("instrument") or "")
            if not instrument:
                continue
            for horizon in HORIZONS:
                groups[(instrument, trade_day, horizon)].append(event)

    signals: list[dict[str, Any]] = []
    for (instrument, trade_day, horizon), group in sorted(groups.items()):
        ctx = (
            context_lookup(context, trade_day, instrument)
            if context
            else {"pre5": None, "volume_ratio": None}
        )
        signal = build_signal(
            instrument=instrument,
            trade_date=str(trade_day),
            horizon=horizon,
            events=group,
            source_stats=source_stats,
            tier=None,
            pre5=ctx["pre5"],
            volume_ratio=ctx["volume_ratio"],
            model_versions={"event_producer": PRODUCER_VERSION},
        )
        signals.append(signal.to_dict())
    return signals


__all__ = [
    "HORIZONS",
    "PRODUCER_VERSION",
    "PreparedArticle",
    "build_events",
    "build_signals",
    "prepare_articles",
]
