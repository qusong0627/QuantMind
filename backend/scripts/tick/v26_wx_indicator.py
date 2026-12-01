#!/usr/bin/env python3
"""Test the WeChat "机构专用超级指标" (TDX) exactly as published.

    SMX   = 3*SMA(RSV27,5,1) - 2*SMA(SMA(RSV27,5,1),3,1)
    ZLDN  = EMA(((2C+H+L)/4 - LLV(L,34)) / (HHV(H,34)-LLV(L,34)) * 100, 13)
    DNQSX = EMA(0.667*REF(ZLDN,1) + 0.333*ZLDN, 2)

    介入 = CROSS(ZLDN, 30) AND DNQSX < ZLDN
    加持 = CROSS(ZLDN, 60) AND DNQSX < ZLDN
    调整 = CROSS(DNQSX, ZLDN) AND DNQSX > 80

TDX SMA(X,N,M) is an EMA with alpha = M/N; TDX EMA(X,N) uses alpha = 2/(N+1).
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
H = (1, 3, 5, 10)


def sma_tdx(s: pd.Series, n: int, m: int) -> pd.Series:
    return s.ewm(alpha=m / n, adjust=False).mean()


def load(a, b):
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (a <= d <= b):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close", "high", "low", "amount"])
        x["day"] = d
        rows.append(x)
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p[p.amount > 0].sort_values(["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    ll27 = p.low.groupby(p.symbol).transform(lambda s: s.rolling(27, min_periods=27).min())
    hh27 = p.high.groupby(p.symbol).transform(lambda s: s.rolling(27, min_periods=27).max())
    rsv = (p.close - ll27) / (hh27 - ll27).replace(0, np.nan) * 100
    s1 = rsv.groupby(p.symbol).transform(lambda s: sma_tdx(s, 5, 1))
    s2 = s1.groupby(p.symbol).transform(lambda s: sma_tdx(s, 3, 1))
    p["smx"] = 3 * s1 - 2 * s2
    wp = (2 * p.close + p.high + p.low) / 4
    ll34 = p.low.groupby(p.symbol).transform(lambda s: s.rolling(34, min_periods=34).min())
    hh34 = p.high.groupby(p.symbol).transform(lambda s: s.rolling(34, min_periods=34).max())
    raw = (wp - ll34) / (hh34 - ll34).replace(0, np.nan) * 100
    p["zldn"] = raw.groupby(p.symbol).transform(
        lambda s: s.ewm(alpha=2 / 14, adjust=False).mean())
    mix = 0.667 * p.groupby("symbol")["zldn"].shift(1) + 0.333 * p.zldn
    p["dnqsx"] = mix.groupby(p.symbol).transform(
        lambda s: s.ewm(alpha=2 / 3, adjust=False).mean())
    gp = p.groupby("symbol", sort=False)
    z, zp = p.zldn, gp["zldn"].shift(1)
    dq, dqp = p.dnqsx, gp["dnqsx"].shift(1)
    p["ENTER"] = (z > 30) & (zp <= 30) & (dq < z)
    p["ADD"] = (z > 60) & (zp <= 60) & (dq < z)
    p["EXIT"] = (dq > z) & (dqp <= zp) & (dq > 80)
    for h in H:
        p[f"f{h}"] = gp["close"].shift(-h) / p.close - 1
        p[f"m{h}"] = p.groupby("day")[f"f{h}"].transform("mean")
    p["yr"] = p.day.str[:4]
    return p


def report(p, col, label):
    print(f"\n[{label}]")
    for yr in [str(y) for y in range(2018, 2027)]:
        s = p[(p.yr == yr) & p[col]]
        if len(s) < 100:
            continue
        cells = []
        for h in H:
            ex = (s[f"f{h}"] - s[f"m{h}"]).dropna()
            cells.append(f"{h}日 {ex.mean()*100:+.2f}%")
        win = ((s["f5"] - s["m5"]).dropna() > 0).mean()
        print(f"  {yr}: n={len(s):6d} " + " | ".join(cells) + f" | 5日胜率{win:.0%}")


def main():
    p = load("20170101", "20261110")
    print(f"[data] rows={len(p)} days={p.day.nunique()} "
          f"ENTER={p.ENTER.sum()} ADD={p.ADD.sum()} EXIT={p.EXIT.sum()}")
    report(p, "ENTER", "介入：ZLDN 上穿 30 且 DNQSX<ZLDN")
    report(p, "ADD", "加持：ZLDN 上穿 60 且 DNQSX<ZLDN")
    report(p, "EXIT", "调整：DNQSX 上穿 ZLDN 且 >80")


if __name__ == "__main__":
    main()
