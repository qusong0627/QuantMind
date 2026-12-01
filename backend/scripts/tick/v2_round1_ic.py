#!/usr/bin/env python3
"""Round-1 diagnostic: per-day cross-sectional rank IC for every factor.

Method: within each trading minute rank all qualified stocks, pool the ranks
across minutes of the same day, then take one Pearson correlation per day.
Pooling after within-minute ranking equals an equal-weight average of the
per-minute rank ICs and is far cheaper than 240 correlations per day.

Labels are forward returns from the same minute. Sector excess is not
available in this build (no PIT membership) -- only market-relative.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
import time
from multiprocessing import Pool

import numpy as np
import pandas as pd

FACTORS = [
    "x_ret1", "x_ret5", "x_ret15", "accel5",          # group 1
    "net1m", "net15s", "net60s", "pos_frac5",          # group 2
    "impact5", "hold_vs_sell",                          # group 3
    "dd30", "rec30",                                    # group 4
    "imb1", "spread", "depth", "fresh",                 # group 5
    "gap", "drift_early", "drift_late", "auc_amt_ratio",  # auction
    "pos500", "dist_ma20", "dist_ma60", "std20", "amt20", "total_mv",  # background
]
LABELS = ["fwd30", "x_fwd30", "mfe30", "mae30", "fwd60", "x_fwd60"]
MINUTE_STEP = 5          # research grid: every 5th minute
MIN_N = 100              # minimum stocks in a minute to use it


def day_ic(path):
    day = os.path.basename(path)[5:13]
    cols = sorted(set(FACTORS) | set(LABELS) | {"tmin", "symbol", "qualified"})
    df = pd.read_parquet(path, columns=cols)
    df = df[(df.qualified == 1) & (df.tmin % MINUTE_STEP == 0)]
    if len(df) < 1000:
        return day, []
    out = []
    piv = {}
    for c in FACTORS + LABELS:
        p = df.pivot(index="tmin", columns="symbol", values=c)
        if p.notna().sum().sum() < MIN_N:
            continue
        piv[c] = p.rank(axis=1)
    for f in FACTORS:
        if f not in piv:
            continue
        rf = piv[f]
        for lab in LABELS:
            if lab not in piv:
                continue
            rl = piv[lab]
            mask = rf.notna() & rl.notna()
            n = int(mask.sum().sum())
            if n < MIN_N * 5:
                continue
            a = rf.where(mask).to_numpy().ravel()
            b = rl.where(mask).to_numpy().ravel()
            ok = np.isfinite(a) & np.isfinite(b)
            if ok.sum() < MIN_N * 5:
                continue
            ic = float(np.corrcoef(a[ok], b[ok])[0, 1])
            out.append({"day": day, "factor": f, "label": lab, "n": int(ok.sum()), "ic": ic})
    return day, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="/out/panel_v2")
    ap.add_argument("--out", default="/out/panel_v2/round1_ic.parquet")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    files = sorted(glob.glob(f"{args.panel}/date=*.parquet"))
    print(f"[plan] days={len(files)} workers={args.workers}", flush=True)
    rows = []
    t0 = time.time(); done = 0
    with Pool(args.workers) as pool:
        for day, out in pool.imap_unordered(day_ic, files, chunksize=4):
            rows.extend(out); done += 1
            if done % 50 == 0:
                print(f"[{day}] {done}/{len(files)} elapsed={time.time()-t0:.0f}s", flush=True)
    df = pd.DataFrame(rows)
    df["y"] = df.day.str[:4]
    df.to_parquet(args.out, index=False)
    print(f"[done] rows={len(df)} -> {args.out}")

    def agg(g):
        s = g.ic
        return pd.Series({"n_days": len(s), "ic": s.mean(),
                          "t": s.mean() / (s.std(ddof=1) / np.sqrt(len(s)))
                          if len(s) > 2 else np.nan})

    print("\n[rank IC] dev 2023-24 vs oos 2025")
    for f in FACTORS:
        cells = []
        for lab in ("x_fwd30", "mfe30", "mae30", "x_fwd60"):
            d = agg(df[(df.factor == f) & (df.label == lab) & (df.day < "20250101")])
            o = agg(df[(df.factor == f) & (df.label == lab) & (df.day >= "20250101")])
            cells.append(f"{d.ic:+.3f}/{o.ic:+.3f}({o.t:+.1f})")
        print(f"  {f:14s} " + " ".join(f"{c:>18s}" for c in cells))


if __name__ == "__main__":
    main()
