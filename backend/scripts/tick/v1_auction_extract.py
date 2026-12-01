#!/usr/bin/env python3
"""Point-in-time call-auction extractor.

Everything here is known by 09:25:00 (open auction) or 15:00:00 (close
auction). No continuous-session data is read, so nothing can leak forward.

Open auction 09:15-09:25: the venue publishes a virtual matching price in
申买价1/申卖价1 (they are equal) and the virtual matched volume in
申买量1/申卖量1. At 09:25:00 the real matched price/volume appear.
Close auction 14:57-15:00: same idea, final values at 15:00:00.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from multiprocessing import Pool

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import v1_core as C  # noqa: E402

COLS = ["wd_code", "time_ms", "成交价", "当日累计成交量", "当日成交额",
        "申买价1", "申卖价1", "申买量1", "申卖量1"]
OUT = "/out/auction_v1"
_DAY_ROOT = {}
_SHARDS = (0,)


def _frame(df, hms_lo, hms_hi, first=True):
    hms = (df.time_ms // 1000) % 1_000_000
    x = df[(hms >= hms_lo) & (hms <= hms_hi)]
    if x.empty:
        return None
    x = x.sort_values("time_ms", kind="mergesort")
    g = x.groupby("wd_code", sort=False)
    return g.first() if first else g.last()


def extract_day(day):
    t0 = time.time()
    root = _DAY_ROOT[day]
    frames = []
    for sh in _SHARDS:
        sf = f"{root}/{C.L2_SUB}/snapshot/date={day}/shard_{sh:03d}.parquet"
        if not os.path.exists(sf):
            continue
        s = pd.read_parquet(sf, columns=COLS)
        hms = (s.time_ms // 1000) % 1_000_000
        x = s[((hms >= 91500) & (hms <= 92500)) | ((hms >= 145700) & (hms <= 150000))]
        if x.empty:
            continue
        a15 = _frame(x, 91500, 91559, True)          # first indicative print
        a20 = _frame(x, 91559, 92000, False)         # last print by 09:20
        a24 = _frame(x, 92400, 92459, False)         # last print before the match
        a25 = _frame(x, 92500, 92500, True)          # matched price/volume
        c57 = _frame(x, 145700, 145759, False)       # first close-auction print
        c59 = _frame(x, 145900, 145959, False)       # last print before 15:00
        c00 = _frame(x, 150000, 150000, True)        # final close print

        idx = sorted(set().union(*[set(p.index) for p in (a15, a20, a24, a25, c57, c59, c00)
                                   if p is not None]))
        if not idx:
            continue
        f = pd.DataFrame(index=pd.Index(idx, name="symbol"))
        f["day"] = day

        def take(src, name, col):
            f[name] = src[col] if src is not None else pd.Series(dtype=float)

        take(a15, "auc_p_0915", "申买价1")
        take(a20, "auc_p_0920", "申买价1")
        take(a24, "auc_p_0924", "申买价1")
        take(a20, "auc_v_0920", "申买量1")
        take(a24, "auc_v_0924", "申买量1")
        take(a25, "auc_p_0925", "成交价")
        take(a25, "auc_v_0925", "当日累计成交量")
        take(a25, "auc_amt_0925", "当日成交额")
        take(c57, "cauc_p_1457", "申买价1")
        take(c59, "cauc_p_1459", "申买价1")
        take(c00, "cauc_p_1500", "成交价")
        take(c57, "cauc_v_1457", "当日累计成交量")
        take(c00, "cauc_v_1500", "当日累计成交量")
        take(c00, "cauc_amt_1500", "当日成交额")
        # prices are in 1/10000 yuan in the raw snapshot
        for c in ("auc_p_0915", "auc_p_0920", "auc_p_0924", "auc_p_0925",
                  "cauc_p_1457", "cauc_p_1459", "cauc_p_1500"):
            f[c] = f[c] / 10000.0
        frames.append(f)
    if not frames:
        return day, 0, time.time() - t0
    out = pd.concat(frames)
    out = out[~out.index.duplicated(keep="last")].reset_index()
    out.to_parquet(f"{OUT}/date={day}.parquet", index=False)
    return day, len(out), time.time() - t0


def main():
    global OUT, _DAY_ROOT, _SHARDS
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", default="")
    ap.add_argument("--shards", default="0")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    OUT = args.out
    _SHARDS = tuple(int(x) for x in args.shards.split(","))
    os.makedirs(OUT, exist_ok=True)
    idx = C.day_index()
    days = sorted(idx)
    if args.days:
        days = [d.strip() for d in args.days.split(",") if d.strip()]
    if not args.force:
        days = [d for d in days if not os.path.exists(f"{OUT}/date={d}.parquet")]
    print(f"[plan] days={len(days)} shards={_SHARDS} workers={args.workers}", flush=True)
    _DAY_ROOT = idx
    t0 = time.time(); done = 0
    with Pool(args.workers) as pool:
        for day, n, dt in pool.imap_unordered(extract_day, days, chunksize=1):
            done += 1
            if done % 20 == 0 or done == len(days):
                print(f"[{day}] rows={n} t={dt:.1f}s ({done}/{len(days)} "
                      f"elapsed={time.time()-t0:.0f}s)", flush=True)
    print(f"[done] {done} days in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
