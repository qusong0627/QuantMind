#!/usr/bin/env python3
"""Layer 1c: intraday (~1 hour) market sentiment, built from l2_min1.

For every trading day, compute market-wide aggregates at fixed cutoffs using
only bars up to that cutoff, then measure what the rest of the day did.

Cutoffs : 10:00, 10:30, 11:30 (Asia/Shanghai).
Features (all causal, up to the cutoff):
    brd_*    share of names trading above the 09:25 auction price
    nb_*     net active buy (buy_amount - sell_amount) / amount
    main_*   net large+xlarge (main-force) buy / amount
    ew_*     equal-weight return from the auction price to the cutoff
    disp_*   cross-sectional dispersion of that return
Targets :
    rest_*   equal-weight return from the cutoff to 15:00

Speed notes: `time` is already datetime64 and each partition is ordered by
symbol then time, so cutoffs are plain Timestamp comparisons and the last bar
per symbol is `groupby.last()`. No string conversion, no sorting.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
from multiprocessing import Pool

import numpy as np
import pandas as pd

ROOT = "/data/quantdb/1_kline_data/l2_min1"
CUTS = {"1000": "10:00", "1030": "10:30", "1130": "11:30"}
BUY = ["buy_amount", "sell_amount", "large_buy_amount", "large_sell_amount",
       "xlarge_buy_amount", "xlarge_sell_amount"]


def one_day(path: str) -> dict | None:
    day = os.path.basename(os.path.dirname(path)).split("=")[1]
    try:
        d = pd.read_parquet(path, columns=["symbol", "time", "close", "amount"] + BUY)
    except Exception as exc:  # noqa: BLE001
        print(f"[skip] {path}: {exc}", file=sys.stderr)
        return None
    if d.empty:
        return None
    d["net"] = d.buy_amount - d.sell_amount
    d["main"] = (d.xlarge_buy_amount + d.large_buy_amount
                 - d.xlarge_sell_amount - d.large_sell_amount)
    auc_t = pd.Timestamp(f"{day[:4]}-{day[4:6]}-{day[6:]} 09:25:00")
    auc = d[d.time == auc_t].set_index("symbol")["close"].astype(float).rename("p0")
    if auc.empty:
        # some days have no auction bar; fall back to each symbol's first bar
        auc = d.groupby("symbol")["close"].first().astype(float).rename("p0")
    body = d[d.time > auc_t]
    if body.empty:
        return None
    close_all = body.groupby("symbol")["close"].last().astype(float)
    close_all = close_all.reindex(auc.index).dropna()
    if close_all.empty:
        return None
    p0 = auc.reindex(close_all.index)

    out = {"day": day, "n_all": int(close_all.size)}
    for key, hhmm in CUTS.items():
        cut = pd.Timestamp(f"{day[:4]}-{day[4:6]}-{day[6:]} {hhmm}:00")
        m = body[body.time <= cut]
        if m.empty:
            continue
        px = m.groupby("symbol")["close"].last().astype(float).reindex(close_all.index)
        r_first = (px / p0 - 1).dropna()
        amt = float(m.amount.sum())
        out[f"brd_{key}"] = float((r_first > 0).mean())
        out[f"ew_{key}"] = float(r_first.mean())
        out[f"disp_{key}"] = float(r_first.std())
        out[f"nb_{key}"] = float(m.net.sum() / amt) if amt else np.nan
        out[f"main_{key}"] = float(m.main.sum() / amt) if amt else np.nan
        out[f"amt_{key}"] = amt
        out[f"n_{key}"] = int(r_first.size)
        out[f"rest_{key}"] = float((close_all / px - 1).mean())
        out[f"full_{key}"] = float((close_all / p0 - 1).mean())
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20170101")
    ap.add_argument("--end", default="20261110")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--out", default="/data/l2_study/intraday_sentiment.parquet")
    args = ap.parse_args()
    paths = []
    for p in sorted(glob.glob(f"{ROOT}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if args.start <= d <= args.end:
            f = os.path.join(p, "data.parquet")
            if os.path.exists(f):
                paths.append(f)
    print(f"[scan] {len(paths)} days, workers={args.workers}", flush=True)
    rows = []
    with Pool(args.workers) as pool:
        for i, r in enumerate(pool.imap_unordered(one_day, paths, chunksize=4)):
            if r:
                rows.append(r)
            if (i + 1) % 200 == 0:
                print(f"  {i+1}/{len(paths)}", flush=True)
    df = pd.DataFrame(rows).sort_values("day")
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    df.to_parquet(args.out, index=False)
    print(f"[out] {args.out} rows={len(df)} {df.day.min()} ~ {df.day.max()}", flush=True)
    print(df.describe().T.round(4).to_string())


if __name__ == "__main__":
    main()
