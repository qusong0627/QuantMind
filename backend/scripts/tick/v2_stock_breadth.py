#!/usr/bin/env python3
"""Per-stock breadth profile: the market breadth panel, rewritten per name.

Over a trailing 60-trading-day window, for each stock:
    vol_bias      (up-day amount - down-day amount) / total amount
    ad_ratio      up days / down days
    amt_ratio     up-day amount / down-day amount
    above20_frac  share of days with close > MA20
    above60_frac  share of days with close > MA60
    breadth_mom   19-day A/D minus 39-day A/D (is the stock's breadth expanding?)
    lu_ld         (limit-up days - limit-down days) / 60
    nh_nl         (60-day-high days - 60-day-low days) / 60

Each item is then percentile-ranked across the cross-section each day, so the
output is a 0-1 distribution (hot = high), matching the market panel's
hot/neutral/cold framing. The composite is the mean of the items that carry a
consistent sign in the development window.
"""
from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
WIN = 60


def load_daily(start="20240101", end="20261110"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "high", "low", "close",
                                        "volume", "amount"])
        x["day"] = d
        frames.append(x)
    return pd.concat(frames, ignore_index=True).sort_values(
        ["symbol", "day"], kind="mergesort")


def per_stock(p):
    g = p.groupby("symbol", sort=False)
    p["ret"] = g["close"].pct_change()
    p["ma20"] = g["close"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p["ma60"] = g["close"].transform(lambda x: x.rolling(60, min_periods=60).mean())
    p["up"] = (p.ret > 0).astype(float)
    p["dn"] = (p.ret < 0).astype(float)
    p["up_amt"] = np.where(p.ret > 0, p.amount, 0.0)
    p["dn_amt"] = np.where(p.ret < 0, p.amount, 0.0)
    p["a20"] = (p.close > p.ma20).astype(float)
    p["a60"] = (p.close > p.ma60).astype(float)
    p["lu"] = (p.ret >= 0.098).astype(float)
    p["ld"] = (p.ret <= -0.098).astype(float)
    p["hi60"] = g["close"].transform(lambda x: x.rolling(60, min_periods=60).max())
    p["lo60"] = g["close"].transform(lambda x: x.rolling(60, min_periods=60).min())
    p["nh"] = (p.close >= p.hi60 - 1e-9).astype(float)
    p["nl"] = (p.close <= p.lo60 + 1e-9).astype(float)
    g = p.groupby("symbol", sort=False)
    r = lambda c, w=WIN, mn=WIN//2: g[c].transform(lambda x: x.rolling(w, min_periods=mn).mean())
    p[f"ad_ratio"] = r("up") / (r("dn") + 1e-6)
    p[f"amt_ratio"] = r("up_amt") / (r("dn_amt") + 1e-6)
    p["vol_bias"] = (r("up_amt") - r("dn_amt")) / (r("up_amt") + r("dn_amt") + 1e-6)
    p["above20_frac"] = r("a20")
    p["above60_frac"] = r("a60")
    p["lu_ld"] = r("lu") - r("ld")
    p["nh_nl"] = r("nh") - r("nl")
    ad19 = g["up"].transform(lambda x: x.rolling(19, min_periods=10).mean()) - \
           g["dn"].transform(lambda x: x.rolling(19, min_periods=10).mean())
    ad39 = g["up"].transform(lambda x: x.rolling(39, min_periods=20).mean()) - \
           g["dn"].transform(lambda x: x.rolling(39, min_periods=20).mean())
    p["breadth_mom"] = ad19 - ad39
    for k in (1, 3, 5):
        p[f"fwd{k}"] = g["close"].shift(-k) / p["close"] - 1
    mk = p.groupby("day")[[f"fwd{k}" for k in (1, 3, 5)]].mean()
    for k in (1, 3, 5):
        p[f"xfwd{k}"] = p[f"fwd{k}"] - p.day.map(mk[f"fwd{k}"])
    return p


ITEMS = ["vol_bias", "ad_ratio", "amt_ratio", "above20_frac", "above60_frac",
         "breadth_mom", "lu_ld", "nh_nl"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20260101")
    ap.add_argument("--end", default="20261110")
    ap.add_argument("--out", default="/out/panel_2026/stock_breadth.parquet")
    args = ap.parse_args()
    p = per_stock(load_daily(end=args.end))
    p = p[p.day.between("20250401", args.end)].copy()
    for c in ITEMS:
        p[f"p_{c}"] = p.groupby("day")[c].rank(pct=True)
    p["hot_score"] = p[[f"p_{c}" for c in ITEMS]].mean(axis=1)
    keep = (["day", "symbol", "close"] + ITEMS + [f"p_{c}" for c in ITEMS]
            + ["hot_score", "fwd1", "fwd3", "fwd5", "xfwd1", "xfwd3", "xfwd5"])
    p[keep].to_parquet(args.out, index=False)
    print(f"[out] rows={len(p)} -> {args.out}")

    dev = p[p.day < "20260701"]; oos = p[p.day >= "20260701"]
    print("\n[rank IC] dev 2026H1 / oos 2026H2")
    for c in ITEMS + ["hot_score"]:
        cells = []
        for lab in ("xfwd1", "xfwd3", "xfwd5"):
            def ic(x):
                s = x.groupby("day").apply(lambda g: g[c].rank().corr(g[lab].rank()))
                return s.mean(), s.mean() / (s.std(ddof=1) / np.sqrt(len(s)))
            a, _ = ic(dev[[c, lab, "day"]].dropna())
            b, t = ic(oos[[c, lab, "day"]].dropna())
            cells.append(f"{a:+.3f}/{b:+.3f}({t:+.1f})")
        print(f"  {c:14s} " + " ".join(f"{x:>20s}" for x in cells))


if __name__ == "__main__":
    main()
