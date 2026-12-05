#!/usr/bin/env python3
"""有界历史 enrichment 回填（Huntly SQLite → news_article_enrichment）。

复用 ``enricher.run_full_rebuild`` 的快照/分批/断点续跑能力，只暴露更安全的
CLI 口径：

- 默认 **近 180 天**、**词典法**（``_RUNTIME_OVERRIDE=False``）：历史回填不跑
  FinBERT，速度可控；``model_version`` 不带 ``+finbert``，线上 FinBERT 行不会被降级；
- ``--finbert`` 才走 FinBERT（180 万页 CPU 约 80+ 小时，慎用）；
- ``--max-pages`` 可先跑一小段测吞吐；``--dry-run`` 只数页数不写库。

用法（容器内）::

    python backend/scripts/news_enrich_backfill.py --days 180 --dry-run
    python backend/scripts/news_enrich_backfill.py --days 180 --max-pages 5000
    python backend/scripts/news_enrich_backfill.py --days 30 --finbert
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.api.news import sentiment  # noqa: E402
from backend.services.api.news.enricher import (  # noqa: E402
    CN_TZ,
    _huntly_sqlite_ro,
    get_rebuild_progress,
    run_full_rebuild,
)

logger = logging.getLogger("news_enrich_backfill")


def _count_pages(days: int) -> int:
    cutoff = (datetime.now(CN_TZ) - timedelta(days=max(1, int(days)))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    conn = _huntly_sqlite_ro(timeout=30)
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM page WHERE connected_at >= ?", (cutoff,)
            ).fetchone()[0]
        )
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="有界历史 enrichment 回填")
    parser.add_argument("--days", type=int, default=180, help="回看自然日")
    parser.add_argument("--max-pages", type=int, default=None, help="最多扫描页数")
    parser.add_argument(
        "--finbert",
        action="store_true",
        help="历史回填也跑 FinBERT（CPU 极慢；默认词典法）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只数页数，不写库")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    total = _count_pages(args.days)
    cap = total if args.max_pages is None else min(total, int(args.max_pages))
    mode = "FinBERT" if args.finbert else "词典法（不跑 FinBERT）"
    print(
        f"窗口 {args.days} 天 · 页数 {total:,} · 本轮上限 {cap:,} · 模式 {mode}"
    )
    if args.dry_run:
        return 0

    if not args.finbert:
        # 只影响本进程；API/Celery 的 FinBERT 开关不受影响。
        sentiment._RUNTIME_OVERRIDE = False
        logger.info("回填进程内关闭 FinBERT：历史行写 model_version 不含 +finbert")

    code = run_full_rebuild(
        force=False,
        max_pages=args.max_pages,
        since_days=args.days,
        only_existing=False,
    )
    progress = get_rebuild_progress()
    print(
        f"完成：ok={progress.get('ok')} failed={progress.get('failed')} "
        f"processed={progress.get('processed')} total={progress.get('total')} "
        f"error={progress.get('error')}"
    )
    return 0 if code >= 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
