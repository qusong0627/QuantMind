#!/usr/bin/env python3
"""外部金融标题数据集 → ``news_gold_label``（金标种子，带来源，先不裁决）。

2026-12-05 拍板：外部 7,575 条 A 股公告标题（积极/消极）写入
``news_gold_label``，但必须可追溯、可撤销：

- ``annotator = 'external_bert_headlines'``
- ``adjudicated = false``（抽样复核后再置 true）
- ``labels = {sentiment, label_raw, source, title}``
- ``article_id = 'ext-bert-' + sha1(title)[:16]``

幂等：导入前删除本 annotator 的**未复核**旧行；已复核（adjudicated=true）
的行保留不动（唯一索引兜底，重复插入会被 DO NOTHING 跳过）。

用法（容器内）::

    python backend/scripts/news_gold_import.py --data /path/train_dict.txt --dry-run
    python backend/scripts/news_gold_import.py --data /path/train_dict.txt
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import sys
from collections import Counter
from pathlib import Path

import psycopg2
from psycopg2.extras import Json, execute_batch

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.scripts.news_headline_eval import Headline, load_headline_dataset  # noqa: E402

logger = logging.getLogger("news_gold_import")

ANNOTATOR = "external_bert_headlines"
DEFAULT_SOURCE = (
    "https://github.com/zhongyanghan/"
    "Sentiment-Analysis-of-Financial-News-Headlines-Based-on-BERT"
)


def _article_id(title: str) -> str:
    digest = hashlib.sha1(title.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"ext-bert-{digest}"


def _rows(items: list[Headline], source_uri: str) -> list[tuple[str, Json]]:
    out: list[tuple[str, Json]] = []
    for item in items:
        labels = {
            "sentiment": "positive" if item.label == 1 else "negative",
            "label_raw": "1" if item.label == 1 else "0",
            "source": source_uri,
            "title": item.title,
        }
        out.append((_article_id(item.title), Json(labels)))
    return out


def import_rows(rows: list[tuple[str, Json]], *, dry_run: bool = False) -> dict:
    if dry_run:
        return {"rows": len(rows), "written": 0, "dry_run": True}
    conn = psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "quantmind-db"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "quantmind"),
        password=os.getenv("POSTGRES_PASSWORD", "quantmind2026"),
        dbname=os.getenv("POSTGRES_DB", "quantmind"),
    )
    try:
        with conn.cursor() as cur:
            # 只清未复核的本 annotator；人工裁决过的保留。
            cur.execute(
                "DELETE FROM news_gold_label "
                "WHERE annotator = %s AND adjudicated = false",
                (ANNOTATOR,),
            )
            execute_batch(
                cur,
                """
                INSERT INTO news_gold_label (
                    article_id, event_id, labels, annotator, adjudicated
                ) VALUES (%s, NULL, %s, %s, false)
                ON CONFLICT (article_id)
                    WHERE annotator = 'external_bert_headlines'
                DO NOTHING
                """,
                [(aid, labels, ANNOTATOR) for aid, labels in rows],
                page_size=500,
            )
        conn.commit()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM news_gold_label WHERE annotator = %s",
                (ANNOTATOR,),
            )
            total = int(cur.fetchone()[0])
        return {"rows": len(rows), "written": total, "dry_run": False}
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="外部金融标题 → news_gold_label")
    parser.add_argument("--data", required=True, help=".txt/.xlsx/.csv")
    parser.add_argument("--source-uri", default=DEFAULT_SOURCE)
    parser.add_argument("--limit", type=int, default=0, help="只取前 N 条（0=全部）")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    items = load_headline_dataset(args.data)
    if args.limit > 0:
        items = items[: args.limit]
    rows = _rows(items, args.source_uri)
    dupes = len(rows) - len({aid for aid, _ in rows})
    if dupes:
        logger.warning("同标题重复 %d 条（同一 article_id 只保留一条）", dupes)
        seen: set[str] = set()
        unique: list[tuple[str, Json]] = []
        for aid, labels in rows:
            if aid in seen:
                continue
            seen.add(aid)
            unique.append((aid, labels))
        rows = unique
    info = import_rows(rows, dry_run=args.dry_run)
    dist = Counter("positive" if x.label == 1 else "negative" for x in items)
    print(
        f"样本 {len(items)}（积极 {dist.get('positive', 0)} / 消极 {dist.get('negative', 0)}）"
        f" · 待导入 {info['rows']} · 库内 {info['written']}"
        + ("（dry-run 未写库）" if info["dry_run"] else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
