#!/usr/bin/env python3
"""Shift the rolling model score by one trading day (PIT).

The model is fitted on day T's close data, so its score can only be used from
T+1 onward. The platform's model_scores_pit.parquet is already shifted; the
rolling file is raw and must be shifted before it feeds the daily score.
"""
from __future__ import annotations

import argparse

import pandas as pd


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="/data/l2_study/rolling")
    ap.add_argument("--years", default="2025,2026")
    args = ap.parse_args()
    for y in args.years.split(","):
        src = f"{args.dir}/m_score_{y}.parquet"
        dst = f"{args.dir}/m_score_{y}_pit.parquet"
        d = pd.read_parquet(src).drop(columns=["fwd5"], errors="ignore")
        days = sorted(d.day.unique())
        nxt = {days[i]: days[i + 1] for i in range(len(days) - 1)}
        d["day"] = d.day.map(nxt)
        d = d.dropna(subset=["day"])
        d.to_parquet(dst, index=False)
        print(f"[out] {dst} rows={len(d)} days={d.day.nunique()} "
              f"{d.day.min()}~{d.day.max()}")
        # sanity: score dispersion should stay uniform
        q = d.groupby("day").m_score.describe()[["mean", "std"]].mean()
        print(f"      per-day mean={q['mean']:.4f} std={q['std']:.4f}")


if __name__ == "__main__":
    main()
