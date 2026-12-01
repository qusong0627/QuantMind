#!/usr/bin/env python3
"""Test the TDX BOLL signal exactly as written.

    MID    = MA(C,20)
    TMP    = STD(C,20)
    TOP    = MID + 2*TMP
    BOTTOM = MID - 2*TMP
    BOLLB  = (C - BOTTOM) / (TOP - BOTTOM)      # where price sits in the band
    WIDTH  = 0.6 * (TOP - BOTTOM) / MID

    B (buy)  : CROSS(BOLLB, WIDTH)              # position crosses the width
    S (sell) : REF(BOLLB,1) > 1 AND BOLLB < 1   # closed outside the top band,
                                                # back inside today

Reports how often each fires and the forward return after it, both raw and
relative to the equal-weight market on the same day, year by year.
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
HORIZONS = (1, 3, 5, 10)


def load(a, b):
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (a <= d <= b):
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
    top = mid + 2 * std
    bot = mid - 2 * std
    p["bollb"] = (p.close - bot) / (top - bot).replace(0, np.nan)
    p["width"] = 0.6 * (top - bot) / mid.replace(0, np.nan)
    prev_b = p.groupby("symbol", sort=False)["bollb"].shift(1)
    prev_w = p.groupby("symbol", sort=False)["width"].shift(1)
    p["B"] = (p.bollb > p.width) & (prev_b <= prev_w)
    p["S"] = (prev_b > 1) & (p.bollb < 1)
    for h in HORIZONS:
        p[f"f{h}"] = g["close"].shift(-h) / p.close - 1
    # equal-weight market forward return, same day
    for h in HORIZONS:
        p[f"m{h}"] = p.groupby("day")[f"f{h}"].transform("mean")
    p["yr"] = p.day.str[:4]
    return p


def report(p, col, label):
    print(f"\n[{label}] 触发次数与前瞻收益（超额 = 个股 − 当日全市场等权）")
    for yr in ("2019", "2020", "2021", "2022", "2023", "2024", "2025", "2026"):
        s = p[(p.yr == yr) & p[col]]
        if len(s) < 100:
            continue
        cells = []
        for h in HORIZONS:
            ex = (s[f"f{h}"] - s[f"m{h}"]).dropna()
            cells.append(f"{h}日 {(ex.mean()*100):+.2f}%")
        win = ((s["f5"] - s["m5"]).dropna() > 0).mean()
        print(f"  {yr}: n={len(s):6d} ({len(s)/p[p.yr==yr].shape[0]:5.2%}) "
              + " | ".join(cells) + f" | 5日胜率{win:.0%}")


def main():
    p = load("20180101", "20261110")
    print(f"[data] rows={len(p)} days={p.day.nunique()} "
          f"B={p.B.sum()} ({p.B.mean():.2%}) S={p.S.sum()} ({p.S.mean():.2%})")
    report(p, "B", "B 买点：BOLLB 上穿 WIDTH")
    report(p, "S", "S 卖点：收在上轨外后回到带内")
    base = p.dropna(subset=["f5", "m5"])
    print(f"\n[基准] 全样本 5 日超额均值 = "
          f"{((base['f5']-base['m5']).mean()*100):+.3f}%  n={len(base)}")
    for h in HORIZONS:
        ex = (p[f"f{h}"] - p[f"m{h}"]).dropna()
        print(f"  {h}日超额均值 {ex.mean()*100:+.3f}%")


if __name__ == "__main__":
    main()
