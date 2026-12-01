#!/usr/bin/env python3
"""Pre-market watch list: full market -> Top 500 daily scores.

This daily score is a HEURISTIC placeholder (short-term reversal + low 500-day
position + volume expansion + low volatility), not a validated model. The
validated part of the system is the intraday score. Everything is computed
from the previous session's close (PIT).

Output: per day, the ranked Top 500 symbols with their daily features.
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from v2_background500 import build_cache  # noqa: E402

FEATS = [("ret5d", -1), ("pos500", -1), ("vol_ratio", 1), ("std50", -1), ("dist_ma20", 1)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20261008")
    ap.add_argument("--end", default="20261021")
    ap.add_argument("--top", type=int, default=500)
    ap.add_argument("--min-amt", type=float, default=3000.0)  # 10k yuan
    ap.add_argument("--st", default="/data/quantdb/2_base_sector/st_pit/st_pit.parquet")
    ap.add_argument("--out", default="/out/panel_2026/watchlist.parquet")
    args = ap.parse_args()

    cache = build_cache(start="20230101", end=args.end, keep_days=None)
    cache = cache.sort_values(["symbol", "day"], kind="mergesort")
    g = cache.groupby("symbol", sort=False)
    for c in ["ret5d", "pos500", "vol_ratio", "std50", "dist_ma20", "amt50"]:
        cache[f"p_{c}"] = g[c].shift(1)
    cache = cache[cache.day.between(args.start, args.end)]
    print(f"[cache] rows={len(cache)} days={cache.day.nunique()}", flush=True)
    cache = cache.dropna(subset=["p_pos500", "p_std50", "p_ret5d"])
    cache = cache[cache.p_amt50 >= args.min_amt]
    if args.st and os.path.exists(args.st):
        st = pd.read_parquet(args.st)
        st["day"] = st.time.astype(int).astype(str)
        st = st[st.is_st.astype(bool)][["day", "symbol"]]
        st["symbol"] = st.symbol.str.upper()
        cache["symbol_u"] = cache.symbol.str.upper()
        before = len(cache)
        cache = cache.merge(st.assign(st=1), left_on=["day", "symbol_u"],
                            right_on=["day", "symbol"], how="left",
                            suffixes=("", "_st"))
        cache = cache[cache.st.isna()]
        print(f"[st] excluded {before - len(cache)} rows", flush=True)

    out = []
    for d, gd in cache.groupby("day", sort=False):
        if len(gd) < 300:
            continue
        r = pd.DataFrame({"symbol": gd.symbol.values})
        r["day"] = d
        for c, sgn in FEATS:
            r[c] = sgn * gd[f"p_{c}"].rank(pct=True).values
        r["score"] = r[[c for c, _ in FEATS]].mean(axis=1)
        r = r.sort_values("score", ascending=False).head(args.top).reset_index(drop=True)
        r["rank"] = np.arange(len(r))
        out.append(r[["day", "symbol", "rank", "score"]])
    w = pd.concat(out, ignore_index=True)
    w.to_parquet(args.out, index=False)
    print(f"[watchlist] days={w.day.nunique()} rows={len(w)} "
          f"per-day={w.groupby('day').size().describe()[['min','50%','max']].to_dict()} "
          f"-> {args.out}", flush=True)


if __name__ == "__main__":
    main()
