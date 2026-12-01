#!/usr/bin/env python3
"""Phase B — build the factor matrix for the TDX/THS indicator study.

Every series is expressed as a dimensionless quantity (a ratio, a position in a
channel, or an oscillator value) rather than a price level, because a price-level
"factor" is just the price and gets killed by the co-linearity gate.

Definitions follow the official 通达信 function semantics (see the tdx-formula
skill's 函数列表):
    SMA(X,N,M) = EMA with alpha = M/N
    EMA(X,N)    = EMA with alpha = 2/(N+1)
    STD(X,N)    = sample standard deviation (ddof=1)

Output: /data/l2_study/factor_lab/factors_{year}.parquet
        columns = day, symbol, <series>, fwd{1,3,5,10,20,60}

No future functions anywhere (ZIG/PEAK/TROUGH/BACKSET/REFX/BARSNEXT/XMA...).
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from backend.scripts.factor_materialize.tdx_ind_defs import build  # noqa: E402

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
VAL = "/data/quantdb/5_technical_derived/valuation"
OUT = "/data/l2_study/factor_lab"
HORIZONS = (1, 3, 5, 10, 20, 60)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20160101")
    ap.add_argument("--end", default="20261110")
    args = ap.parse_args()
    t0 = time.time()
    os.makedirs(OUT, exist_ok=True)

    frames = []
    for pth in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(pth).split("=")[1]
        if not (args.start <= d <= args.end):
            continue
        x = pd.read_parquet(pth, columns=["symbol", "open", "high", "low", "close",
                                          "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    del frames
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p[p.amount > 0].sort_values(["symbol", "day"], kind="mergesort").reset_index(drop=True)
    for c in ("open", "high", "low", "close", "volume", "amount"):
        p[c] = p[c].astype("float64")
    print(f"[data] rows={len(p)} days={p.day.nunique()} ({time.time()-t0:.0f}s)", flush=True)

    f = build(p)
    print(f"[factors] {f.shape[1]-2} series ({time.time()-t0:.0f}s)", flush=True)

    G = p.groupby("symbol", sort=False)
    for h in HORIZONS:
        f[f"fwd{h}"] = G["close"].shift(-h) / p.close - 1

    # float32 + write by year
    for c in f.columns:
        if c not in ("day", "symbol"):
            f[c] = f[c].astype("float32")
    f["day"] = f["day"].astype(str)
    f["yr"] = f.day.str[:4]
    for yr, g in f.groupby("yr"):
        g.drop(columns=["yr"]).to_parquet(f"{OUT}/factors_{yr}.parquet", index=False)
        print(f"  [out] factors_{yr}.parquet rows={len(g)}", flush=True)
    print(f"[done] {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
