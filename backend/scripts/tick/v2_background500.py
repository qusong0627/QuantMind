#!/usr/bin/env python3
"""500-bar daily background cache + intraday interaction test.

Contract: intraday rows on day d join the row of day d-1 (the previous
session's close). Nothing from day d's own daily bar is used.

Cache (in memory, pickled for reuse): per (day, symbol) the 500-bar structure
computed through that day's close -- MAs, 500-day high/low position, 50/250-day
volatility and amount, momentum, volume ratio.

The test: does the same intraday Top5 behave differently at different 500-bar
positions (bottom rebound vs uptrend pullback vs high-level weakening)?
"""
from __future__ import annotations

import argparse
import glob
import os
import pickle

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
CACHE = "/out/daily_cache_500.pkl"
MAS = (5, 10, 20, 50, 100, 200, 250)


def build_cache(start="20150101", end="20251231", keep_days=None):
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
    for n in MAS:
        p[f"ma{n}"] = g["close"].transform(lambda x, n=n: x.rolling(n, min_periods=n).mean())
    for n in (20, 50):
        p[f"hi{n}"] = g["high"].transform(lambda x, n=n: x.rolling(n, min_periods=n).max())
        p[f"lo{n}"] = g["low"].transform(lambda x, n=n: x.rolling(n, min_periods=n).min())
    p["hi500"] = g["high"].transform(lambda x: x.rolling(500, min_periods=250).max())
    p["lo500"] = g["low"].transform(lambda x: x.rolling(500, min_periods=250).min())
    p["pos500"] = (p.close - p.lo500) / (p.hi500 - p.lo500).replace(0, np.nan)
    p["std50"] = g["close"].transform(lambda x: x.pct_change().rolling(50, min_periods=50).std())
    p["std250"] = g["close"].transform(lambda x: x.pct_change().rolling(250, min_periods=120).std())
    p["amt50"] = g["amount"].transform(lambda x: x.rolling(50, min_periods=50).mean())
    p["amt250"] = g["amount"].transform(lambda x: x.rolling(250, min_periods=120).mean())
    p["vol5"] = g["volume"].transform(lambda x: x.rolling(5, min_periods=5).mean())
    p["vol50"] = g["volume"].transform(lambda x: x.rolling(50, min_periods=50).mean())
    p["vol_ratio"] = p.vol5 / p.vol50.replace(0, np.nan)
    for k in (5, 20, 60, 120):
        p[f"ret{k}d"] = g["close"].pct_change(k)
    for n in MAS:
        p[f"dist_ma{n}"] = p.close / p[f"ma{n}"] - 1
    keep = (["day", "symbol", "close", "high", "low", "pos500", "hi500", "lo500",
             "hi20", "lo20", "hi50", "lo50", "std50", "std250",
             "amt50", "amt250", "vol_ratio", "ret5d", "ret20d", "ret60d", "ret120d"]
            + [f"ma{n}" for n in MAS] + [f"dist_ma{n}" for n in MAS])
    p = p[keep]
    if keep_days:
        p = p[p.day.isin(keep_days)]
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", default="/out/panel_v2/watch_events.parquet")
    ap.add_argument("--cache", default=CACHE)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--out", default="/out/panel_v2/events_bg500.parquet")
    args = ap.parse_args()

    ev0 = pd.read_parquet(args.events, columns=["day"])
    cal0 = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal0 = sorted(str(x) for x in cal0[cal0.IsTradingDay == 1].TradingDate.tolist())
    need = set()
    for d in sorted(ev0.day.unique()):
        try:
            need.add(cal0[cal0.index(d) - 1])
        except ValueError:
            pass
    if args.rebuild or not os.path.exists(args.cache):
        print(f"[cache] building 500-bar daily cache for {len(need)} days ...", flush=True)
        c = build_cache(keep_days=need)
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
        c = c.rename(columns={col: f"bg_{col}" for col in c.columns})
        bg.append(g[["symbol"]].join(c, on="symbol").drop(columns=["symbol"]))
    ev = pd.concat([ev, pd.concat(bg).sort_index()], axis=1)
    ev.to_parquet(args.out, index=False)
    print(f"[join] rows={len(ev)} bg_pos500={ev.bg_pos500.notna().mean():.1%} "
          f"bg_ma250={ev.bg_ma250.notna().mean():.1%} -> {args.out}")

    ev["day_ret"] = ev.mid / ev.bg_close - 1
    for k, lvl in (("20", "bg_hi20"), ("50", "bg_hi50"), ("500", "bg_hi500")):
        ev[f"brk_hi{k}"] = ev.mid > ev[lvl]
        ev[f"gap_hi{k}"] = ev.mid / ev[lvl] - 1
    for k, lvl in (("20", "bg_lo20"), ("50", "bg_lo50"), ("500", "bg_lo500")):
        ev[f"brk_lo{k}"] = ev.mid < ev[lvl]
        ev[f"gap_lo{k}"] = ev.mid / ev[lvl] - 1
    ev["brk_prev_hi"] = ev.mid > ev.bg_high
    ev["brk_prev_lo"] = ev.mid < ev.bg_low
    ev["pos_q"] = ev.groupby("day")["bg_pos500"].transform(
        lambda s: pd.qcut(s.rank(method="first"), 5, labels=False))
    print("\n[interaction] Top5 event outcome by 500-bar position quintile")
    print("  Q0 = near 500-day low, Q4 = near 500-day high")
    for per, g in (("2024", ev[ev.day < "20250101"]), ("2025", ev[ev.day >= "20250101"])):
        print(f"  -- {per}")
        for b in range(5):
            x = g[g.pos_q == b]
            if len(x) < 100:
                continue
            print(f"     Q{b} n={len(x):6d} x30={x.x_fwd30.mean():+.3%} "
                  f"up={x.up30.mean():.4f} mae={x.mae30.mean():+.3%} "
                  f"nd={x.next_sell_ret_net.mean():+.3%}")

    print("\n[breakout states] Top5 event outcome by intraday level state")
    for key in ("brk_prev_hi", "brk_hi20", "brk_hi50", "brk_hi500",
                "brk_prev_lo", "brk_lo20", "brk_lo500"):
        for per, g in (("2024", ev[ev.day < "20250101"]), ("2025", ev[ev.day >= "20250101"])):
            cells = []
            for k, x in g.groupby(key):
                if len(x) < 50:
                    continue
                cells.append(f"{'yes' if k else 'no '}: n={len(x):5d} "
                             f"x30={x.x_fwd30.mean():+.3%} up={x.up30.mean():.3f} "
                             f"mae={x.mae30.mean():+.3%}")
            if cells:
                print(f"  {key:12s} {per}: " + " | ".join(cells))
    print("\n[day return] Top5 event outcome by intraday move vs previous close")
    ev["dr_q"] = ev.groupby("day")["day_ret"].transform(
        lambda s: pd.qcut(s.rank(method="first"), 5, labels=False))
    for per, g in (("2024", ev[ev.day < "20250101"]), ("2025", ev[ev.day >= "20250101"])):
        cells = []
        for b in range(5):
            x = g[g.dr_q == b]
            if len(x) < 50:
                continue
            cells.append(f"Q{b} n={len(x):5d} x30={x.x_fwd30.mean():+.3%} up={x.up30.mean():.3f}")
        print(f"  {per}: " + " | ".join(cells))

    print("\n[interaction] above/below MA20 and MA60")
    for key in ("bg_dist_ma20", "bg_dist_ma50"):
        ev[f"above_{key}"] = ev[key] > 0
        for per, g in (("2024", ev[ev.day < "20250101"]), ("2025", ev[ev.day >= "20250101"])):
            cells = []
            for k, x in g.groupby(f"above_{key}"):
                cells.append(f"{'above' if k else 'below'}: n={len(x)} "
                             f"x30={x.x_fwd30.mean():+.3%} up={x.up30.mean():.3f} "
                             f"mae={x.mae30.mean():+.3%}")
            print(f"  {key} {per}: " + " | ".join(cells))


if __name__ == "__main__":
    main()
