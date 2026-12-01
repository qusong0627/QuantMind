#!/usr/bin/env python3
"""Daily composite score -> Top 500 watch list.

Combines three blocks, all known at the previous close:
  daily structure : short-term reversal, 500-day low, volume expansion, low vol
  chip structure  : price vs main-force cost, value-area position, POC distance
  (auction is a same-morning input and is used intraday, not here)

Signs are set from the development window (2026 H1) and must be re-checked on
the holdout before this list is trusted. The output is the per-day Top N with
the component ranks, so the intraday system can re-rank inside it.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from v2_background500 import build_cache  # noqa: E402

COMPONENTS = [
    ("ret5d", -1), ("pos500", -1), ("vol_ratio", +1), ("std50", -1),
    ("price_vs_main_cost", -1), ("va_pos_60", -1), ("poc_dist_60", +1),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chip", default="/out/panel_2026/chip_features.parquet")
    ap.add_argument("--start", default="20260901")
    ap.add_argument("--end", default="20261021")
    ap.add_argument("--top", type=int, default=500)
    ap.add_argument("--min-amt", type=float, default=3000.0)
    ap.add_argument("--out", default="/out/panel_2026/watchlist_composite.parquet")
    args = ap.parse_args()

    chip = pd.read_parquet(args.chip)
    need = sorted(chip.day.unique())
    cache = build_cache(start="20230101", end=args.end, keep_days=None)
    cache = cache[cache.day.isin(need)]
    m = chip.merge(cache[["day", "symbol", "ret5d", "pos500", "vol_ratio",
                          "std50", "amt50"]], on=["day", "symbol"], how="left")
    m = m[m.amt50 >= args.min_amt]

    out = []
    for d, g in m.groupby("day", sort=False):
        if d < args.start or len(g) < 100:
            continue
        r = pd.DataFrame({"symbol": g.symbol.values})
        r["day"] = d
        for c, sgn in COMPONENTS:
            if c not in g.columns:
                continue
            r[c] = sgn * g[c].rank(pct=True).values
        cols = [c for c, _ in COMPONENTS if c in r.columns]
        r["score"] = r[cols].mean(axis=1)
        r = r.dropna(subset=["score"]).sort_values("score", ascending=False).head(args.top)
        r["rank"] = np.arange(len(r))
        out.append(r[["day", "symbol", "rank", "score"]])
    w = pd.concat(out, ignore_index=True)
    w.to_parquet(args.out, index=False)
    print(f"[watch] days={w.day.nunique()} rows={len(w)} "
          f"per_day={w.groupby('day').size().describe()[['min','50%','max']].to_dict()} -> {args.out}")


if __name__ == "__main__":
    main()
