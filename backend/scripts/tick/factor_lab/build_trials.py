#!/usr/bin/env python3
"""Phase D input — turn candidate factors into a trials matrix for the audit.

The audit script wants one column per "strategy" giving its per-period return.
Here each candidate factor becomes a daily long-short series:
    Q5 (top 20% by factor) minus Q1 (bottom 20%), equal weight, forward h-day
    return (close-to-close, the standard factor-evaluation convention).

Output: /data/l2_study/factor_lab/trials_h{h}.csv  (date + one column per factor)
"""
from __future__ import annotations

import argparse
import glob

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

LAB = "/data/l2_study/factor_lab"


def load_cols(cols, h):
    keep = ["day", "symbol"] + list(dict.fromkeys(cols)) + [f"fwd{h}"]
    frames = []
    for f in sorted(glob.glob(f"{LAB}/factors_*.parquet")):
        have = set(pq.read_schema(f).names)
        frames.append(pd.read_parquet(f, columns=[c for c in keep if c in have]))
    return pd.concat(frames, ignore_index=True)


def transform(raw, symbol, day, kind):
    if kind == "rk":
        return raw.groupby(day.to_numpy()).rank(pct=True)
    w = 20 if kind == "z20" else 60
    g = raw.groupby(symbol.to_numpy())
    m = g.transform(lambda x: x.rolling(w, min_periods=w).mean())
    s = g.transform(lambda x: x.rolling(w, min_periods=w).std())
    return (raw - m) / s.replace(0, np.nan)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=int, default=20)
    ap.add_argument("--top", type=int, default=120)
    ap.add_argument("--screen", default=f"{LAB}/screen.csv")
    args = ap.parse_args()
    sc = pd.read_csv(args.screen)
    sc = sc[(sc.h == args.h)].copy()
    sc = sc[(sc.rho_price.abs() < 0.7)
            & (np.sign(sc.ic_dev) == np.sign(sc.ic_val))
            & (sc.ic_val.abs() >= 0.008)]
    sc["key"] = sc.factor + "|" + sc.transform
    sc = sc.drop_duplicates("key").sort_values("ic_dev", key=sc.ic_dev.abs,
                                               ascending=False).head(args.top)
    print(f"[candidates] {len(sc)}")

    F = load_cols(sc.factor.tolist(), args.h)
    F = F[F.day <= "20251231"]          # dev + val only, 2026 stays sealed
    out = {}
    for _, r in sc.iterrows():
        z = transform(F[r.factor].astype(float), F.symbol, F.day, r.transform)
        q = pd.DataFrame({"d": F.day, "z": z, "l": F[f"fwd{args.h}"]}).dropna()
        q["rk"] = q.groupby("d").z.rank(pct=True)
        top = q[q.rk >= 0.8].groupby("d").l.mean()
        bot = q[q.rk <= 0.2].groupby("d").l.mean()
        out[r.key] = (top - bot).dropna()
        print(f"  {r.key:28s} ic_dev={r.ic_dev:+.4f} ic_val={r.ic_val:+.4f} "
              f"days={len(out[r.key])}", flush=True)
    T = pd.DataFrame(out)
    T.index.name = "date"
    T = T.reset_index()
    T["date"] = T.date.str.replace(r"^(\d{4})(\d{2})(\d{2})$", r"\1-\2-\3", regex=True)
    p = f"{LAB}/trials_h{args.h}.csv"
    T.to_csv(p, index=False)
    print(f"[out] {p} shape={T.shape}")


if __name__ == "__main__":
    main()
