#!/usr/bin/env python3
"""Fall-risk model: which names are likely to drop hard in the next 3 days?

Label   : forward 3-day return <= -5% (a hard drop, not just underperformance)
Features: daily structure (momentum, MA gaps, volatility, position, volume) plus
          limit-up / gap-up / volume-spike state from the prior session
Split   : train 2018-2023 / valid 2024 / test 2025-2026
Metrics : AUC and the precision of the top-scored names (the only number that
          matters if we use this as an exit or an avoid list), plus lift.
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
         "lo20_gap", "upvol20", "bigdown20", "vol_ratio", "gap_open",
         "prior_lu", "ret_max20"]


def load(start="20180101", end="20261110"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "high", "low", "close",
                                        "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    return p.sort_values(["symbol", "day"], kind="mergesort")


def features(p):
    g = p.groupby("symbol", sort=False)
    p["ret1"] = g["close"].pct_change()
    p["gap_open"] = p.open / g["close"].shift(1) - 1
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
    p["vol_ratio"] = p.volume / g["volume"].transform(
        lambda x: x.rolling(20, min_periods=20).mean()).replace(0, np.nan)
    p["ret_max20"] = g["ret1"].transform(lambda x: x.rolling(20, min_periods=20).max())
    p["prior_lu"] = (g["ret1"].shift(1) >= 0.095).astype(float)
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-end", default="20231231")
    ap.add_argument("--valid-end", default="20241231")
    ap.add_argument("--drop", type=float, default=-0.05)
    ap.add_argument("--out", default="/out/fall_model.parquet")
    args = ap.parse_args()
    p = features(load())
    g = p.groupby("symbol", sort=False)
    p["fwd3"] = g["close"].shift(-3) / p.close - 1
    pfull = p.copy()
    p = p.dropna(subset=FEATS + ["fwd3"])
    p["y"] = (p.fwd3 <= args.drop).astype(int)
    print(f"[data] rows={len(p)} base_rate={p.y.mean():.3%}", flush=True)

    import lightgbm as lgb
    from sklearn.metrics import roc_auc_score
    params = dict(objective="binary", metric="auc", learning_rate=0.05,
                  num_leaves=63, min_data_in_leaf=500, feature_fraction=0.8,
                  bagging_fraction=0.8, bagging_freq=1, num_threads=16,
                  verbosity=-1, scale_pos_weight=max(1.0, (1 - p.y.mean()) / max(p.y.mean(), 1e-6)))
    tr = p.day <= args.train_end
    va = (p.day > args.train_end) & (p.day <= args.valid_end)
    te = p.day > args.valid_end
    m = lgb.train(params, lgb.Dataset(p.loc[tr, FEATS], label=p.loc[tr, "y"]),
                  num_boost_round=800,
                  valid_sets=[lgb.Dataset(p.loc[va, FEATS], label=p.loc[va, "y"])],
                  callbacks=[lgb.early_stopping(60, verbose=False)])
    for split, mask in (("valid", va), ("test", te)):
        q = p.loc[mask, ["day", "symbol", "y", "fwd3"]].copy()
        q["score"] = m.predict(p.loc[mask, FEATS])
        auc = roc_auc_score(q.y, q.score)
        base = q.y.mean()
        print(f"\n[{split}] n={len(q)} AUC={auc:.4f} base_rate={base:.2%}", flush=True)
        for pct in (0.01, 0.05, 0.10):
            thr = q.score.quantile(1 - pct)
            sel = q[q.score >= thr]
            print(f"  top {pct:4.0%}: n={len(sel):6d} precision={sel.y.mean():.2%} "
                  f"lift={sel.y.mean()/base:.2f}x  mean_fwd3={sel.fwd3.mean():+.2%}", flush=True)
    # predict every row after the validation window, including days whose
    # forward label does not exist yet (the last few sessions)
    rec = pfull[pfull.day > args.valid_end].dropna(subset=FEATS)
    q = rec[["day", "symbol"]].copy()
    q["fall_score"] = m.predict(rec[FEATS])
    q["fall_score"] = q.groupby("day").fall_score.rank(pct=True)
    q.to_parquet(args.out, index=False)
    print(f"[out] {args.out} rows={len(q)} days={q.day.nunique()} "
          f"last={q.day.max()}")


if __name__ == "__main__":
    main()
