#!/usr/bin/env python3
"""Phase D input — build the trials matrix from the rank-transformed screen.

Each candidate becomes a daily long-short series (top 20% minus bottom 20% of
the cross-sectional rank, forward h-day return). The audit script then computes
PBO / DSR / HAC on this matrix.

Only Dev + Val (through 2025-12-31) are included — 2026 stays sealed.
"""
from __future__ import annotations

import argparse
import glob

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

LAB = "/data/l2_study/factor_lab"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=int, default=20)
    ap.add_argument("--top", type=int, default=100)
    ap.add_argument("--screen", default=f"{LAB}/screen_rk.csv")
    args = ap.parse_args()
    sc = pd.read_csv(args.screen)
    sc = sc[(sc.h == args.h) & (sc.pass_gate)].copy()
    sc["abs"] = sc.ic_dev.abs()
    sc = sc.sort_values("abs", ascending=False).head(args.top)
    print(f"[candidates] {len(sc)} at h={args.h}")

    want = ["day", "symbol", f"fwd{args.h}"] + sc.factor.tolist()
    frames = []
    for f in sorted(glob.glob(f"{LAB}/factors_*.parquet")):
        have = set(pq.read_schema(f).names)
        frames.append(pd.read_parquet(f, columns=[c for c in want if c in have]))
    F = pd.concat(frames, ignore_index=True)
    F = F[F.day <= "20251231"]
    print(f"[data] rows={len(F)}")

    out = {}
    for _, r in sc.iterrows():
        b = F[r.factor].astype(float)
        z = b.groupby(F.day.to_numpy()).rank(pct=True)
        q = pd.DataFrame({"d": F.day, "z": z, "l": F[f"fwd{args.h}"]}).dropna()
        q["rk"] = q.groupby("d").z.rank(pct=True)
        top = q[q.rk >= 0.8].groupby("d").l.mean()
        bot = q[q.rk <= 0.2].groupby("d").l.mean()
        out[f"{r.factor}_h{args.h}"] = (top - bot).dropna()
    T = pd.DataFrame(out)
    T.index.name = "date"
    T = T.reset_index()
    T["date"] = T.date.str.replace(r"^(\d{4})(\d{2})(\d{2})$", r"\1-\2-\3", regex=True)
    p = f"{LAB}/trials_h{args.h}.csv"
    T.to_csv(p, index=False)
    print(f"[out] {p} shape={T.shape} span={T.date.min()}~{T.date.max()}")
    print(f"       mean daily LS: "
          f"{T.drop(columns=['date']).mean().mean()*1e4:+.2f} bp")


if __name__ == "__main__":
    main()
