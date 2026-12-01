#!/usr/bin/env python3
"""Size-bucketed order-flow extractor (multi-party game view).

A-share convention by single-trade notional:
    XL >= 1,000,000   large institutional print
    L   200,000-1M    active large
    M    40,000-200k  mid
    S   < 40,000      retail

Per (day, symbol, minute) we keep buy/sell notional in each bucket, so the
analysis can build "who is on which side" features:
    large_net = XL+L net,  small_net = S net,  divergence = large - small,
    large_ratio, large_impact (price move per unit of large net flow).
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from multiprocessing import Pool

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import v1_core as C  # noqa: E402

OUT = "/out/game_2026"
_DAY_ROOT = {}
_SHARDS = (0,)
BUCKETS = [("xl", 1_000_000), ("l", 200_000), ("m", 40_000), ("s", 0)]


def extract_day(day):
    t0 = time.time()
    root = _DAY_ROOT[day]
    frames = []
    for sh in _SHARDS:
        tf = f"{root}/{C.L2_SUB}/trades/date={day}/shard_{sh:03d}.parquet"
        if not os.path.exists(tf):
            continue
        t = pd.read_parquet(tf, columns=["wd_code", "time_ms", "price_yuan", "qty",
                                         "dir", "is_valid"])
        t = t[t.is_valid & t.dir.isin(["B", "S"])].copy()
        t["sec"] = t.time_ms.map(C.sec_of_day)
        t = t[((t.sec >= 9.5 * 3600) & (t.sec <= 11.5 * 3600)) |
              ((t.sec >= 13 * 3600) & (t.sec <= 15 * 3600))]
        if t.empty:
            continue
        t["tmin"] = np.where(t.sec < 12 * 3600,
                             ((t.sec - 9.5 * 3600) // 60).astype(int),
                             120 + ((t.sec - 13 * 3600) // 60).astype(int))
        t = t[(t.tmin >= 0) & (t.tmin < 240)]
        t["amt"] = t.price_yuan * t.qty
        t["side"] = np.where(t.dir == "B", "b", "s")
        t["bk"] = pd.cut(t.amt, bins=[0, 40_000, 200_000, 1_000_000, np.inf],
                         labels=["s", "m", "l", "xl"], right=False)
        g = t.groupby(["wd_code", "tmin", "bk", "side"], observed=True)["amt"].sum()
        piv = g.unstack(["bk", "side"]).fillna(0.0)
        piv.columns = [f"{a}_{b}" for a, b in piv.columns]
        piv = piv.reset_index()
        piv["total_buy"] = piv[[c for c in piv.columns if c.endswith("_b")]].sum(axis=1) \
            if any(c.endswith("_b") for c in piv.columns) else 0.0
        piv["total_sell"] = piv[[c for c in piv.columns if c.endswith("_s")]].sum(axis=1) \
            if any(c.endswith("_s") for c in piv.columns) else 0.0
        cnt = t.groupby(["wd_code", "tmin"]).size().rename("n_trades").reset_index()
        piv = piv.merge(cnt, on=["wd_code", "tmin"], how="left")
        piv["day"] = day
        frames.append(piv)
    if not frames:
        return day, 0, time.time() - t0
    out = pd.concat(frames, ignore_index=True)
    for c in ("xl_b", "xl_s", "l_b", "l_s", "m_b", "m_s", "s_b", "s_s"):
        if c not in out.columns:
            out[c] = 0.0
    keep = ["day", "wd_code", "tmin", "xl_b", "xl_s", "l_b", "l_s", "m_b", "m_s",
            "s_b", "s_s", "total_buy", "total_sell", "n_trades"]
    out = out[keep].rename(columns={"wd_code": "symbol"})
    out.to_parquet(f"{OUT}/date={day}.parquet", index=False)
    return day, len(out), time.time() - t0


def main():
    global OUT, _DAY_ROOT, _SHARDS
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", required=True)
    ap.add_argument("--shards", default="0")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()
    OUT = args.out
    _SHARDS = tuple(int(x) for x in args.shards.split(","))
    os.makedirs(OUT, exist_ok=True)
    idx = C.day_index()
    days = [d.strip() for d in args.days.split(",") if d.strip()]
    days = [d for d in days if d in idx]
    print(f"[plan] days={len(days)} shards={_SHARDS}", flush=True)
    _DAY_ROOT = idx
    t0 = time.time(); done = 0
    with Pool(args.workers) as pool:
        for day, n, dt in pool.imap_unordered(extract_day, days, chunksize=1):
            done += 1
            print(f"[{day}] rows={n} t={dt:.0f}s ({done}/{len(days)} "
                  f"elapsed={time.time()-t0:.0f}s)", flush=True)
    print(f"[done] {done} days in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
