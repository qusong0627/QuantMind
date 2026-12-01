#!/usr/bin/env python3
"""Model experiment: does the label matter more than the features?

Same daily feature set, three labels:
    raw    forward 3-day return
    excess forward 3-day return minus the cross-sectional mean
    rank   cross-sectional percentile of the forward 3-day return

Train 2018-2023, validate 2024, test 2025-2026. Report per-day rank IC.
"""
from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
FEATS = ["ret1", "ret5", "ret20", "ret60", "ret120", "ma5_gap", "ma20_gap",
         "ma60_gap", "std20", "std60", "log_amt20", "pos500", "hi20_gap",
         "lo20_gap", "upvol20", "bigdown20"]


def load(start="20180101", end="20261110"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "high", "low", "close", "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    return p.sort_values(["symbol", "day"], kind="mergesort")


def features(p):
    g = p.groupby("symbol", sort=False)
    p["ret1"] = g["close"].pct_change()
    for n in (5, 20, 60, 120):
        p[f"ret{n}"] = g["close"].pct_change(n)
    for n in (5, 20, 60):
        ma = g["close"].transform(lambda x, n=n: x.rolling(n, min_periods=n).mean())
        p[f"ma{n}_gap"] = p.close / ma - 1
    p["std20"] = g["ret1"].transform(lambda x: x.rolling(20, min_periods=20).std())
    p["std60"] = g["ret1"].transform(lambda x: x.rolling(60, min_periods=60).std())
    p["log_amt20"] = np.log1p(g["amount"].transform(
        lambda x: x.rolling(20, min_periods=20).mean()))
    p["hi500"] = g["high"].transform(lambda x: x.rolling(500, min_periods=250).max())
    p["lo500"] = g["low"].transform(lambda x: x.rolling(500, min_periods=250).min())
    p["pos500"] = (p.close - p.lo500) / (p.hi500 - p.lo500).replace(0, np.nan)
    p["hi20"] = g["high"].transform(lambda x: x.rolling(20, min_periods=20).max())
    p["lo20"] = g["low"].transform(lambda x: x.rolling(20, min_periods=20).min())
    p["hi20_gap"] = p.close / p.hi20 - 1
    p["lo20_gap"] = p.close / p.lo20 - 1
    upv = (p.volume.where(p.ret1 > 0, 0.0)).groupby(p.symbol).transform(
        lambda x: x.rolling(20, min_periods=20).sum())
    totv = g["volume"].transform(lambda x: x.rolling(20, min_periods=20).sum())
    p["upvol20"] = upv / totv.replace(0, np.nan)
    p["bigdown20"] = (p.ret1 < -0.03).astype(float).groupby(p.symbol).transform(
        lambda x: x.rolling(20, min_periods=20).sum())
    return p


def build_labels(p):
    g = p.groupby("symbol", sort=False)
    p["fwd3"] = g["close"].shift(-3) / p.close - 1
    p["xfwd3"] = p.fwd3 - p.groupby("day").fwd3.transform("mean")
    p["rank3"] = p.groupby("day").fwd3.transform(lambda x: x.rank(pct=True))
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-end", default="20231231")
    ap.add_argument("--valid-end", default="20241231")
    ap.add_argument("--out", default="/out/model_exp.parquet")
    args = ap.parse_args()
    p = load()
    p = features(p)
    p = build_labels(p)
    p = p.dropna(subset=FEATS + ["fwd3"])
    print(f"[data] rows={len(p)} days={p.day.nunique()} symbols={p.symbol.nunique()}", flush=True)

    import lightgbm as lgb
    params = dict(objective="regression", metric="l2", learning_rate=0.05,
                  num_leaves=63, min_data_in_leaf=500, feature_fraction=0.8,
                  bagging_fraction=0.8, bagging_freq=1, num_threads=16,
                  verbosity=-1)
    splits = {
        "train": p.day <= args.train_end,
        "valid": (p.day > args.train_end) & (p.day <= args.valid_end),
        "test": p.day > args.valid_end,
    }
    out = []
    for lab in ("fwd3", "xfwd3", "rank3"):
        dtr = lgb.Dataset(p.loc[splits["train"], FEATS], label=p.loc[splits["train"], lab])
        dva = lgb.Dataset(p.loc[splits["valid"], FEATS], label=p.loc[splits["valid"], lab])
        m = lgb.train(params, dtr, num_boost_round=800, valid_sets=[dva],
                      callbacks=[lgb.early_stopping(60, verbose=False)])
        for split in ("valid", "test"):
            cols = ["day", "symbol", "fwd3"] + ([] if lab == "fwd3" else [lab])
            q = p.loc[splits[split], cols].copy()
            q["pred"] = m.predict(p.loc[splits[split], FEATS])
            ic = q.groupby("day").apply(lambda g: g.pred.rank().corr(g[lab].rank()))
            # also IC vs the raw forward return, which is what trading cares about
            ic3 = q.groupby("day").apply(lambda g: g.pred.rank().corr(g.fwd3.rank()))
            if lab == "rank3" and split == "test":
                q[["day", "symbol", "pred"]].to_parquet("/out/pred_rank3.parquet", index=False)
            out.append({"label": lab, "split": split, "n": len(q),
                        "ic_own": ic.mean(), "ic_fwd3": ic3.mean(),
                        "t_fwd3": ic3.mean() / (ic3.std(ddof=1) / np.sqrt(len(ic3)))})
            print(f"  {lab:6s} {split:5s} n={len(q):8d} IC(own)={ic.mean():+.4f} "
                  f"IC(fwd3)={ic3.mean():+.4f} t={out[-1]['t_fwd3']:+.1f}", flush=True)
    pd.DataFrame(out).to_parquet(args.out, index=False)


if __name__ == "__main__":
    main()
