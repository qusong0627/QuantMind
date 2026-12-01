"""补齐 2015Q4 财务行（并行抓取，主线程写盘）。"""

from __future__ import annotations

import argparse
import os
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from backend.scripts.qmt_api.backfill_financials import (
    FIN_DIR,
    align_to_quantdb,
    collapse_reports,
    merge_into_quantdb,
)
from backend.scripts.qmt_api.client import QmtError, client

TABLES = {"balance": "ASHAREBALANCESHEET", "income": "ASHAREINCOME",
          "cashflow": "ASHARECASHFLOW", "pershare_index": "PERSHAREINDEX"}
TARGET = "20151231"


def symbols_with_pre2016() -> list[str]:
    folder = os.path.join(FIN_DIR, "income")
    out = []
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".parquet"):
            continue
        try:
            df = pd.read_parquet(os.path.join(folder, name), columns=["m_timetag"])
        except Exception:  # noqa: BLE001
            continue
        tags = pd.to_numeric(df.m_timetag, errors="coerce")
        if len(df) and (tags < 20160101).any() and not (tags == 20151231).any():
            out.append(name[:-8])
    return out


def fetch(rpc, symbol: str, table: str) -> tuple[str, str, pd.DataFrame | None]:
    try:
        wide = rpc.call(
            "get_financial_data",
            {
                "stock_list": [symbol],
                "table_list": [TABLES[table]],
                "start_time": "20151201",
                "end_time": "20160501",
                "report_type": "announce_time",
            },
        )
    except QmtError:
        return symbol, table, None
    if not hasattr(wide, "columns"):
        return symbol, table, None
    collapsed = collapse_reports(wide)
    if "m_timetag" not in collapsed.columns:
        return symbol, table, None
    return symbol, table, collapsed[collapsed["m_timetag"] == TARGET]


def main() -> None:
    parser = argparse.ArgumentParser(description="补齐 2015Q4（并行）")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    symbols = symbols_with_pre2016()
    symbols = symbols[args.offset:]
    if args.limit:
        symbols = symbols[: args.limit]
    jobs = [(symbol, table) for symbol in symbols for table in TABLES]
    print("symbols", len(symbols), "jobs", len(jobs), flush=True)

    rpc = client("rpc")
    added = 0
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for symbol, table, frame in pool.map(lambda job: fetch(rpc, *job), jobs):
            done += 1
            if frame is None or not len(frame):
                continue
            path = os.path.join(FIN_DIR, table, f"{symbol}.parquet")
            if not os.path.exists(path):
                continue
            cols = list(pd.read_parquet(path).columns)
            added += merge_into_quantdb(table, symbol, align_to_quantdb(frame, cols, symbol))
            if done % 200 == 0:
                print(f"{done}/{len(jobs)} added={added}", flush=True)
    print("done jobs", done, "added", added)


if __name__ == "__main__":
    main()
