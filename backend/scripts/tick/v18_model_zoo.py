#!/usr/bin/env python3
"""Model zoo: train CatBoost (and optionally others) on the same 146 factors.

Same data, same splits, same label as v12_rolling_model.py -- only the learner
changes, so the IC and the system P&L are directly comparable:

    for target year Y: train on 2019-01-01 .. (Y-1)-12-31 only

Outputs m_score_{Y}_{tag}.parquet (raw, not PIT-shifted; run v12b afterwards).
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from v12_rolling_model import START_YEAR, daily_ctx, make_year  # noqa: E402

OUT = "/data/l2_study/rolling"


def fit_catboost(X, y, feat_cols, iters=300):
    from catboost import CatBoostRegressor, Pool
    t = time.time()
    m = CatBoostRegressor(
        iterations=iters, depth=8, learning_rate=0.06, loss_function="RMSE",
        random_seed=42, thread_count=16, verbose=50,
        boosting_type="Plain", max_bin=128,
        bootstrap_type="Bernoulli", subsample=0.8,
        allow_writing_files=False,
    )
    m.fit(X[feat_cols], y)
    print(f"  [catboost] fitted in {time.time()-t:.0f}s", flush=True)
    return m


def fit_xgboost(X, y, feat_cols, iters=300):
    import xgboost as xgb
    t = time.time()
    m = xgb.XGBRegressor(
        n_estimators=iters, max_depth=8, learning_rate=0.06,
        subsample=0.8, colsample_bytree=0.7, min_child_weight=200,
        tree_method="hist", n_jobs=16, random_state=42,
        objective="reg:squarederror", verbosity=0,
    )
    m.fit(X[feat_cols], y)
    print(f"  [xgboost] fitted in {time.time()-t:.0f}s", flush=True)
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", default="2025,2026")
    ap.add_argument("--iters", type=int, default=300)
    ap.add_argument("--algo", default="cat", choices=["cat", "xgb"])
    ap.add_argument("--tag", default=None)
    args = ap.parse_args()
    tag = args.tag or args.algo
    targets = [int(t) for t in args.targets.split(",")]

    ctx = daily_ctx(START_YEAR, max(targets))
    cache = {}
    for y in range(START_YEAR, max(targets) + 1):
        cache[y] = make_year(y, ctx)
    feat_cols = [c for c in cache[targets[0]].columns
                 if c not in ("symbol", "day", "fwd5", "amount")]
    print(f"[features] {len(feat_cols)} 列", flush=True)

    for ty in targets:
        tr = []
        for y in range(START_YEAR, ty):
            d = cache.get(y)
            if d is None:
                continue
            d = d.dropna(subset=["fwd5"]).copy()
            d["y"] = d.groupby("day").fwd5.rank(pct=True) - 0.5
            tr.append(d[["y"] + feat_cols])
        X = pd.concat(tr, ignore_index=True)
        print(f"[train] target={ty} rows={len(X)} algo={args.algo}", flush=True)
        fit = fit_xgboost if args.algo == "xgb" else fit_catboost
        m = fit(X, X.y.values, feat_cols, args.iters)
        del X

        te = cache[ty].copy()
        te["raw"] = m.predict(te[feat_cols])
        te["m_score"] = te.groupby("day").raw.rank(pct=True)
        p = f"{OUT}/m_score_{ty}_{tag}.parquet"
        te[["day", "symbol", "m_score"]].to_parquet(p, index=False)
        ic = te.dropna(subset=["fwd5"]).groupby("day").apply(
            lambda z: z.m_score.corr(z.fwd5.rank()), include_groups=False)
        print(f"[out] {p} rows={len(te)} days={te.day.nunique()} "
              f"rankIC={ic.mean():+.4f} ICIR={ic.mean()/ic.std():.3f} "
              f"t={ic.mean()/ic.std()*np.sqrt(len(ic)):+.1f}", flush=True)


if __name__ == "__main__":
    main()
