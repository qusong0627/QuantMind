#!/usr/bin/env python3
"""新闻 → 个股日频特征增量构建（P0）。

链路::

    huntly_publish_index ──┐
                           ├─► news_features.aggregate_daily ──► PG news_stock_daily
    news_article_enrichment ┘

口径（详见 docs/新闻特征与个股推理_P0-P2_实施细案_20261205.md）：

- 发布时间只认 ``huntly_publish_index.published_at``；``enriched_at`` 只用来
  发现“迟到/重算”的文章，不决定新闻属于哪一天；
- 每轮固定重算最近 N 个交易日；再把 ``enriched_at > 水位`` 的文章映射到历史
  交易日一起重算（上限 60 天），避免 38 天前补 enrich 的新闻被当成今天的；
- 空市场（HK/FUTURES 常见）允许 0 行，``status=ok``，不报错、不阻断其他市场。

用法（容器内）::

    python backend/scripts/news_feature_build.py --market CN --days 5 --dry-run
    python backend/scripts/news_feature_build.py --market CN --days 5
    python backend/scripts/news_feature_build.py --market ALL --days 5
    python backend/scripts/news_feature_build.py --market CN --date 20261205
    python backend/scripts/news_feature_build.py --market CN \
        --since 2025-07-01 --end 2026-12-04   # P1 回填
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg2
from psycopg2.extras import RealDictCursor

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.shared.feature_source import validate_market  # noqa: E402
from backend.shared.news_feature_store import (  # noqa: E402
    get_state,
    load_allowed_industries,
    load_articles,
    record_run,
    set_state,
    upsert_daily,
    upsert_industry,
    upsert_market,
)
from backend.shared.news_features import (  # noqa: E402
    FEATURE_VERSION,
    aggregate_daily,
    aggregate_industry,
    aggregate_market,
    assign_trade_date,
    get_market_profile,
)
from backend.shared.trading_calendar import trading_days_xcal  # noqa: E402

logger = logging.getLogger("news_feature_build")

#: 单实例锁（与 news_tag_rollup 同款；TTL 比调度间隔长、比故障恢复短）
_LOCK_KEY = "qm:news:feature:build:lock"
_LOCK_TTL = 900
#: 迟到补偿最多回看天数（防一次大回填把 30 个交易日全量重算）
_LATE_MAX_DAYS = 60
#: 取数时在目标区间两端多取的日历天（覆盖周末/节假日/盘前）
_PAD_DAYS = 10


def _conn():
    return psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "quantmind-db"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "quantmind"),
        password=os.getenv("POSTGRES_PASSWORD", "quantmind2026"),
        dbname=os.getenv("POSTGRES_DB", "quantmind"),
    )


def _acquire_lock(token: str) -> bool:
    """Redis 不可达时放行（宿主 CLI 没 Redis 不该罢工），但留下告警。"""
    try:
        from backend.shared.redis_sentinel_client import get_redis_sentinel_client

        client = get_redis_sentinel_client()
        return bool(client.set(_LOCK_KEY, token.encode(), ex=_LOCK_TTL, nx=True))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Redis 不可用，本轮无锁运行（并发风险自负）: %s", exc)
        return True


def _release_lock(token: str) -> None:
    try:
        from backend.shared.redis_sentinel_client import get_redis_sentinel_client

        client = get_redis_sentinel_client()
        if client.get(_LOCK_KEY, use_slave=False) == token.encode():
            client.delete(_LOCK_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.warning("锁释放失败（TTL 兜底）: %s", exc)


def _parse_day(value: str | None) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("-", "")
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError as exc:
        raise SystemExit(f"日期格式应为 YYYYMMDD 或 YYYY-MM-DD: {value!r}") from exc


def _local_today(market: str) -> date:
    return datetime.now(get_market_profile(market).tz).date()


def _trading_days(market: str, start: date, end: date) -> list[date] | None:
    profile = get_market_profile(market)
    return trading_days_xcal(profile.calendar_market, start, end)


def _fetch_articles(start_utc: datetime, end_utc: datetime) -> list[dict[str, Any]]:
    """取区间内 enrichment 行（join 发布时间）；缺发布时间/标题的行不进入。"""
    return load_articles(start_utc, end_utc)


def _fetch_late_rows(
    since_enriched_at: datetime, since_published_at: datetime
) -> list[dict[str, Any]]:
    """水位后 enrich、但发布时间可能落在历史某天（迟到/重算）的行。"""
    sql = """
        SELECT e.enriched_at, p.published_at
        FROM news_article_enrichment e
        JOIN huntly_publish_index p ON p.huntly_page_id = e.huntly_page_id
        WHERE e.enriched_at > %s AND p.published_at >= %s
        ORDER BY p.published_at
    """
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (since_enriched_at, since_published_at))
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _recent_target_dates(market: str, days: int) -> list[date]:
    today = _local_today(market)
    start = today - timedelta(days=max(30, days * 3))
    cal = _trading_days(market, start, today)
    if cal is None:
        raise RuntimeError(f"{market} 交易日历不可用（trading_days_xcal=None）")
    out = [d for d in cal if d <= today][-days:]
    return out


def _range_target_dates(market: str, start: date, end: date) -> list[date]:
    cal = _trading_days(market, start, end)
    if cal is None:
        raise RuntimeError(f"{market} 交易日历不可用（trading_days_xcal=None）")
    return [d for d in cal if start <= d <= end]


def _late_target_dates(
    market: str,
    last_enriched_at: datetime | None,
    *,
    today: date,
) -> list[date]:
    """水位后新 enrich 的文章 → 它们真正归属的历史交易日（上限 60 天）。"""
    if last_enriched_at is None:
        return []
    floor = today - timedelta(days=_LATE_MAX_DAYS)
    # 发布时间最多回看 _LATE_MAX_DAYS；更老的交给显式 --since 回填，避免一次大回填
    # 把半年全部交易日都拉进本轮。
    start_utc = datetime.combine(floor, datetime.min.time(), tzinfo=timezone.utc)
    try:
        rows = _fetch_late_rows(last_enriched_at, start_utc)
    except Exception as exc:  # noqa: BLE001 - 水位补偿失败不阻塞主窗口
        logger.warning("迟到补偿查询失败（本轮只重建最近 N 天）: %s", exc)
        return []
    if not rows:
        return []
    cal = _trading_days(market, floor - timedelta(days=_PAD_DAYS), today)
    if cal is None:
        logger.warning("%s 日历不可用，跳过迟到补偿", market)
        return []
    out: set[date] = set()
    for row in rows:
        assigned = assign_trade_date(
            row["published_at"], market, cal, as_of=datetime.now(timezone.utc)
        )
        if assigned is not None:
            out.add(assigned[0])
    return sorted(d for d in out if d >= floor)


def _window_utc(market: str, target_dates: list[date]) -> tuple[datetime, datetime]:
    """目标交易日 → 取数 UTC 区间（两端多取 padding）。"""
    profile = get_market_profile(market)
    first = datetime.combine(
        target_dates[0] - timedelta(days=_PAD_DAYS),
        datetime.min.time(),
        tzinfo=profile.tz,
    )
    last = datetime.combine(
        target_dates[-1] + timedelta(days=2),
        dt_time(23, 59, 59),
        tzinfo=profile.tz,
    )
    return first.astimezone(timezone.utc), last.astimezone(timezone.utc)


def _sync_publish_index() -> None:
    """复用 rollup 的增量索引同步（唯一实现）；失败只告警。"""
    try:
        from backend.scripts.news_tag_rollup import sync_publish_index

        asyncio.run(sync_publish_index())
    except Exception as exc:  # noqa: BLE001
        logger.warning("发布时间索引同步失败（继续用已有索引）: %s", exc)


def run(
    market: str,
    *,
    days: int = 5,
    date_arg: date | None = None,
    since: date | None = None,
    end: date | None = None,
    dry_run: bool = False,
    sync_publish: bool = True,
    quiet: bool = False,
) -> int:
    mk = validate_market(market)
    token = uuid.uuid4().hex
    if not _acquire_lock(token):
        logger.warning("[%s] 已有实例在跑，本轮跳过", mk)
        return 0
    t0 = time.time()
    try:
        if sync_publish:
            _sync_publish_index()
        today = _local_today(mk)
        if date_arg is not None:
            if not _trading_days(mk, date_arg, date_arg):
                logger.error(
                    "[%s] %s 不是交易日（或日历不可用），拒绝构建", mk, date_arg
                )
                return 1
            targets = [date_arg]
        elif since is not None:
            targets = _range_target_dates(mk, since, end or today)
        else:
            targets = _recent_target_dates(mk, max(1, int(days)))
        state = get_state(mk) if not dry_run else None
        # 显式 --date / --since 是确定性重建，不再叠水位补偿；只有滚动模式才补迟到。
        late = (
            _late_target_dates(mk, (state or {}).get("last_enriched_at"), today=today)
            if date_arg is None and since is None
            else []
        )
        targets = sorted(set(targets) | set(late))
        # P0 不写未来交易日分区：周末/盘后新闻归下一交易日，但等那个交易日的
        # build 再落库（beat 每 30 分钟，开盘前足够），避免因子页 latest_dt 跑到未来。
        targets = [d for d in targets if d <= today]
        if not targets:
            if not quiet:
                print(f"[{mk}] 无可重建交易日")
            return 0

        # 右端多取 10 天：targets[-1] 收盘后到下一交易日的文章要能“归到下一
        # 交易日再被 target_set 过滤掉”，不能因为日历不够而误记成 future。
        all_days = _trading_days(
            mk,
            targets[0] - timedelta(days=_PAD_DAYS),
            targets[-1] + timedelta(days=_PAD_DAYS),
        )
        if all_days is None:
            for d in targets:
                record_run(
                    market=mk,
                    trade_date=d,
                    status="blocked",
                    error="trading_days_xcal=None",
                )
            logger.error("[%s] 交易日历不可用，本轮 blocked", mk)
            return 1
        start_utc, end_utc = _window_utc(mk, targets)
        articles = _fetch_articles(start_utc, end_utc)
        target_set = set(targets)
        by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
        future_dropped = 0
        out_of_window = 0
        now_utc = datetime.now(timezone.utc)
        max_enriched: datetime | None = None
        for article in articles:
            enriched = article.get("enriched_at")
            if isinstance(enriched, datetime):
                max_enriched = (
                    enriched if max_enriched is None else max(max_enriched, enriched)
                )
            assigned = assign_trade_date(
                article["published_at"], mk, all_days, as_of=now_utc
            )
            if assigned is None:
                future_dropped += 1
                continue
            trade_day, session = assigned
            if trade_day not in target_set:
                # 属于下一交易日/窗口外的文章：本轮不写，不是“未来时间戳”。
                out_of_window += 1
                continue
            item = dict(article)
            item["session"] = session
            by_day[trade_day].append(item)

        total_rows = 0
        total_articles = 0
        total_industry = 0
        guard_total: Counter[str] = Counter()
        allowed_industries = load_allowed_industries()
        for trade_day in targets:
            items = by_day.get(trade_day, [])
            rows, guards = aggregate_daily(items, mk, trade_day)
            industry_rows = aggregate_industry(
                items, mk, trade_day, allowed_industries=allowed_industries
            )
            market_row = aggregate_market(items, mk, trade_day)
            total_rows += len(rows)
            total_articles += len(items)
            total_industry += len(industry_rows)
            guard_total.update(guards)
            if not quiet:
                print(
                    f"[{mk}] {trade_day}: 文章 {len(items)} → 标的 {len(rows)} "
                    f"· 行业 {len(industry_rows)} · guards={guards}"
                )
            if dry_run:
                continue
            try:
                n = upsert_daily(rows)
                upsert_industry(industry_rows)
                upsert_market([market_row])
                record_run(
                    market=mk,
                    trade_date=trade_day,
                    feature_version=FEATURE_VERSION,
                    status="ok",
                    n_articles=len(items),
                    n_symbols=len(rows),
                    guard_counts=guards,
                )
                logger.info("[%s] %s 写入 %d 行", mk, trade_day, n)
            except Exception as exc:  # noqa: BLE001 - 单日失败不阻断其他日
                logger.exception("[%s] %s 写入失败", mk, trade_day)
                record_run(
                    market=mk,
                    trade_date=trade_day,
                    feature_version=FEATURE_VERSION,
                    status="failed",
                    n_articles=len(items),
                    n_symbols=len(rows),
                    guard_counts=guards,
                    error=str(exc)[:1000],
                )
        if not dry_run:
            set_state(
                mk,
                feature_version=FEATURE_VERSION,
                last_enriched_at=max_enriched,
                last_success_at=datetime.now(timezone.utc),
            )
        if not quiet:
            print(
                f"[{mk}] 完成：{len(targets)} 个交易日 · 文章 {total_articles} · "
                f"特征行 {total_rows} · 行业行 {total_industry} · "
                f"未来丢弃 {future_dropped} · "
                f"窗口外 {out_of_window} · "
                f"guards {dict(guard_total)} · {time.time() - t0:.1f}s"
            )
        return 0
    finally:
        _release_lock(token)


def run_since(
    market: str,
    start: date,
    end: date,
    *,
    chunk_days: int = 30,
    dry_run: bool = False,
    sync_publish: bool = True,
    quiet: bool = False,
) -> int:
    """按自然日分块回溯（每块单独取数，避免半年 180 万行一次进内存）。"""
    code = 0
    first = True
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + timedelta(days=max(1, int(chunk_days)) - 1))
        code |= run(
            market,
            since=cursor,
            end=chunk_end,
            dry_run=dry_run,
            sync_publish=sync_publish and first,
            quiet=quiet,
        )
        cursor = chunk_end + timedelta(days=1)
        first = False
    return code


def run_all(
    markets: list[str],
    *,
    days: int = 5,
    dry_run: bool = False,
    quiet: bool = False,
) -> int:
    """四市场串行；索引只同步一次。任一市场 blocked/failed 记 1，但不阻断后面。"""
    _sync_publish_index()
    code = 0
    for market in markets:
        try:
            code |= run(
                market,
                days=days,
                dry_run=dry_run,
                sync_publish=False,
                quiet=quiet,
            )
        except Exception:  # noqa: BLE001
            logger.exception("[%s] 构建异常", market)
            code |= 1
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="新闻 → 个股日频特征（P0）")
    parser.add_argument(
        "--market",
        default="CN",
        help="CN/HK/US/FUTURES 或 ALL（默认 CN）",
    )
    parser.add_argument("--days", type=int, default=5, help="最近 N 个交易日")
    parser.add_argument("--date", default=None, help="只重建某交易日（YYYYMMDD）")
    parser.add_argument("--since", default=None, help="回填起点（YYYY-MM-DD）")
    parser.add_argument("--end", default=None, help="回填终点（默认今天）")
    parser.add_argument(
        "--chunk-days", type=int, default=30, help="--since 回溯时每块自然日"
    )
    parser.add_argument("--dry-run", action="store_true", help="只算不落库")
    parser.add_argument(
        "--no-publish-sync", action="store_true", help="跳过发布时间索引同步"
    )
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--quiet", action="store_true", help="只留日志")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    since, end = _parse_day(args.since), _parse_day(args.end)
    if since is not None:
        all_mode = str(args.market).strip().upper() == "ALL"
        markets = ["CN", "HK", "US", "FUTURES"] if all_mode else [args.market]
        if not args.no_publish_sync:
            _sync_publish_index()
        code = 0
        for market in markets:
            try:
                code |= run_since(
                    market,
                    since,
                    end or _local_today(market),
                    chunk_days=args.chunk_days,
                    dry_run=args.dry_run,
                    sync_publish=False,
                    quiet=args.quiet,
                )
            except Exception:  # noqa: BLE001 - 单市场失败不阻断其他
                logger.exception("[%s] 分块回溯异常", market)
                code |= 1
        return code
    if str(args.market).strip().upper() == "ALL":
        markets = ["CN", "HK", "US", "FUTURES"]
        return run_all(markets, days=args.days, dry_run=args.dry_run, quiet=args.quiet)
    return run(
        args.market,
        days=args.days,
        date_arg=_parse_day(args.date),
        since=None,
        end=end,
        dry_run=args.dry_run,
        sync_publish=not args.no_publish_sync,
        quiet=args.quiet,
    )


if __name__ == "__main__":
    raise SystemExit(main())
