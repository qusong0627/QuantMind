"""新闻 → 个股日频特征（纯函数，无 IO）。

设计见 ``docs/新闻特征与个股推理_P0-P2_实施细案_20261205.md``。

三条口径必须先钉死，再谈模型：

1. **发布时间唯一事实源**是 ``huntly_publish_index.published_at``；``enriched_at``
   是回填式产出（实测中位滞后约 38 天），绝不能用它决定“哪天的新闻”。
2. **有效交易日**：文章归到「第一个 close(D) 晚于 published_at」的交易日 D；
   D 收盘后到 D+1 开盘前的文章归 D+1 的 ``pre_open``，不计入 D。
   这样 D 的面板只含 D 收盘前已知信息，T+N 训练/回测天然无前视。
3. **缺失一律 NaN，不填 0**：没有新闻的标的没有行；消费方 left join 后是 NaN。
   ``n_articles`` 只对“确实有新闻”的行计数。

本模块只做「拿文章 → 算特征」，不读库、不写盘；所有 IO 在
``news_feature_store`` / ``news_feature_build``。
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from backend.services.engine.news_intel import normalize_targets
from backend.shared.news_tagging import (
    article_is_noise,
    classify_tag,
    collapse_near_duplicates,
    is_a_share_ticker,
    subject_is_confirmed,
    tag_is_negated,
)
from backend.shared.stock_utils import StockCodeUtil

FEATURE_VERSION = "news_stock_daily.v1"
CUTOFF_POLICY = "close"
#: 未来时间戳容忍（Huntly 偶发把定时/时区异常条目写成未来时间）
FUTURE_SKEW = timedelta(hours=1)
_EPS = 1e-9

#: 交易日 × 标的特征列（不含 market/symbol/trade_date/feature_version）
FEATURE_COLUMNS: tuple[str, ...] = (
    "n_articles",
    "n_pre_open",
    "n_intraday",
    "n_pos",
    "n_neg",
    "n_neu",
    "sentiment_mean",
    "sentiment_max_abs",
    "sentiment_conf_mean",
    "bullishness",
    "n_risk",
    "n_weak",
    "n_warn",
    "n_pos_strong",
    "n_pos_move",
    "n_sources",
    "source_hhi",
    "n_pre_open_risk",
    "n_pre_open_pos",
)

#: P1 事件特征列（物化时从 news_signal 并入 news_factors；不在 PG 日表里）
EVENT_FEATURE_COLUMNS: tuple[str, ...] = (
    "risk_t1",
    "opp_t1",
    "risk_t5",
    "opp_t5",
    "signal_conf",
    "n_events",
    "novelty_mean",
    "novelty_max",
    "n_independent_sources",
)

#: 行业级新闻特征（覆盖无 ticker 的行业/宏观稿；物化时按股票行业左连接）
INDUSTRY_FEATURE_COLUMNS: tuple[str, ...] = (
    "ind_news_n",
    "ind_news_sent_mean",
    "ind_news_bullishness",
    "ind_news_n_risk",
    "ind_news_n_pos_strong",
    "ind_news_n_sources",
    "ind_news_risk_ratio",
)

#: 市场级新闻特征（全市场新闻背景，所有股票同日共享）
MARKET_FEATURE_COLUMNS: tuple[str, ...] = (
    "mkt_news_n",
    "mkt_news_sent_mean",
    "mkt_news_bullishness",
    "mkt_news_n_risk",
    "mkt_news_n_pos_strong",
    "mkt_news_n_sources",
)

#: 模型实际读取的完整特征列
ALL_FEATURE_COLUMNS: tuple[str, ...] = (
    *FEATURE_COLUMNS,
    *EVENT_FEATURE_COLUMNS,
    *INDUSTRY_FEATURE_COLUMNS,
    *MARKET_FEATURE_COLUMNS,
)

#: 因子物化版本（PG 日表仍用 FEATURE_VERSION；parquet 含事件/行业/市场列）
PANEL_VERSION = "news_factors.v3"

#: 计数列（物化时写 int32；其余写 float32）
COUNT_COLUMNS: frozenset[str] = frozenset(
    {
        "n_articles",
        "n_pre_open",
        "n_intraday",
        "n_pos",
        "n_neg",
        "n_neu",
        "n_risk",
        "n_weak",
        "n_warn",
        "n_pos_strong",
        "n_pos_move",
        "n_sources",
        "n_pre_open_risk",
        "n_pre_open_pos",
        "n_events",
        "n_independent_sources",
        "ind_news_n",
        "ind_news_n_risk",
        "ind_news_n_pos_strong",
        "ind_news_n_sources",
        "mkt_news_n",
        "mkt_news_n_risk",
        "mkt_news_n_pos_strong",
        "mkt_news_n_sources",
    }
)


@dataclass(frozen=True, slots=True)
class MarketProfile:
    """一个市场的新闻时间/标的口径。"""

    market: str
    tz: ZoneInfo
    open_time: time
    close_time: time
    calendar_market: str


MARKET_PROFILES: dict[str, MarketProfile] = {
    "CN": MarketProfile(
        "CN", ZoneInfo("Asia/Shanghai"), time(9, 30), time(15, 0), "CN"
    ),
    "HK": MarketProfile(
        "HK", ZoneInfo("Asia/Hong_Kong"), time(9, 30), time(16, 0), "HK"
    ),
    "US": MarketProfile(
        "US", ZoneInfo("America/New_York"), time(9, 30), time(16, 0), "US"
    ),
    # FUTURES：平台日历口径是 CME；新闻以品种/宏观为主，合约级 ticker 极少。
    # P0 先用 CME 收盘，P2 再细化品种/夜盘；空面板是允许的。
    "FUTURES": MarketProfile(
        "FUTURES", ZoneInfo("America/New_York"), time(9, 30), time(17, 0), "FUTURES"
    ),
}

_CN_TICKER = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")
_HK_TICKER = re.compile(r"^\d{4,5}\.HK$")
_US_TICKER = re.compile(r"^[A-Z]{3,6}$")
_FUTURES_TICKER = re.compile(r"^[A-Za-z][A-Za-z0-9()+\-]*\.(CN|FUT)$")


def get_market_profile(market: str) -> MarketProfile:
    key = str(market or "").strip().upper()
    profile = MARKET_PROFILES.get(key)
    if profile is None:
        raise ValueError(f"未知市场: {market!r}（可用: {', '.join(MARKET_PROFILES)}）")
    return profile


def normalize_symbol(raw: object, market: str) -> str | None:
    """把 enrichment 的 ticker 归一到本市场口径；不是本市场的返回 ``None``。

    enrichment 的 ``tickers`` 来自 ``stock_aliases``，CN/HK 已是后缀式；这里仍
    兜一层 ``StockCodeUtil.to_suffix``，防未来别名表混入前缀式。港美/期货只认
    本市场形态，避免把 ``FDX`` 挂到 A 股（反向同理）。
    """
    text = str(raw or "").strip().upper()
    if not text:
        return None
    key = str(market or "").strip().upper()
    if key == "CN":
        code = StockCodeUtil.to_suffix(text)
        return code if _CN_TICKER.match(code) else None
    if key == "HK":
        return text if _HK_TICKER.match(text) else None
    if key == "US":
        return text if _US_TICKER.match(text) else None
    if key == "FUTURES":
        return text if _FUTURES_TICKER.match(text) else None
    return None


def market_targets(raw: Iterable[object], market: str) -> list[str]:
    """enrichment tickers → 本市场合法标的（保序去重）。

    复用 ``news_intel.normalize_targets`` 的港美/1~2 位裸字母拒绝规则，再按本市场
    过滤；CN 额外走 ``StockCodeUtil.to_suffix``。
    """
    key = str(market or "").strip().upper()
    allowed = set(normalize_targets(raw)) if key in {"HK", "US"} else set()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw or []:
        if key in {"HK", "US"} and str(item or "").strip().upper() not in allowed:
            continue
        code = normalize_symbol(item, key)
        if code and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def assign_trade_date(
    published_at: datetime,
    market: str,
    trading_days: Sequence[date],
    *,
    as_of: datetime | None = None,
) -> tuple[date, str] | None:
    """发布时间 → (有效交易日, session)；``None`` = 丢（未来时间/超出日历）。

    ``trading_days`` 必须升序且覆盖发布时间附近；builder 负责多取几天 padding。
    session ∈ {pre_open, intraday}：收盘后文章自然落到下一交易日的 pre_open。
    """
    profile = get_market_profile(market)
    ts = published_at
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    ts = ts.astimezone(profile.tz)
    if as_of is not None:
        ref = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        if ts > ref.astimezone(profile.tz) + FUTURE_SKEW:
            return None
    target: date | None = None
    for day in trading_days:
        close_dt = datetime.combine(day, profile.close_time, tzinfo=profile.tz)
        if ts < close_dt:
            target = day
            break
    if target is None:
        return None
    open_dt = datetime.combine(target, profile.open_time, tzinfo=profile.tz)
    session = "pre_open" if ts < open_dt else "intraday"
    return target, session


def _label(score: float | None, label: object) -> str | None:
    text = str(label or "").strip().lower()
    if text in {"bullish", "bearish", "neutral"}:
        return text
    if score is None:
        return None
    if score >= 0.25:
        return "bullish"
    if score <= -0.25:
        return "bearish"
    return "neutral"


def _as_float(value: object) -> float | None:
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _hhi(counter: Counter[str]) -> float | None:
    total = sum(counter.values())
    if total <= 0:
        return None
    return round(sum((n / total) ** 2 for n in counter.values()), 6)


def _row(
    *,
    market: str,
    symbol: str,
    trade_date: date,
    feature_version: str,
    articles: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    n = len(articles)
    pre = [a for a in articles if str(a.get("session") or "") == "pre_open"]
    scores: list[float] = []
    labels: Counter[str] = Counter()
    tag_counts: Counter[str] = Counter()
    directions: Counter[str] = Counter()
    sources: Counter[str] = Counter()
    pre_risk = pre_pos = 0
    for article in articles:
        score = _as_float(article.get("sentiment_score"))
        label = _label(score, article.get("sentiment_label"))
        if score is not None:
            scores.append(score)
        if label:
            labels[label] += 1
        if str(article.get("session") or "") == "pre_open":
            if label == "bullish":
                pre_pos += 1
        title = str(article.get("title") or "")
        for tag in article.get("event_tags") or []:
            tag = str(tag or "")
            direction = classify_tag(tag)
            if not direction or tag_is_negated(title, tag):
                continue
            tag_counts[tag] += 1
            directions[direction] += 1
            if str(article.get("session") or "") == "pre_open" and direction == "risk":
                pre_risk += 1
        domain = str(article.get("source_domain") or "").strip().lower()
        if domain:
            sources[domain] += 1

    n_pos = labels.get("bullish", 0)
    n_neg = labels.get("bearish", 0)
    n_neu = labels.get("neutral", 0)
    sentiment_mean = round(sum(scores) / len(scores), 6) if scores else None
    sentiment_max_abs = round(max(abs(x) for x in scores), 6) if scores else None
    confs = [
        x
        for x in (_as_float(a.get("sentiment_confidence")) for a in articles)
        if x is not None
    ]
    conf_mean = round(sum(confs) / len(confs), 6) if confs else None
    # 有情绪标签才给 bullishness；全是 neutral 时 0.0（平衡）是有效值，不是缺失。
    bullishness = (
        round(math.log((1.0 + n_pos) / (1.0 + n_neg + _EPS)), 6)
        if (n_pos + n_neg + n_neu) > 0
        else None
    )
    return {
        "market": market,
        "symbol": symbol,
        "trade_date": trade_date,
        "feature_version": feature_version,
        "n_articles": n,
        "n_pre_open": len(pre),
        "n_intraday": n - len(pre),
        "n_pos": n_pos,
        "n_neg": n_neg,
        "n_neu": n_neu,
        "sentiment_mean": sentiment_mean,
        "sentiment_max_abs": sentiment_max_abs,
        "sentiment_conf_mean": conf_mean,
        "bullishness": bullishness,
        "n_risk": directions.get("risk", 0),
        "n_weak": directions.get("weak", 0),
        "n_warn": directions.get("warn", 0),
        "n_pos_strong": directions.get("pos_strong", 0),
        "n_pos_move": directions.get("pos_move", 0),
        "event_tag_counts": dict(sorted(tag_counts.items())),
        "n_sources": len(sources),
        "source_hhi": _hhi(sources),
        "n_pre_open_risk": pre_risk,
        "n_pre_open_pos": pre_pos,
        "payload": {
            "n_scores": len(scores),
            "sessions": dict(Counter(str(a.get("session") or "") for a in articles)),
        },
    }


def aggregate_daily(
    articles: Iterable[Mapping[str, object]],
    market: str,
    trade_date: date,
    *,
    feature_version: str = FEATURE_VERSION,
) -> tuple[list[dict[str, object]], dict[str, int]]:
    """一批已归属 ``trade_date`` 的文章 → 按标的聚合的特征行。

    ``articles`` 每项至少含：``page_id``、``title``、``tickers``、``event_tags``、
    ``sentiment_score``、``sentiment_label``、``sentiment_confidence``、
    ``published_at``、``source_domain``、``session``。

    返回 ``(rows, guard_counts)``；``guard_counts`` 用于审计（noise / no_symbol /
    duplicate / negated_tag）。
    """
    guards: Counter[str] = Counter()
    deduped: dict[object, Mapping[str, object]] = {}
    for article in articles:
        key = article.get("page_id") or article.get("huntly_page_id")
        if key is None:
            key = (article.get("title"), article.get("published_at"))
        if key in deduped:
            guards["duplicate_page"] += 1
            continue
        deduped[key] = article
    prepared = list(deduped.values())
    collapsed = collapse_near_duplicates(prepared)
    if len(prepared) > len(collapsed):
        guards["near_duplicate"] = len(prepared) - len(collapsed)

    buckets: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for article in collapsed:
        title = str(article.get("title") or "")
        domain = str(article.get("source_domain") or "")
        if article_is_noise(title, domain):
            guards["noise"] += 1
            continue
        symbols = market_targets(article.get("tickers") or [], market)
        symbols = [s for s in symbols if subject_is_confirmed(s, title)]
        if not symbols:
            guards["no_symbol"] += 1
            continue
        for symbol in symbols:
            buckets[symbol].append(article)

    rows = [
        _row(
            market=market,
            symbol=symbol,
            trade_date=trade_date,
            feature_version=feature_version,
            articles=items,
        )
        for symbol, items in sorted(buckets.items())
    ]
    return rows, dict(sorted(guards.items()))


def _summary(articles: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """行业/市场聚合的公共读数（不含 symbol）。"""
    scores: list[float] = []
    labels: Counter[str] = Counter()
    directions: Counter[str] = Counter()
    sources: Counter[str] = Counter()
    for article in articles:
        score = _as_float(article.get("sentiment_score"))
        label = _label(score, article.get("sentiment_label"))
        if score is not None:
            scores.append(score)
        if label:
            labels[label] += 1
        title = str(article.get("title") or "")
        for tag in article.get("event_tags") or []:
            tag = str(tag or "")
            direction = classify_tag(tag)
            if not direction or tag_is_negated(title, tag):
                continue
            directions[direction] += 1
        domain = str(article.get("source_domain") or "").strip().lower()
        if domain:
            sources[domain] += 1
    n_pos = labels.get("bullish", 0)
    n_neg = labels.get("bearish", 0)
    n_neu = labels.get("neutral", 0)
    n = len(articles)
    return {
        "n_articles": n,
        "n_pos": n_pos,
        "n_neg": n_neg,
        "n_neu": n_neu,
        "sentiment_mean": (
            round(sum(scores) / len(scores), 6) if scores else None
        ),
        "bullishness": (
            round(math.log((1.0 + n_pos) / (1.0 + n_neg + _EPS)), 6)
            if (n_pos + n_neg + n_neu) > 0
            else None
        ),
        "n_risk": directions.get("risk", 0),
        "n_pos_strong": directions.get("pos_strong", 0),
        "n_sources": len(sources),
        "risk_ratio": (
            round(directions.get("risk", 0) / n, 6) if n else None
        ),
    }


def _guarded_articles(
    articles: Iterable[Mapping[str, object]],
) -> list[Mapping[str, object]]:
    """去重 + 近重复折叠 + 整篇噪声守卫（行业/市场层共用）。"""
    deduped: dict[object, Mapping[str, object]] = {}
    for article in articles:
        key = article.get("page_id") or article.get("huntly_page_id")
        if key is None:
            key = (article.get("title"), article.get("published_at"))
        deduped.setdefault(key, article)
    collapsed = collapse_near_duplicates(deduped.values())
    return [
        a
        for a in collapsed
        if not article_is_noise(
            str(a.get("title") or ""), str(a.get("source_domain") or "")
        )
    ]


def aggregate_industry(
    articles: Iterable[Mapping[str, object]],
    market: str,
    trade_date: date,
    *,
    allowed_industries: Iterable[str] | None = None,
) -> list[dict[str, object]]:
    """文章 → 行业级日频读数（无 ticker 的行业/宏观稿也能进来）。"""
    allowed = (
        {str(x).strip() for x in allowed_industries if str(x).strip()}
        if allowed_industries is not None
        else None
    )
    buckets: defaultdict[str, list[Mapping[str, object]]] = defaultdict(list)
    for article in _guarded_articles(articles):
        for raw in article.get("industries") or []:
            industry = str(raw or "").strip()
            if not industry or (allowed is not None and industry not in allowed):
                continue
            buckets[industry].append(article)
    rows: list[dict[str, object]] = []
    for industry, items in sorted(buckets.items()):
        rows.append(
            {
                "market": market,
                "industry": industry,
                "trade_date": trade_date,
                **_summary(items),
                "payload": {"industries": [industry]},
            }
        )
    return rows


def aggregate_market(
    articles: Iterable[Mapping[str, object]],
    market: str,
    trade_date: date,
) -> dict[str, object]:
    """全市场新闻背景（所有文章，含无 ticker）。"""
    items = _guarded_articles(articles)
    return {
        "market": market,
        "trade_date": trade_date,
        **_summary(items),
        "payload": {},
    }
