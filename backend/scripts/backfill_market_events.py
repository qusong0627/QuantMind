#!/usr/bin/env python3
"""市场事件数据回填 CLI（断点续跑）。

用法::

    # 日线派生涨停事件 + 市场宽度（2010+，本地计算）
    python backend/scripts/backfill_market_events.py derived --start 20100101

    # 东财龙虎榜（2007+，实测 2010 起稳定）
    python backend/scripts/backfill_market_events.py lhb --start 20100101

    # 同花顺板块成员历史（~948 次请求）
    python backend/scripts/backfill_market_events.py ths

    # zzshare 涨停明细/原因（源端 2019-04+）
    python backend/scripts/backfill_market_events.py zz-limit --start 20190401

    # zzshare 板块排名（源端 2023+）
    python backend/scripts/backfill_market_events.py zz-plates --start 20230103

    # zzshare 情绪序列（一次性）
    python backend/scripts/backfill_market_events.py sentiment

    # 查看进度
    python backend/scripts/backfill_market_events.py status

落盘：``data/quantcustom/events``（可用 QM_EVENT_STORE_DIR 覆盖）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from event_backfill import (  # noqa: E402
    delisted_supplement,
    lhb,
    limit_up,
    plates_proxy,
    store,
    ths_members,
    zzshare_jobs,
)


def _print(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def cmd_status(_: argparse.Namespace) -> None:
    cp = store.Checkpoint()
    jobs = [
        "derived_day",
        "lhb_day",
        "ths_board",
        "zz_limit_up_day",
        "zz_plates_day",
        "plates_proxy_day",
        "delisted_symbol",
    ]
    try:
        _print({job: cp.stats(job) for job in jobs})
    finally:
        cp.close()
    print("\nmanifest:", store.event_dir() / "_manifest.json")


def cmd_all(args: argparse.Namespace) -> None:
    _print(limit_up.run_derived(args.start or 20100101, args.end, resume=args.resume))
    _print(lhb.run_lhb(args.start or 20100101, args.end, resume=args.resume))
    _print(ths_members.run_ths_members(resume=args.resume))
    _print(
        zzshare_jobs.run_limit_up_vendor(
            args.start or 20190401, args.end, resume=args.resume
        )
    )
    _print(zzshare_jobs.run_sentiment())
    _print(
        zzshare_jobs.run_plates_rank(
            args.start or 20230103, args.end, resume=args.resume
        )
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="市场事件数据回填（断点续跑）")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, default_start: int, help_text: str) -> None:
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("--start", type=int, default=default_start, help="YYYYMMDD")
        sp.add_argument("--end", type=int, default=20991231, help="YYYYMMDD")
        sp.add_argument("--no-resume", action="store_true", help="忽略断点全量重跑")
        sp.set_defaults(func=fn)

    add(
        "derived",
        lambda a: _print(limit_up.run_derived(a.start, a.end, not a.no_resume)),
        20100101,
        "日线派生涨停事件/宽度",
    )
    add(
        "lhb",
        lambda a: _print(lhb.run_lhb(a.start, a.end, not a.no_resume)),
        20100101,
        "东财龙虎榜",
    )
    add(
        "zz-limit",
        lambda a: _print(
            zzshare_jobs.run_limit_up_vendor(a.start, a.end, not a.no_resume)
        ),
        20190401,
        "zzshare 涨停明细/原因",
    )
    add(
        "zz-plates",
        lambda a: _print(zzshare_jobs.run_plates_rank(a.start, a.end, not a.no_resume)),
        20230103,
        "zzshare 板块排名",
    )
    add(
        "plates-proxy",
        lambda a: _print(
            plates_proxy.run_plates_proxy(a.start, a.end, not a.no_resume)
        ),
        20100104,
        "板块热度代理（需先跑 ths）",
    )

    sp = sub.add_parser("ths", help="同花顺板块成员历史")
    sp.add_argument("--no-resume", action="store_true")
    sp.set_defaults(func=lambda a: _print(ths_members.run_ths_members(not a.no_resume)))

    sp = sub.add_parser("sentiment", help="zzshare 情绪序列")
    sp.set_defaults(func=lambda a: _print(zzshare_jobs.run_sentiment()))

    sp = sub.add_parser("delisted", help="退市股补充回填（2010+，zzshare 日线）")
    sp.add_argument("--start", type=int, default=20100104)
    sp.add_argument("--end", type=int, default=20991231)
    sp.add_argument("--no-resume", action="store_true")
    sp.set_defaults(
        func=lambda a: _print(
            delisted_supplement.run_delisted_supplement(a.start, a.end, not a.no_resume)
        )
    )

    sp = sub.add_parser("delisted-merge", help="把退市股补充事件合并进主分区")
    sp.set_defaults(func=lambda a: _print(delisted_supplement.merge_into_events()))

    sp = sub.add_parser(
        "normalize-source", help="给旧事件分区补 source 列（一次性迁移）"
    )
    sp.set_defaults(func=lambda a: _print(limit_up.ensure_source_column()))

    sp = sub.add_parser("all", help="按顺序跑全部任务（耗时长）")
    sp.add_argument("--start", type=int, default=20100101)
    sp.add_argument("--end", type=int, default=20991231)
    sp.add_argument("--no-resume", action="store_true")
    sp.set_defaults(func=cmd_all)

    sp = sub.add_parser("status", help="查看断点进度")
    sp.set_defaults(func=cmd_status)
    return p


def main() -> None:
    args = build_parser().parse_args()
    if hasattr(args, "no_resume"):
        args.resume = not args.no_resume
    args.func(args)


if __name__ == "__main__":
    main()
