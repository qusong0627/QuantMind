#!/usr/bin/env python3
"""Dip-conditional model: train only on down days (the system buys dips).

Sample : all (day, symbol) with the day's return <= -1.5%
Label  : cross-sectional percentile of the forward 3-day return within that day
Split  : train 2018-2023 / valid 2024 / test 2025-2026
Also evaluates the deployed model's rank_pct on the same dip sample for
comparison, so we can tell whether the new label actually helps the entry.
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
         "lo20_gap", "upvol20", "bigdown20", "day_ret"]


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
    p["day_ret"] = p.ret1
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-end", default="20231231")
    ap.add_argument("--valid-end", default="20241231")
    ap.add_argument("--dip", type=float, default=-0.015)
    ap.add_argument("--out", default="/out/model_dip.parquet")
    args = ap.parse_args()
    p = features(load())
    g = p.groupby("symbol", sort=False)
    p["fwd3"] = g["close"].shift(-3) / p.close - 1
    p = p.dropna(subset=FEATS + ["fwd3"])
    d = p[p.day_ret <= args.dip].copy()
    d["lab"] = d.groupby("day").fwd3.transform(lambda x: x.rank(pct=True))
    print(f"[dip data] rows={len(d)} days={d.day.nunique()} symbols={d.symbol.nunique()}", flush=True)

    import lightgbm as lgb
    params = dict(objective="regression", metric="l2", learning_rate=0.05,
                  num_leaves=63, min_data_in_leaf=200, feature_fraction=0.8,
                  bagging_fraction=0.8, bagging_freq=1, num_threads=16, verbosity=-1)
    tr = d.day <= args.train_end
    va = (d.day > args.train_end) & (d.day <= args.valid_end)
    te = d.day > args.valid_end
    m = lgb.train(params, lgb.Dataset(d.loc[tr, FEATS], label=d.loc[tr, "lab"]),
                  num_boost_round=800,
                  valid_sets=[lgb.Dataset(d.loc[va, FEATS], label=d.loc[va, "lab"])],
                  callbacks=[lgb.early_stopping(60, verbose=False)])

    # deployed model score on the same dip sample
    ms = pd.read_parquet("/out/model_scores_pit.parquet")
    d2 = d.merge(ms, on=["day", "symbol"], how="left")

    for split, mask in (("valid", va), ("test", te)):
        q = d.loc[mask, ["day", "symbol", "fwd3"]].copy()
        q["pred"] = m.predict(d.loc[mask, FEATS])
        def _ic(df, a, b):
            r = df.groupby("day").apply(lambda x: x[a].rank().corr(x[b].rank()))
            if isinstance(r, pd.DataFrame):
                r = r.iloc[:, 0]
            return r.dropna()
        icn = _ic(q, "pred", "fwd3")
        q2 = (d2[d2.day > args.valid_end] if split == "test"
              else d2[(d2.day > args.train_end) & (d2.day <= args.valid_end)])
        icd = _ic(q2.dropna(subset=["m_score"]), "m_score", "fwd3")
        print(f"  {split:5s} n={len(q):7d} new_IC={icn.mean():+.4f} "
              f"t={icn.mean()/(icn.std(ddof=1)/np.sqrt(len(icn))):+.1f} | "
              f"deployed_IC={icd.mean():+.4f} (n_days={len(icd)})", flush=True)

    # save test predictions for the simulator
    q = d.loc[te, ["day", "symbol"]].copy()
    q["dip_score"] = m.predict(d.loc[te, FEATS])
    q["dip_score"] = q.groupby("day").dip_score.rank(pct=True)
    q.to_parquet(args.out, index=False)
    print(f"[out] {args.out} rows={len(q)}")


if __name__ == "__main__":
    main()
