#!/usr/bin/env python3
"""把一次「分族回填」的 staging 列并回主 staging 库（逐日列级合并）。

场景：factor1300 首轮 2010-2015 构建时财务帧为空，f13_* 族大面积 NaN；修好
财务源后只重跑 f13 名单，产出在另一个 staging 根。本脚本按日把 src 的指定列
合并进 dst（dst 行集与其余列不动）。

用法::

    python -m backend.scripts.factor_materialize.merge_staging_columns \\
        --src /data/quantdb_backfill/staging/factor1300_f13 \\
        --dst /data/quantdb_backfill/staging/factor1300 \\
        --start 20100104 --end 20151231 \\
        --columns-file /data/quantdb_backfill/staging/factor1300_f13_names.txt
"""

from __future__ import annotations

import argparse
import logging
import os
import time
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

log = logging.getLogger("merge_cols")


def main() -> None:
    ap = argparse.ArgumentParser(description="逐日列级合并 staging")
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--start", default="20100101")
    ap.add_argument("--end", default="20151231")
    ap.add_argument("--columns-file", required=True, help="每行一个列名")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    src, dst = Path(args.src), Path(args.dst)
    wanted = [ln.strip() for ln in Path(args.columns_file).read_text(encoding="utf-8").splitlines()
              if ln.strip()]
    days = sorted(p.name[3:] for p in src.glob("dt=*") if args.start <= p.name[3:] <= args.end)
    log.info("src 分区 %d（%s ~ %s），列 %d，apply=%s", len(days), days[0] if days else "-",
             days[-1] if days else "-", len(wanted), args.apply)
    if not args.apply:
        return

    merged = 0
    t0 = time.time()
    for i, day in enumerate(days, 1):
        sp = src / f"dt={day}" / "data.parquet"
        dp = dst / f"dt={day}" / "data.parquet"
        if not sp.is_file() or not dp.is_file():
            continue
        cols_present = set(pq.read_schema(sp).names) & set(wanted)
        cols_dst = set(pq.read_schema(dp).names)
        cols = sorted(cols_present & cols_dst)
        if not cols:
            continue
        s = pd.read_parquet(sp, columns=["symbol", *cols])
        d = pd.read_parquet(dp)
        before = d[cols].notna().sum().sum()
        d = d.set_index("symbol")
        s = s.set_index("symbol")
        common = d.index.intersection(s.index)
        d.loc[common, cols] = s.loc[common, cols]
        after = d[cols].notna().sum().sum()
        d = d.reset_index()
        tmp = dp.with_suffix(".parquet.tmp")
        d.to_parquet(tmp, index=False)
        os.replace(tmp, dp)
        merged += 1
        if i % 200 == 0:
            log.info("%d/%d 合并（最近一日非空 %d → %d）", i, len(days), before, after)
    log.info("完成 %d 分区，用时 %.0fs", merged, time.time() - t0)


if __name__ == "__main__":
    main()
