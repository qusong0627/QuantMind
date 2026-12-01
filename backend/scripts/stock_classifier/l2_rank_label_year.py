#!/usr/bin/env python3
"""1-year cross-sectional return-rank test (label change, option 1).

Instead of predicting an event (touch_120 / +5%), predict the cross-sectional
rank of the tradable next-day return:
  ret_1450 = next-day 14:50 close / next-minute-entry - 1 - 0.3% cost
  rank_1450 = percentile rank within the same day's 5-min candidate pool.

At each test day's 14:30 slot:
- long top 20 by predicted rank, short bottom 20 (research long-short);
- also report long minus CSI1000 next-day return (index-hedged proxy).
No 1-min simulation: this is the gate to see whether relative alpha exists
before building intraday execution.

Test: 2025-11..2026-10, first 5 trading days of each month as blocks
(12 blocks, ~60 days). Train 15 days ending 2 days before each block; retrain
monthly. All features/labels come from the existing 5-min caches.
"""
from __future__ import annotations

import importlib.util
import json
import os

import numpy as np
import pandas as pd
from lightgbm import LGBMRegressor
from scipy.stats import spearmanr

spec = importlib.util.spec_from_file_location(
    "five", "/app/backend/scripts/stock_classifier/l2_five_pct_study.py")
five = importlib.util.module_from_spec(spec)
spec.loader.exec_module(five)
age = five.age
sim = five.sim
m = five.m

OUT = "/tmp/l2_rank_label_3m.json"
START, END = "20260801", "20261106"
TRAIN_DAYS = 15
BLOCK_DAYS = 5
SLOT = 1430
IDX = f"{m.BASE}/1_kline_data/index_daily"


def month_blocks(cal):
    out = []
    months = []
    for y in (2025, 2026):
        for mm in range(1, 13):
            months.append(f"{y}{mm:02d}")
    for month in months:
        days = [d for d in cal if d.startswith(month) and START <= d <= END]
        if len(days) >= BLOCK_DAYS:
            out.append((month, days[:BLOCK_DAYS]))
    return out


def add_rank(df):
    df = df.copy()
    df["rank_1450"] = df.groupby(["day", "slot"])["ret_1450"].rank(pct=True)
    return df


def fit_rank(df):
    feats = list(m.FEATURES)
    X = df[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    reg = LGBMRegressor(n_estimators=300, learning_rate=0.05, num_leaves=15,
                        min_child_samples=200, subsample=0.8,
                        colsample_bytree=0.8, objective="huber",
                        random_state=7, n_jobs=4)
    reg.fit(X, df["rank_1450"].to_numpy())
    return reg, feats


def index_returns(cal):
    rows = []
    for d in cal:
        p = f"{IDX}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "close"])
        x = df[df.symbol == "000852.SH"]
        if len(x):
            rows.append((d, float(x.close.iloc[0])))
    s = pd.Series(dict(rows)).sort_index()
    return s.pct_change()


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    blocks = month_blocks(cal)
    print(f"[plan] {len(blocks)} blocks: {blocks[0][0]}..{blocks[-1][0]}", flush=True)
    idx_ret = index_returns(cal)

    rows = []
    for month, block in blocks:
        last = cal[cal.index(block[0]) - 2]
        tr_days = age.window_ending(cal, last, TRAIN_DAYS)
        tr = five.load_days(tr_days, cal, inst)
        tr = tr[tr.ret_1450.notna()].copy()
        tr = add_rank(tr)
        reg, feats = fit_rank(tr)
        te = five.load_days(block, cal, inst)
        te = te[te.ret_1450.notna()].copy()
        te = add_rank(te)
        te = te[te.slot == SLOT].copy()
        if te.empty:
            print(f"[{month}] no 14:30 rows", flush=True)
            continue
        X = te[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        te["pred"] = reg.predict(X)
        ic = spearmanr(te["pred"], te["ret_1450"]).correlation
        longs, shorts, longs_idx = [], [], []
        for day, g in te.groupby("day"):
            g = g.sort_values("pred", ascending=False).drop_duplicates("symbol")
            top = g.head(20)
            bot = g.tail(20)
            if len(top) < 5 or len(bot) < 5:
                continue
            longs.append(float(top.ret_1450.mean()))
            shorts.append(float(bot.ret_1450.mean()))
            ir = float(idx_ret.get(day, np.nan))
            longs_idx.append(float(top.ret_1450.mean()) - (ir if np.isfinite(ir) else 0.0))
        if not longs:
            print(f"[{month}] no picks", flush=True)
            continue
        row = {"month": month, "days": len(longs), "ic": float(ic),
               "long": float(np.mean(longs)), "short": float(np.mean(shorts)),
               "long_short": float(np.mean(longs) - np.mean(shorts)),
               "long_idx": float(np.mean(longs_idx)),
               "long_win": float(np.mean([x > 0 for x in longs])),
               "ls_win": float(np.mean([x > s for x, s in zip(longs, shorts)]))}
        rows.append(row)
        print(f"[{month}] days={row['days']} IC={ic:+.3f} "
              f"long={row['long']:+.2%} short={row['short']:+.2%} "
              f"L-S={row['long_short']:+.2%} L-idx={row['long_idx']:+.2%} "
              f"long_win={row['long_win']:.0%}", flush=True)

    df = pd.DataFrame(rows)
    print("\n=== yearly summary ===")
    print(df.to_string(index=False))
    if len(df):
        print(f"\nmean: IC={df.ic.mean():+.3f} long={df.long.mean():+.2%} "
              f"L-S={df.long_short.mean():+.2%} L-idx={df.long_idx.mean():+.2%} "
              f"long_win={df.long_win.mean():.0%} LS_win={df.ls_win.mean():.0%}")
    with open(OUT, "w") as f:
        json.dump({"start": START, "end": END, "blocks": rows,
                   "summary": {
                       "mean_ic": float(df.ic.mean()) if len(df) else None,
                       "mean_long": float(df.long.mean()) if len(df) else None,
                       "mean_long_short": float(df.long_short.mean()) if len(df) else None,
                       "mean_long_idx": float(df.long_idx.mean()) if len(df) else None,
                       "long_win": float(df.long_win.mean()) if len(df) else None,
                       "ls_win": float(df.ls_win.mean()) if len(df) else None}},
                  f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
