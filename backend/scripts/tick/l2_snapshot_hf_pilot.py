#!/usr/bin/env python3
"""Causal 3-second L2 snapshot HF pilot on the NAS L2 warehouse.

Data: /media/zbox/{nas-NSF2026,nas-toshiba}/l2-warehouse/parquet/snapshot/
date=YYYYMMDD/shard_XXX.parquet — full-market 3-second snapshots with 10-level
bid/ask. This pilot samples 30 random days (10 each from 2022/2023/2024),
one random shard per day, 120 random symbols per shard. Features use only the
current and past snapshots; labels are future mid-price returns after 15s/60s.
Train/test split is by day, so no day appears in both.

Run in a one-off container with the NAS mounted:
  docker run --rm -i -v /media/zbox:/media/zbox:ro \
    -v /home/zbox/projects/quantmind:/app -w /app quantmind-oss:latest \
    python backend/scripts/tick/l2_snapshot_hf_pilot.py
"""
from __future__ import annotations

import glob
import os
import random
import time

import numpy as np
import pandas as pd
from lightgbm import LGBMRegressor
from scipy.stats import spearmanr

SEED = 7
DAYS_PER_YEAR = 10
SYMBOLS_PER_DAY = 120
SHARDS = 16
HORIZONS = (5, 20)  # 15s, 60s (3-second snapshots)
FEE_ROUND_TRIP = 0.0010  # 10bp research cost
BASE = {
    "2022": "/media/zbox/nas-NSF2026/l2-warehouse/parquet/snapshot",
    "2023": "/media/zbox/nas-toshiba/l2-warehouse/parquet/snapshot",
    "2024": "/media/zbox/nas-toshiba/l2-warehouse/parquet/snapshot",
}
COLS = (["wd_code", "time_ms", "成交价", "当日累计成交量", "当日成交额", "成交笔数",
         "前收盘", "开盘价"]
        + [f"申买价{i}" for i in range(1, 11)]
        + [f"申卖价{i}" for i in range(1, 11)]
        + [f"申买量{i}" for i in range(1, 11)]
        + [f"申卖量{i}" for i in range(1, 11)])


def pick_days():
    rng = random.Random(SEED)
    days = []
    for year, base in BASE.items():
        ds = sorted(os.path.basename(p).split("=")[1]
                    for p in glob.glob(base + "/date=*"))
        ds = [d for d in ds if d.startswith(year)]
        rng.shuffle(ds)
        days += [(year, d, base) for d in ds[:DAYS_PER_YEAR]]
    rng.shuffle(days)
    return days


