#!/usr/bin/env python3
"""Build the BOLL-S avoid list as (day, symbol) pairs.

S = previous close above the upper Bollinger band (BOLLB > 1) and today's close
back inside (BOLLB < 1). Empirically this precedes -0.3% to -1.1% of five-day
excess return, in every year from 2018 to 2026, and survives controlling for
20-day momentum.

Output: /data/l2_study/boll_s_avoid.parquet  (day, symbol)
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
OUT = "/data/l2_study/boll_s_avoid.parquet"


def main():
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not ("20240101" <= d <= "20261110"):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close", "amount"])
        x["day"] = d
        rows.append(x)
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p[p.amount > 0].sort_values(["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    mid = g["close"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    std = g["close"].transform(lambda s: s.rolling(20, min_periods=20).std())
    bollb = (p.close - (mid - 2 * std)) / (4 * std).replace(0, np.nan)
    prev = bollb.groupby(p.symbol).shift(1)
    s = (prev > 1) & (bollb < 1)
    out = p.loc[s, ["day", "symbol"]].drop_duplicates()
    out.to_parquet(OUT, index=False)
    print(f"[out] {OUT} rows={len(out)} days={out.day.nunique()} "
          f"{out.day.min()}~{out.day.max()}")


if __name__ == "__main__":
    main()
