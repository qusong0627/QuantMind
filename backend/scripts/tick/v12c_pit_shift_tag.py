#!/usr/bin/env python3
"""PIT-shift a model score file by one trading session.

The score is fitted on day T's close, so it can only be acted on at T+1.
Works for any tag:  --tag xgb  reads m_score_{year}_xgb.parquet
                    (default)  reads m_score_{year}.parquet
"""
from __future__ import annotations

import argparse
import glob
import os

import pandas as pd

ROLL = "/data/l2_study/rolling"


def calendar() -> list[str]:
    days = set()
    for pat in ("/data/l2_study/panel_v2/date=*.parquet",
                "/data/l2_study/panel_2026/date=*.parquet",
                "/data/l2_study/panel_202601/date=*.parquet",
                "/data/l2_study/panel_202602/date=*.parquet",
                "/data/l2_study/panel_202603/date=*.parquet",
                "/data/l2_study/panel_202605/date=*.parquet",
                "/data/l2_study/panel_202607/date=*.parquet",
                "/data/l2_study/panel_202609/date=*.parquet",
                "/data/l2_study/panel_202609b/date=*.parquet",
                "/data/l2_study/panel_202611/date=*.parquet"):
        for f in glob.glob(pat):
            days.add(os.path.basename(f)[5:13])
    return sorted(days)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", default="2025,2026")
    ap.add_argument("--tag", default="")
    args = ap.parse_args()
    cal = calendar()
    nxt = {cal[i]: cal[i + 1] for i in range(len(cal) - 1)}
    for y in args.years.split(","):
        src = f"{ROLL}/m_score_{y}_{args.tag}.parquet" if args.tag else f"{ROLL}/m_score_{y}.parquet"
        dst = f"{ROLL}/m_score_{y}_{args.tag or 'x'}_pit.parquet"
        d = pd.read_parquet(src).drop(columns=["fwd5"], errors="ignore")
        d["day"] = d.day.map(nxt)
        d = d.dropna(subset=["day"])
        d.to_parquet(dst, index=False)
        print(f"[out] {dst} rows={len(d)} days={d.day.nunique()} "
              f"{d.day.min()}~{d.day.max()}")


if __name__ == "__main__":
    main()
