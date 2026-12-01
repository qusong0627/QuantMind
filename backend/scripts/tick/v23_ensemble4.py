#!/usr/bin/env python3
"""Combine four models into one cross-sectional score and take the top 200.

Each model emits a per-day percentile (0-1) from its own PIT-shifted score file.
The combined score is the mean of the available models (a name appears once by
construction, so there is no duplication). A name is kept only if it is scored
by at least MIN_MODELS of them.

Outputs
  m_score_{year}_ens4_pit.parquet   day, symbol, m_score   (already PIT-shifted)
  a report of pairwise top-200 overlap, so the "do the models agree" question
  is answered with numbers rather than assumed.
"""
from __future__ import annotations

import argparse
import os

import pandas as pd

ROLL = "/data/l2_study/rolling"
MODELS = {"lgb": "", "xgb": "xgb", "cat": "cat", "tft": "tft"}
MIN_MODELS = 3


def load(year: str) -> dict[str, pd.DataFrame]:
    out = {}
    for name, tag in MODELS.items():
        p = f"{ROLL}/m_score_{year}_{tag}_pit.parquet" if tag else f"{ROLL}/m_score_{year}_pit.parquet"
        if os.path.exists(p):
            d = pd.read_parquet(p)[["day", "symbol", "m_score"]]
            out[name] = d.rename(columns={"m_score": name})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", default="2025")
    ap.add_argument("--topn", type=int, default=200)
    args = ap.parse_args()
    parts = load(args.year)
    print(f"[models] {list(parts)}", flush=True)

    m = None
    for name, d in parts.items():
        m = d if m is None else m.merge(d, on=["day", "symbol"], how="outer")
    cols = [c for c in parts]
    m["n_models"] = m[cols].notna().sum(axis=1)
    m["m_score"] = m[cols].mean(axis=1, skipna=True)
    keep = m[m.n_models >= MIN_MODELS].copy()
    print(f"[coverage] rows={len(m)} kept(>= {MIN_MODELS} models)={len(keep)} "
          f"({len(keep)/len(m):.1%})", flush=True)
    keep[["day", "symbol", "m_score"]].to_parquet(
        f"{ROLL}/m_score_{args.year}_ens4_pit.parquet", index=False)

    # pairwise top-N overlap
    tops = {}
    for c in cols:
        t = keep.dropna(subset=[c]).copy()
        t["rk"] = t.groupby("day")[c].rank(ascending=False, method="first")
        tops[c] = t[t.rk <= args.topn].groupby("day").symbol.apply(set)
    print(f"\n[前 {args.topn} 名两两重合（中位）]")
    names = list(tops)
    for i in range(len(names)):
        row = []
        for j in range(len(names)):
            if i == j:
                row.append("  — ")
                continue
            a, b = tops[names[i]], tops[names[j]]
            common = [d for d in a.index if d in b.index]
            ov = [len(a[d] & b[d]) / max(1, len(a[d] | b[d])) for d in common]
            row.append(f"{sum(ov)/len(ov):.2f}" if ov else "  - ")
        print(f"  {names[i]:5s} " + " ".join(row))

    # how many names a consensus top-200 pulls from each single model's top-200
    keep["rk"] = keep.groupby("day").m_score.rank(ascending=False, method="first")
    cons = keep[keep.rk <= args.topn].groupby("day").symbol.apply(set)
    print(f"\n[综合前 {args.topn} 与各模型前 {args.topn} 的重合]")
    for c in cols:
        a, b = tops[c], cons
        common = [d for d in a.index if d in b.index]
        ov = [len(a[d] & b[d]) / max(1, len(a[d] | b[d])) for d in common]
        print(f"  {c:5s} {sum(ov)/len(ov):.2f}" if ov else f"  {c}: -")


if __name__ == "__main__":
    main()
