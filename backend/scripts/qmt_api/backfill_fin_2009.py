#!/usr/bin/env python3
"""补 2009 年资产负债表/现金流量表（2010 年 TTM 因子的预热年）。

只 **追加** 2009 报告期：``write_table(..., replace_pre=False)`` 保留既有全部行，
新行按 ``m_timetag`` 去重优先。现有 2010-2015 / 2016+ 数据不动。

用法::

    python -m backend.scripts.qmt_api.backfill_fin_2009 --workers 8
    python -m backend.scripts.qmt_api.backfill_fin_2009 --limit 5   # 冒烟
"""

from __future__ import annotations

import argparse
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

from .backfill_financials_em import write_table
from .financial_sources import fetch_em_fast

log = logging.getLogger("fin2009")

FIN = Path("/data/quantdb/3_financial_data")
START, END = "20090101", "20091231"
SHEETS = ("balance", "cashflow")


def symbols() -> list[str]:
    panel = set(
        pd.read_parquet(
            "/data/quantdb/1_kline_data/daily_unadjusted/dt=20151231/data.parquet",
            columns=["symbol"],
        ).symbol.astype(str)
    )
    have = {p.name[:-8] for p in (FIN / "balance").glob("*.parquet")}
    return sorted(panel & have)


def process(symbol: str) -> tuple[str, int, str]:
    added = 0
    for sheet in SHEETS:
        try:
            frame = fetch_em_fast(symbol, sheet, START, END)
            if frame is None or not len(frame):
                continue
            added += write_table(symbol, sheet, frame, replace_pre=False)
        except Exception as exc:  # noqa: BLE001
            return symbol, added, f"{sheet}:{type(exc).__name__}:{str(exc)[:60]}"
    return symbol, added, ""


def main() -> None:
    ap = argparse.ArgumentParser(description="2009 年 balance/cashflow 追加")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--symbols", default="")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    syms = [s for s in args.symbols.split(",") if s] or symbols()
    if args.limit:
        syms = syms[: args.limit]
    log.info("符号 %d", len(syms))
    ok = err = rows = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(process, s): s for s in syms}
        for i, fut in enumerate(as_completed(futures), 1):
            symbol, n, msg = fut.result()
            rows += n
            if msg:
                err += 1
                log.warning("%s %s", symbol, msg)
            else:
                ok += 1
            if i % 200 == 0:
                log.info("%d/%d ok=%d err=%d rows=%d %.0fs", i, len(syms), ok, err, rows,
                         time.time() - t0)
    log.info("完成 ok=%d err=%d rows=%d %.0fs", ok, err, rows, time.time() - t0)


if __name__ == "__main__":
    main()
