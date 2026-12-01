#!/usr/bin/env python3
"""Rolling (walk-forward) model: train only on data strictly before the target
year, then score that year.

Why: the platform's `engine_signal_scores` rows for 2025 were all written by a
2026 backfill (`request_json.source == "backfill"`), and the run record does not
say which model produced them. So the 2025 `m_score` used by the three-cycle
system is of unknown training vintage -- it could be in-sample. This script
rebuilds it properly.

Design
  features : 148-factor daily library (factor_dict_mined_full), minus the two
             columns documented as look-ahead (anti_crowding, anti_crowding_ind)
  label    : forward 5-session return, cross-sectionally rank-normalised to
             [-0.5, 0.5] within each day
  model    : LightGBM regression
  split    : for target year Y, train on 2019-01-01 .. (Y-1)-12-31 only
  output   : day, symbol, m_score (per-day percentile), for Y in {2025, 2026}
"""
from __future__ import annotations

import argparse
import glob
import os
import time

import numpy as np
import pandas as pd
import pyarrow.dataset as ds

FULL = "/data/quantdb/6_ml_datasets/factor_dict_mined_full"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
DROP = {"anti_crowding", "anti_crowding_ind"}
START_YEAR = 2019


def panel_paths(y0, y1):
    out = []
    for f in sorted(glob.glob(f"{FULL}/dt=*/data.parquet")):
        d = os.path.basename(os.path.dirname(f))[3:]
        if str(y0) <= d[:4] <= str(y1):
            out.append(f)
    return out


def load_year(year: int) -> pd.DataFrame:
    fs = panel_paths(year, year)
    t = time.time()
    df = ds.dataset(fs, format="parquet").to_table().to_pandas()
    df = df.drop(columns=[c for c in DROP if c in df.columns])
    df["day"] = pd.to_datetime(df["time"]).dt.strftime("%Y%m%d")
    df = df.drop(columns=["time"])
    num = df.select_dtypes(include=[np.number]).columns
    df[num] = df[num].astype(np.float32)
    print(f"  [panel] {year}: {len(df)} rows / {df.shape[1]} cols in {time.time()-t:.1f}s",
          flush=True)
    return df


def daily_ctx(y0: int, y1: int) -> pd.DataFrame:
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (str(y0) <= d[:4] <= str(y1)):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close", "amount"])
        x["day"] = d
        rows.append(x)
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p.sort_values(["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["fwd5"] = g["close"].shift(-5) / p["close"] - 1
    return p[["day", "symbol", "fwd5", "amount"]]


def make_year(year: int, ctx: pd.DataFrame) -> pd.DataFrame:
    df = load_year(year)
    df = df.merge(ctx, on=["day", "symbol"], how="left")
    df = df[df.amount >= 3000]          # >= 30M CNY, same floor as the daily score
    return df


def train_and_score(target_year: int, cache: dict, feat_cols: list[str]):
    tr_years = list(range(START_YEAR, target_year))
    tr = []
    for y in tr_years:
        d = cache.get(y)
        if d is None:
            continue
        d = d.dropna(subset=["fwd5"]).copy()
        d["y"] = d.groupby("day").fwd5.rank(pct=True) - 0.5
        tr.append(d[["y"] + feat_cols])
    X = pd.concat(tr, ignore_index=True)
    print(f"  [train] target={target_year} years={tr_years[0]}-{tr_years[-1]} "
          f"rows={len(X)}", flush=True)

    import lightgbm as lgb
    params = dict(objective="regression", metric="l2", learning_rate=0.05,
                  num_leaves=63, min_data_in_leaf=1000, feature_fraction=0.7,
                  bagging_fraction=0.8, bagging_freq=1, num_threads=16,
                  verbosity=-1)
    booster = lgb.train(params, lgb.Dataset(X[feat_cols], label=X.y, free_raw_data=True),
                        num_boost_round=400)
    del X

    te = cache[target_year].copy()
    te["raw"] = booster.predict(te[feat_cols])
    te["m_score"] = te.groupby("day").raw.rank(pct=True)
    out = te[["day", "symbol", "m_score", "fwd5"]].copy()
    return out, booster


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", default="2025,2026")
    ap.add_argument("--out-dir", default="/data/l2_study/rolling")
    args = ap.parse_args()
    targets = [int(t) for t in args.targets.split(",")]
    os.makedirs(args.out_dir, exist_ok=True)

    print("[ctx] 读取日线与前瞻标签", flush=True)
    ctx = daily_ctx(START_YEAR, max(targets))
    cache = {}
    for y in range(START_YEAR, max(targets) + 1):
        cache[y] = make_year(y, ctx)
    feat_cols = [c for c in cache[targets[0]].columns
                 if c not in ("symbol", "day", "fwd5", "amount")]
    print(f"[features] {len(feat_cols)} 列", flush=True)

    for ty in targets:
        out, booster = train_and_score(ty, cache, feat_cols)
        p = f"{args.out_dir}/m_score_{ty}.parquet"
        out.drop(columns=["fwd5"]).to_parquet(p, index=False)
        ic = out.dropna(subset=["fwd5"]).groupby("day").apply(
            lambda z: z.m_score.corr(z.fwd5.rank()), include_groups=False)
        print(f"[out] {p} rows={len(out)} days={out.day.nunique()} "
              f"rankIC={ic.mean():+.4f} ICIR={ic.mean()/ic.std():.3f} "
              f"t={ic.mean()/ic.std()*np.sqrt(len(ic)):+.1f}", flush=True)
        imp = pd.Series(booster.feature_importance("gain"), index=feat_cols)
        print("  top10:", ", ".join(imp.nlargest(10).index.tolist()), flush=True)


if __name__ == "__main__":
    main()