def sec_of_day(ms: int) -> float:
    h = ms // 10_000_000
    m = (ms // 100_000) % 100
    s = (ms // 1000) % 100
    frac = (ms % 1000) / 1000.0
    return h * 3600 + m * 60 + s + frac


def load_day(year, day, base):
    files = sorted(glob.glob(f"{base}/date={day}/shard_*.parquet"))
    if not files:
        return None
    f = files[random.Random(f"{SEED}-{day}").randrange(len(files))]
    df = pd.read_parquet(f, columns=COLS)
    df = df[df.wd_code.notna()].copy()
    df["sec"] = df.time_ms.map(sec_of_day)
    df = df[((df.sec >= 9.5 * 3600) & (df.sec <= 11.5 * 3600)) |
            ((df.sec >= 13 * 3600) & (df.sec <= 15 * 3600))]
    # basic book validity
    for c in [f"申买价{i}" for i in range(1, 11)] + [f"申卖价{i}" for i in range(1, 11)]:
        df[c] = df[c] / 10000.0
    df = df[(df["申买价1"] > 0) & (df["申卖价1"] > 0) &
            (df["申卖价1"] >= df["申买价1"])]
    syms = sorted(df.wd_code.unique())
    rng = random.Random(f"{SEED}-{day}-sym")
    if len(syms) > SYMBOLS_PER_DAY:
        syms = rng.sample(syms, SYMBOLS_PER_DAY)
    df = df[df.wd_code.isin(syms)].sort_values(["wd_code", "sec"], kind="mergesort")
    return df


def add_features(df):
    bid1, ask1 = df["申买价1"], df["申卖价1"]
    bidv1, askv1 = df["申买量1"].fillna(0), df["申卖量1"].fillna(0)
    mid = (bid1 + ask1) / 2
    df["mid"] = mid
    df["spread"] = (ask1 - bid1) / mid
    df["imb1"] = (bidv1 - askv1) / (bidv1 + askv1 + 1e-9)
    b5 = df[[f"申买量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)
    a5 = df[[f"申卖量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)
    b10 = df[[f"申买量{i}" for i in range(1, 11)]].fillna(0).sum(axis=1)
    a10 = df[[f"申卖量{i}" for i in range(1, 11)]].fillna(0).sum(axis=1)
    df["imb5"] = (b5 - a5) / (b5 + a5 + 1e-9)
    df["imb10"] = (b10 - a10) / (b10 + a10 + 1e-9)
    df["depth_ratio5"] = np.log1p(b5 / (a5 + 1e-9))
    df["micro_prem"] = ((bid1 * askv1 + ask1 * bidv1) /
                        (bidv1 + askv1 + 1e-9)) / mid - 1
    df["trade_vs_mid"] = df["成交价"] / 10000.0 / mid - 1
    g = df.groupby("wd_code", sort=False)
    df["ret1"] = g["mid"].pct_change(1)
    df["ret5"] = g["mid"].pct_change(5)
    df["ret20"] = g["mid"].pct_change(20)
    g = df.groupby("wd_code", sort=False)
    df["vol5"] = g["ret1"].transform(lambda s: s.rolling(5, min_periods=3).std())
    df["vol20"] = g["ret1"].transform(lambda s: s.rolling(20, min_periods=10).std())
    for c in ("当日累计成交量", "当日成交额", "成交笔数"):
        df[c + "_d1"] = g[c].diff(1)
        df[c + "_d5"] = g[c].diff(5)
    df["tod"] = df["sec"] - 9.5 * 3600
    df["is_pm"] = (df["sec"] >= 13 * 3600).astype(int)
    df["bucket"] = (df["sec"] // 3).astype(int)
    feats = ["spread", "imb1", "imb5", "imb10", "depth_ratio5", "micro_prem",
             "trade_vs_mid", "ret1", "ret5", "ret20", "vol5", "vol20",
             "当日累计成交量_d1", "当日成交额_d1", "成交笔数_d1",
             "当日累计成交量_d5", "当日成交额_d5", "成交笔数_d5",
             "tod", "is_pm"]
    for h in HORIZONS:
        g = df.groupby("wd_code", sort=False)
        df[f"fwd{h}"] = g["mid"].shift(-h) / mid - 1
        gap = g["sec"].shift(-h) - df["sec"]
        df.loc[gap > h * 3 + 6, f"fwd{h}"] = np.nan
    return df, feats


def evaluate(df, feats, pred_col="pred"):
    out = {}
    for h in HORIZONS:
        sub = df[df[f"fwd{h}"].notna() & df[pred_col].notna()]
        if len(sub) < 1000:
            continue
        ic = spearmanr(sub[pred_col], sub[f"fwd{h}"]).correlation
        # cross-sectional decile per timestamp
        ls, top, bot = [], [], []
        for _, g in sub.groupby("bucket"):
            if len(g) < 20:
                continue
            n = max(1, len(g) // 10)
            gg = g.sort_values(pred_col)
            top.append(gg.tail(n)[f"fwd{h}"].mean())
            bot.append(gg.head(n)[f"fwd{h}"].mean())
            ls.append(top[-1] - bot[-1])
        out[h] = {"n": int(len(sub)), "ic": float(ic),
                  "top": float(np.mean(top)) if top else None,
                  "bot": float(np.mean(bot)) if bot else None,
                  "ls_gross": float(np.mean(ls)) if ls else None,
                  "ls_net": float(np.mean(ls) - FEE_ROUND_TRIP) if ls else None,
                  "ls_win": float(np.mean([x > 0 for x in ls])) if ls else None,
                  "n_ts": len(ls)}
    return out


def main():
    random.seed(SEED)
    days = pick_days()
    print(f"[plan] {len(days)} days:", [d for _, d, _ in days], flush=True)
    frames = []
    for i, (year, day, base) in enumerate(days):
        t0 = time.time()
        df = load_day(year, day, base)
        if df is None or df.empty:
            print(f"[{year}-{day}] empty", flush=True)
            continue
        df, feats = add_features(df)
        df["year"] = year
        df["day"] = day
        frames.append(df[["day", "year", "wd_code", "sec", "bucket"] + feats +
                         [f"fwd{h}" for h in HORIZONS]])
        print(f"[{year}-{day}] rows={len(df):,} syms={df.wd_code.nunique()} "
              f"{time.time()-t0:.1f}s", flush=True)
    data = pd.concat(frames, ignore_index=True)
    print(f"[data] rows={len(data):,} days={data.day.nunique()} "
          f"symbols={data.wd_code.nunique()}", flush=True)

    n_days = data.day.nunique()
    n_test = max(1, min(n_days - 1, max(3, n_days // 3)))
    test_days = set(random.Random(SEED + 1).sample(
        sorted(data.day.unique()), n_test))
    tr = data[~data.day.isin(test_days)].copy()
    te = data[data.day.isin(test_days)].copy()
    print(f"[split] train_days={tr.day.nunique()} test_days={te.day.nunique()}",
          flush=True)

    results = {}
    for h in HORIZONS:
        trh = tr[tr[f"fwd{h}"].notna()].copy()
        teh = te[te[f"fwd{h}"].notna()].copy()
        X = trh[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        y = trh[f"fwd{h}"].to_numpy()
        model = LGBMRegressor(n_estimators=200, learning_rate=0.05,
                              num_leaves=31, min_child_samples=500,
                              subsample=0.8, colsample_bytree=0.8,
                              random_state=SEED, n_jobs=8)
        model.fit(X, y)
        teh["pred"] = model.predict(
            teh[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0))
        ev = evaluate(teh, feats)
        results[h] = ev
        if h in ev:
            x = ev[h]
            print(f"\n[h={h} snapshots = {h*3}s] n={x['n']:,} "
                  f"IC={x['ic']:+.4f} top={x['top']:+.4%} bot={x['bot']:+.4%} "
                  f"L-S gross={x['ls_gross']:+.4%} net={x['ls_net']:+.4%} "
                  f"win={x['ls_win']:.0%} ts={x['n_ts']}", flush=True)
        # daily IC
        ics = []
        for day, g in teh.groupby("day"):
            if len(g) > 1000:
                ics.append(spearmanr(g.pred, g[f"fwd{h}"]).correlation)
        print(f"[h={h}] daily IC mean={np.mean(ics):+.4f} "
              f"pos={np.mean([x > 0 for x in ics]):.0%} n_days={len(ics)}",
              flush=True)


if __name__ == "__main__":
    main()
