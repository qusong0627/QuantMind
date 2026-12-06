#!/usr/bin/env python3
"""新闻事件/信号 producer（P1，影子）。

链路::

    news_article_enrichment + huntly_publish_index
        → prepare_articles（守卫/标归一/事件分类）
        → cluster_articles（SimHash + 实体 + 时间窗）
        → news_event / news_event_article / news_event_entity
        → build_signal（T+1/T+5）→ news_signal

纪律：
- 只写事件/信号表；**不写** ``news_decision_log`` / ``news_brief`` / 决策轮；
- 空市场允许 0 事件；不阻断其他市场；
- 事件合同走 ``validate_event``；证据用标题原文（P2 再由 LLM 抽正文引文）。

用法（容器内）::

    python backend/scripts/news_event_build.py --market CN --days 7 --dry-run
    python backend/scripts/news_event_build.py --market CN --days 7
    python backend/scripts/news_event_build.py --market ALL --days 7
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.shared.feature_source import validate_market  # noqa: E402
from backend.shared.news_event_producer import (  # noqa: E402
    build_events,
    build_signals,
    prepare_articles,
)
from backend.shared.news_event_store import (  # noqa: E402
    load_recent_simhashes,
    load_source_stats,
    upsert_events,
    upsert_signals,
)
from backend.shared.news_feature_store import load_articles  # noqa: E402
from backend.shared.news_features import get_market_profile, market_targets  # noqa: E402
from backend.shared.news_market_context import load_context  # noqa: E402
from backend.shared.trading_calendar import trading_days_xcal  # noqa: E402

logger = logging.getLogger("news_event_build")

_LOCK_KEY = "qm:news:event:build:lock"
#: 长窗口回溯专用锁：整条分块链只持有一次，避免 beat 在块间抢锁导致部分块静默跳过
_BACKFILL_LOCK_KEY = "qm:news:event:build:backfill:lock"
_LOCK_TTL = 7200


def _acquire_lock(token: str, key: str = _LOCK_KEY) -> bool:
    try:
        from backend.shared.redis_sentinel_client import get_redis_sentinel_client

        client = get_redis_sentinel_client()
        return bool(client.set(key, token.encode(), ex=_LOCK_TTL, nx=True))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Redis 不可用，本轮无锁运行: %s", exc)
        return True


def _release_lock(token: str, key: str = _LOCK_KEY) -> None:
    try:
        from backend.shared.redis_sentinel_client import get_redis_sentinel_client

        client = get_redis_sentinel_client()
        if client.get(key, use_slave=False) == token.encode():
            client.delete(key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("锁释放失败（TTL 兜底）: %s", exc)


def _sync_publish_index() -> None:
    try:
        from backend.scripts.news_tag_rollup import sync_publish_index

        asyncio.run(sync_publish_index())
    except Exception as exc:  # noqa: BLE001
        logger.warning("发布时间索引同步失败（继续用已有索引）: %s", exc)


def run(
    market: str,
    *,
    days: int = 7,
    start: datetime | None = None,
    end: datetime | None = None,
    dry_run: bool = False,
    sync_publish: bool = True,
    quiet: bool = False,
    lock_key: str | None = _LOCK_KEY,
    context: dict | None = None,
) -> int:
    mk = validate_market(market)
    token = uuid.uuid4().hex
    if lock_key is not None and not _acquire_lock(token, lock_key):
        logger.warning("[%s] 已有事件构建在跑，跳过", mk)
        return 0
    t0 = time.time()
    try:
        if sync_publish:
            _sync_publish_index()
        now = datetime.now(timezone.utc)
        win_start = start or (now - timedelta(days=max(1, int(days))))
        win_end = end or (now + timedelta(hours=2))
        rows = load_articles(win_start, win_end)
        profile = get_market_profile(mk)
        if context is None:
            context = load_context(
                mk,
                win_start.astimezone(profile.tz).date(),
                win_end.astimezone(profile.tz).date(),
            )
        source_stats = load_source_stats()
        # 事件证据是标题原文：主体/标签必须在标题里命中（精度优先，见 producer 注释）。
        from backend.services.api.news.matcher import get_matcher

        matcher = get_matcher()
        clause_re = re.compile(r"[，。；！？|｜:：\s]+")
        for row in rows:
            title = str(row.get("title") or "")
            title_tickers, _inds, title_tags, _score, _stats = matcher.match(title)
            row["title_symbols"] = list(title_tickers)
            row["title_event_tags"] = list(title_tags)
            sym_tags: dict[str, list[str]] = {}
            for clause in clause_re.split(title):
                clause = clause.strip()
                if not clause:
                    continue
                c_tickers, _ci, c_tags, _cs, _cst = matcher.match(clause)
                for symbol in market_targets(c_tickers, mk):
                    sym_tags.setdefault(symbol, []).extend(c_tags)
            row["title_symbol_tags"] = {
                symbol: sorted(set(tags)) for symbol, tags in sym_tags.items()
            }
        articles, guards = prepare_articles(rows, mk)
        trading_days = trading_days_xcal(
            profile.calendar_market,
            (win_start - timedelta(days=10)).date(),
            (win_end + timedelta(days=10)).date(),
        )
        prior = load_recent_simhashes(mk, days=90) if not dry_run else []
        events = build_events(
            articles,
            mk,
            prior_simhashes=prior,
            as_of=now,
        )
        signals = (
            build_signals(
                events,
                mk,
                trading_days,
                as_of=now,
                context=context,
                source_stats=source_stats,
            )
            if trading_days
            else []
        )
        if not quiet:
            print(
                f"[{mk}] {len(rows)} 篇 → 可聚类 {len(articles)} · guards={guards} · "
                f"事件 {len(events)} · 信号 {len(signals)}"
            )
        if dry_run:
            if not quiet:
                print(f"[{mk}] dry-run 未写事件/信号")
            return 0
        n_events = upsert_events(events)
        n_signals = upsert_signals(signals)
        logger.info("[%s] 写入事件 %d / 信号 %d", mk, n_events, n_signals)
        if not quiet:
            print(
                f"[{mk}] 完成：事件 {n_events} · 信号 {n_signals} · "
                f"{time.time() - t0:.1f}s"
            )
        return 0
    finally:
        if lock_key is not None:
            _release_lock(token, lock_key)


def run_all(
    markets: list[str], *, days: int = 7, dry_run: bool = False, quiet: bool = False
) -> int:
    _sync_publish_index()
    code = 0
    for market in markets:
        try:
            code |= run(
                market, days=days, dry_run=dry_run, sync_publish=False, quiet=quiet
            )
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 事件构建异常", market)
            code |= 1
    return code


def run_chunked(
    markets: list[str],
    *,
    days: int,
    chunk_days: int,
    dry_run: bool = False,
    sync_publish: bool = True,
    quiet: bool = False,
) -> int:
    """长窗口按自然日分块：避免 180 天 180 万行一次进内存。

    整条链持有**独立回填锁**：beat 的 7 天任务用默认锁，不会在块间抢锁；
    块内调用 ``run(lock_key=None)``，不再逐块抢/放。
    """
    token = uuid.uuid4().hex
    if not _acquire_lock(token, _BACKFILL_LOCK_KEY):
        logger.warning("已有长窗口事件回填在跑，跳过")
        return 0
    try:
        if sync_publish:
            _sync_publish_index()
        now = datetime.now(timezone.utc)
        code = 0
        for market in markets:
            context = None
            try:
                profile = get_market_profile(market)
                context = load_context(
                    market,
                    (now - timedelta(days=max(1, int(days)) + 40))
                    .astimezone(profile.tz)
                    .date(),
                    now.astimezone(profile.tz).date(),
                )
            except Exception:  # noqa: BLE001 - 上下文失败不阻断事件构建
                logger.exception("[%s] 行情上下文加载失败，pre5/量能置空", market)
            cursor = now - timedelta(days=max(1, int(days)))
            while cursor < now:
                chunk_end = min(now, cursor + timedelta(days=max(1, int(chunk_days))))
                try:
                    code |= run(
                        market,
                        start=cursor,
                        end=chunk_end,
                        dry_run=dry_run,
                        sync_publish=False,
                        quiet=quiet,
                        lock_key=None,
                        context=context,
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("[%s] 事件分块异常", market)
                    code |= 1
                cursor = chunk_end
        return code
    finally:
        _release_lock(token, _BACKFILL_LOCK_KEY)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="新闻事件/信号 producer（影子）")
    parser.add_argument("--market", default="CN", help="CN/HK/US/FUTURES 或 ALL")
    parser.add_argument("--days", type=int, default=7, help="回看自然日")
    parser.add_argument("--chunk-days", type=int, default=7, help="长窗口分块自然日")
    parser.add_argument("--dry-run", action="store_true", help="只算不落库")
    parser.add_argument("--no-publish-sync", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    all_mode = str(args.market).strip().upper() == "ALL"
    markets = ["CN", "HK", "US", "FUTURES"] if all_mode else [args.market]
    if args.days > args.chunk_days:
        return run_chunked(
            markets,
            days=args.days,
            chunk_days=args.chunk_days,
            dry_run=args.dry_run,
            sync_publish=not args.no_publish_sync,
            quiet=args.quiet,
        )
    if all_mode:
        return run_all(
            markets,
            days=args.days,
            dry_run=args.dry_run,
            quiet=args.quiet,
        )
    return run(
        args.market,
        days=args.days,
        dry_run=args.dry_run,
        sync_publish=not args.no_publish_sync,
        quiet=args.quiet,
    )


if __name__ == "__main__":
    raise SystemExit(main())
