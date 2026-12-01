#!/usr/bin/env python3
"""Layer 1c analysis: does the first hour tell you the rest of the day?

Input : intraday_sentiment.parquet from v8_intraday_sentiment_extract.py
Reads : brd_*  share of names above the 09:25 auction price at the cutoff
        main_* net large+xlarge buy / amount up to the cutoff
        nb_*   net active buy / amount up to the cutoff
        ew_*   equal-weight return from the auction to the cutoff
        disp_* cross-sectional dispersion at the cutoff
Target: rest_* equal-weight return from the cutoff to that day's close

Deliverables:
  1. rank IC by year (is there any stable ordering power?)
  2. quintile table (2024 / 2025 / 2026)
  3. a concrete gate table: for each breadth threshold, the mean and the
     P(rest < -1%) of the remaining session
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

CUTS = ("1000", "1030", "1130")
FEATS = ("brd", "main", "nb", "ew", "disp", "amt")


def ic_table(d, cut):
    tgt = f"rest_{cut}"
    print(f"\n[rank IC] {cut} 时点信号 → 当日剩余时段收益")
    print(f"  {'feature':12s} " + " ".join(f"{y:>7d}" for y in range(2017, 2027)))
    for f in FEATS:
        col = f"{f}_{cut}"
        if col not in d:
            continue
        vals = {}
        for yr in range(2017, 2027):
            s = d[d.day.str[:4] == str(yr)][[col, tgt]].dropna()
            if len(s) < 60:
                continue
            vals[yr] = s[col].rank().corr(s[tgt].rank())
        print(f"  {col:12s} " + " ".join(
            f"{vals.get(y, float('nan')):+7.3f}" for y in range(2017, 2027)))


def quintiles(d, cut, feat, years=(2024, 2025, 2026)):
    col, tgt = f"{feat}_{cut}", f"rest_{cut}"
    if col not in d:
        return
    print(f"\n[五分位] {col} → {tgt}")
    for yr in years:
        s = d[d.day.str[:4] == str(yr)].dropna(subset=[col, tgt]).copy()
        if len(s) < 60:
            continue
        s["q"] = pd.qcut(s[col].rank(method="first"), 5, labels=False)
        g = s.groupby("q").agg(n=(tgt, "size"), mean=(tgt, "mean"),
                               down1=(tgt, lambda z: (z < -0.01).mean()),
                               up1=(tgt, lambda z: (z > 0.01).mean()))
        print(f"  --- {yr} ---")
        print(g.round(4).to_string())


def gate(d, cut="1030"):
    col, tgt = f"brd_{cut}", f"rest_{cut}"
    print(f"\n[闸门] {col} 阈值 → 剩余时段（低于阈值视为\"不做/减仓\"）")
    for yr in (2024, 2025, 2026):
        s = d[d.day.str[:4] == str(yr)].dropna(subset=[col, tgt])
        if len(s) < 60:
            continue
        print(f"  --- {yr} (n={len(s)}) ---")
        rows = []
        for thr in (0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60):
            lo = s[s[col] <= thr]
            hi = s[s[col] > thr]
            if len(lo) < 10 or len(hi) < 10:
                continue
            rows.append({"阈值": thr, "低于n": len(lo), "低于均值": lo[tgt].mean(),
                         "低于跌1%": (lo[tgt] < -0.01).mean(),
                         "高于n": len(hi), "高于均值": hi[tgt].mean(),
                         "高于跌1%": (hi[tgt] < -0.01).mean()})
        print(pd.DataFrame(rows).set_index("阈值").round(4).to_string())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default="/data/l2_study/intraday_sentiment.parquet")
    args = ap.parse_args()
    d = pd.read_parquet(args.path).sort_values("day").reset_index(drop=True)
    print(f"[data] rows={len(d)} {d.day.min()} ~ {d.day.max()}")
    print("分年天数:")
    print(d.day.str[:4].value_counts().sort_index().to_string())
    for cut in CUTS:
        if f"brd_{cut}" in d:
            ic_table(d, cut)
    for cut in ("1000", "1030"):
        for f in ("brd", "main", "nb"):
            quintiles(d, cut, f)
    gate(d, "1000")
    gate(d, "1030")

    print("\n[冗余] 各时点广度之间的相关（2017-2026）")
    cols = [f"brd_{c}" for c in CUTS if f"brd_{c}" in d]
    print(d[cols].corr().round(3).to_string())


if __name__ == "__main__":
    main()
