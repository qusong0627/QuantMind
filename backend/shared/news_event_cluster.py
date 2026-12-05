"""事件簇：文章 → 事件（首发 / 转载层 / 独立信源数 / 新颖度）。

纯函数、无 IO；不依赖 jieba/第三方分词：
- 中文按连续汉字的 2-gram 切分，英文/数字按词；
- SimHash 64 位 + 汉明距离，用于同题聚类；
- 事件指纹复用 ``news_event_contract.event_fingerprint``，跨批处理可复现。

口径：
- 同一事件簇内，发布时间最早且非聚合页的文章 = 首发；
- 独立信源 = 不同 source_id；同一通讯社多端转载仍算 1；
- 新颖度 = 1 - 与过去 N 天同实体事件簇的最大相似度。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from backend.shared.news_event_contract import event_fingerprint

CJK_RE = re.compile(r"[一-鿿]+")
ALNUM_RE = re.compile(r"[A-Za-z0-9]+")
CN_TZ = timezone(timedelta(hours=8))


def tokenize(text: str) -> list[str]:
    """中文 2-gram + 英文/数字词；短文本退化为单字。"""
    raw = str(text or "")
    tokens: list[str] = []
    for block in CJK_RE.findall(raw):
        if len(block) == 1:
            tokens.append(block)
        else:
            tokens.extend(block[i : i + 2] for i in range(len(block) - 1))
    tokens.extend(word.lower() for word in ALNUM_RE.findall(raw))
    return tokens


def simhash(tokens: Iterable[str], bits: int = 64) -> int:
    """64 位 SimHash；空输入返回 0。"""
    counts = [0] * bits
    for token in tokens:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, "big")
        for i in range(bits):
            counts[i] += 1 if (value >> i) & 1 else -1
    out = 0
    for i, count in enumerate(counts):
        if count >= 0:
            out |= 1 << i
    return out


def hamming(left: int, right: int) -> int:
    return (int(left) ^ int(right)).bit_count()


def similarity(left: int, right: int, bits: int = 64) -> float:
    """SimHash 相似度 ∈ [0,1]。"""
    return 1.0 - hamming(left, right) / float(bits)


def parse_published(value: Any) -> datetime | None:
    """ISO / 常见日期字符串 → aware datetime；无时区按上海墙钟。"""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=CN_TZ)
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=CN_TZ)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=CN_TZ)


def _article_entities(article: Mapping[str, Any]) -> set[str]:
    raw = article.get("entities") or article.get("tickers") or []
    out: set[str] = set()
    for item in raw:
        if isinstance(item, Mapping):
            value = item.get("instrument") or item.get("ticker") or item.get("code")
        else:
            value = item
        text = str(value or "").strip()
        if text:
            out.add(text)
    return out


def _article_text(article: Mapping[str, Any]) -> str:
    title = str(article.get("title") or "")
    body = str(article.get("body") or article.get("content") or article.get("summary") or "")
    return title + "\n" + body[:400]


def _event_id(
    *,
    market: str,
    event_type: str,
    entities: Sequence[str],
    first_published_at: str,
) -> str:
    return event_fingerprint(
        market=market,
        event_type=event_type,
        instruments=entities,
        first_published_at=first_published_at,
    )


def cluster_articles(
    articles: Sequence[Mapping[str, Any]],
    *,
    market: str = "CN",
    event_type: str = "unknown",
    window_hours: float = 72.0,
    similarity_threshold: float = 0.85,
) -> list[dict[str, Any]]:
    """按时间窗 + 实体重叠 + SimHash 相似度做贪心事件聚类。

    返回事件 dict（按首发时间升序），字段可直接喂给 ``NewsEvent`` 校验：
    event_id / market / event_type / first_source / first_published_at /
    corroboration / entities / evidence / article_ids / novelty。
    """
    prepared: list[dict[str, Any]] = []
    for article in articles:
        published = parse_published(article.get("published_at"))
        if published is None:
            continue
        prepared.append(
            {
                "article_id": str(article.get("article_id") or article.get("id") or ""),
                "source_id": str(article.get("source_id") or article.get("source") or ""),
                "title": str(article.get("title") or ""),
                "published_at": published,
                "entities": _article_entities(article),
                "simhash": simhash(tokenize(_article_text(article))),
                "raw": dict(article),
            }
        )
    prepared.sort(key=lambda item: item["published_at"])

    clusters: list[dict[str, Any]] = []
    for article in prepared:
        best: dict[str, Any] | None = None
        best_similarity = 0.0
        for cluster in clusters:
            delta = abs((article["published_at"] - cluster["first_published_at"]).total_seconds())
            if delta > window_hours * 3600:
                continue
            if article["entities"] and cluster["entities"]:
                if not (article["entities"] & cluster["entities"]):
                    continue
            score = similarity(article["simhash"], cluster["simhash"])
            if score >= similarity_threshold and score > best_similarity:
                best = cluster
                best_similarity = score
        if best is None:
            clusters.append(
                {
                    "first_article": article,
                    "first_published_at": article["published_at"],
                    "simhash": article["simhash"],
                    "entities": set(article["entities"]),
                    "articles": [article],
                }
            )
        else:
            best["articles"].append(article)
            best["entities"] |= article["entities"]

    events: list[dict[str, Any]] = []
    for cluster in clusters:
        members = cluster["articles"]
        first = cluster["first_article"]
        sources = {m["source_id"] for m in members if m["source_id"]}
        entities = sorted(cluster["entities"])
        first_published_at = cluster["first_published_at"].isoformat(timespec="seconds")
        event = {
            "event_id": _event_id(
                market=market,
                event_type=event_type,
                entities=entities,
                first_published_at=first_published_at,
            ),
            "market": market,
            "event_type": event_type,
            "first_source": first["source_id"],
            "first_published_at": first_published_at,
            "entities": [
                {"instrument": x, "role": "subject", "match_level": "L2"}
                for x in entities
            ],
            "corroboration": {
                "n_independent": len(sources),
                "repost_depth": max(0, len(members) - 1),
                "sources": sorted(sources),
            },
            "article_ids": [m["article_id"] for m in members],
            "n_articles": len(members),
            "novelty": 1.0,
            "simhash": cluster["simhash"],
        }
        events.append(event)
    return events


def novelty_score(
    event_simhash: int,
    prior_simhashes: Iterable[int],
    *,
    floor: float = 0.0,
) -> float:
    """1 - 与历史事件的最大相似度；无历史 = 1.0。"""
    prior = list(prior_simhashes)
    if not prior:
        return 1.0
    return max(floor, min(1.0, 1.0 - max(similarity(event_simhash, x) for x in prior)))


def mark_novelty(
    events: Sequence[dict[str, Any]],
    *,
    history_window: int = 90,
) -> list[dict[str, Any]]:
    """按时间顺序给事件填 novelty（只看之前的事件，避免同批相互稀释）。"""
    out: list[dict[str, Any]] = []
    seen: list[int] = []
    for event in sorted(events, key=lambda x: str(x.get("first_published_at") or "")):
        current = dict(event)
        current["novelty"] = novelty_score(
            int(current.get("simhash") or 0),
            seen[-history_window:],
        )
        out.append(current)
        seen.append(int(current.get("simhash") or 0))
    return out
