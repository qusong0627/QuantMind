#!/usr/bin/env python3
"""50-bar daily background cache + intraday interaction test.

The cache holds, per (trading day, symbol), the 50-bar structure computed
through that day's close. Intraday rows on day d must join the row of d-1
(the previous session) -- that is the "no look-ahead" contract.

Features: MA5/10/20/50, 50-day high/low position, distance to the MAs,
50-day volatility, 50-day average amount, 5/20-day momentum, volume ratio.

The test asks one question: does the same intraday score behave differently
at different 50-bar positions (bottom rebound vs uptrend pullback vs high-level
weakening)?
"""
from __future__ import annotations

import argparse
import glob
import os
import pickle

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
CACHE = "/out/daily_cache_50.pkl"


def build_cache(start="20150101", end="20251231"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        f = p + "/data.parquet"
        if not os.path.exists(f):
            continue
        x = pd.read_parquet(f, columns=["symbol", "close", "high", "low", "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True).sort_values(["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    for n in (5, 10, 20, 50):
        p[f"ma{n}"] = g["close"].transform(lambda x, n=n: x.rolling(n, min_periods=n).mean())
    p["hi50"] = g["high"].transform(lambda x: x.rolling(50, min_periods=50).max())
    p["lo50"] = g["low"].transform(lambda x: x.rolling(50, min_periods=50).min())
    p["std50"] = g["close"].transform(
        lambda x: x.pct_change().rolling(50, min_periods=50).std())
    p["amt50"] = g["amount"].transform(lambda x: x.rolling(50, min_periods=50).mean())
    p["vol5"] = g["volume"].transform(lambda x: x.rolling(5, min_periods=5).mean())
    p["vol50"] = g["volume"].transform(lambda x: x.rolling(50, min_periods=50).mean())
    p["ret5d"] = g["close"].pct_change(5)
    p["ret20d"] = g["close"].pct_change(20)
    p["pos50"] = (p.close - p.lo50) / (p.hi50 - p.lo50).replace(0, np.nan)
    for n in (5, 10, 20, 50):
        p[f"dist_ma{n}"] = p.close / p[f"ma{n}"] - 1
    p["vol_ratio"] = p.vol5 / p.vol50.replace(0, np.nan)
    keep = (["day", "symbol", "close", "pos50", "std50", "amt50", "ret5d", "ret20d",
             "vol_ratio", "hi50", "lo50"]
            + [f"ma{n}" for n in (5, 10, 20, 50)]
            + [f"dist_ma{n}" for n in (5, 10, 20, 50)])
    return p[keep]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", default="/out/panel_v2/watch_events.parquet")
    ap.add_argument("--cache", default=CACHE)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--out", default="/out/panel_v2/events_bg50.parquet")
    args = ap.parse_args()

    if args.rebuild or not os.path.exists(args.cache):
        print("[cache] building 50-bar daily cache ...", flush=True)
        c = build_cache()
        # in-memory dict cache: day -> DataFrame indexed by symbol
        cache = {d: g.set_index("symbol").drop(columns=["day"])
                 for d, g in c.groupby("day", sort=False)}
        with open(args.cache, "wb") as f:
            pickle.dump(cache, f)
        print(f"[cache] days={len(cache)} rows={len(c)} -> {args.cache}", flush=True)
    else:
        with open(args.cache, "rb") as f:
            cache = pickle.load(f)
        print(f"[cache] loaded days={len(cache)}", flush=True)

    ev = pd.read_parquet(args.events)
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    prev = {}
    for d in sorted(ev.day.unique()):
        try:
            prev[d] = cal[cal.index(d) - 1]
        except ValueError:
            continue
    ev = ev[ev.day.isin(prev)].copy()
    ev["prev_day"] = ev.day.map(prev)

    cols = list(next(iter(cache.values())).columns)
    bg = []
    for d, g in ev.groupby("prev_day", sort=False):
        c = cache.get(d)
        if c is None:
            bg.append(pd.DataFrame(index=g.index, columns=cols))
            continue
        bg.append(g[["symbol"]].join(c, on="symbol"))
    bg = pd.concat(bg).sort_index()
    ev = pd.concat([ev, bg], axis=1)
    ev.to_parquet(args.out, index=False)
    print(f"[join] rows={len(ev)} with pos50={ev.pos50.notna().mean():.1%} -> {args.out}")

    q = ev.groupby("day")["pos50"].transform(
        lambda s: pd.qcut(s.rank(method="first"), 5, labels=False))
    ev["pos_q"] = q
    print("\n[interaction] Top5 event outcome by 50-bar position quintile")
    print("  (Q0 = near 50-day low, Q4 = near 50-day high)")
    for per, g in (("2024", ev[ev.day < "20250101"]), ("2025", ev[ev.day >= "20250101"])):
        print(f"  -- {per}")
        for b in range(5):
            x = g[g.pos_q == b]
            print(f"     Q{b} n={len(x):6d} x30={x.x_fwd30.mean():+.3%} "
                  f"up={x.up30.mean():.4f} mae={x.mae30.mean():+.3%} "
                  f"nd={x.next_sell_ret_net.mean():+.3%}")
    print("\n[interaction] by MA20 side")
    ev["above_ma20"] = ev.dist_ma20 > 0
    print(ev.groupby(["day", "above_ma20"]).size().reset_index().groupby("above_ma20").size().to_string())
    for per, g in (("2024", ev[ev.day < "20250101"]), ("2025", ev[ev.day >= "20250101"])):
        print(f"  {per}: " + " | ".join(
            f"{k}: n={len(x)} x30={x.x_fwd30.mean():+.3%} up={x.up30.mean():.3f}"
            for k, x in g.groupby("above_ma20")))


if __name__ == "__main__":
    main()
