#!/usr/bin/env python3
"""Trade the future-limit-up score: immediate vs pullback entry, T+1 exits.

Model: future 3-day limit-up touch, trained on 2022-2024, tested on 2025-2026
(untouched OOS). Universe: not limit-up today. Top20 per day.

Entry/exit variants (all T+1, 0.3% round-trip cost, limit-up buy skipped):
- immediate: buy d+1 open, sell d+2 open/close, or d+3 close;
- pullback: wait for d+1 low <= MA5 (or -2% vs signal close) and close >= MA5,
  buy d+2 open, sell d+3 open/close;
- hold5: buy d+1 open, sell d+5 close (for the 5-day label).

Data: /tmp/limit_up_characteristics.parquet.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier

P = "/tmp/limit_up_characteristics.parquet"
FEATURES = ["turn_1", "vol_amp_20", "vol_std_20", "amt_z_20",
            "concept_leader_score", "mom_rsi_14", "amt_ratio_5_20",
            "micro_vpin_20", "tech_bb_pos", "mom_ma_gap_20"]
COST = 0.003


def prep():
    cols = (["symbol", "day", "open", "high", "low", "close", "volume",
             "limit_px", "lu_touch", "lu_close"] +
            [c + "_next" for c in FEATURES])
    df = pd.read_parquet(P, columns=cols).sort_values(
        ["symbol", "day"], kind="mergesort")
    g = df.groupby("symbol", sort=False)
    for n in (3, 5):
        df[f"next{n}_lu"] = pd.concat(
            [g["lu_touch"].shift(-k) for k in range(1, n + 1)], axis=1).max(axis=1)
    df["ma5"] = g["close"].transform(lambda s: s.rolling(5, min_periods=5).mean())
    for k in range(1, 6):
        for c in ("open", "high", "low", "close", "limit_px", "ma5"):
            df[f"{c}{k}"] = g[c].shift(-k)
    df["entry_lim"] = (df.open1 >= df.limit_px1 - 0.005)
    df["pb_entry_lim"] = (df.open2 >= df.limit_px2 - 0.005)
    df["pb_cond"] = ((df.low1 <= df.ma51) | (df.low1 <= df.close * 0.98)) & \
                    (df.close1 >= df.ma51)
    df = df[(df.lu_touch == 0) & (df.lu_close == 0)].copy()
    return df


def fit_score(df):
    tr = df[(df.day <= "20241231") & df.next3_lu.notna()].sort_values(
        "day", kind="mergesort")
    te = df[(df.day > "20241231") & df.next3_lu.notna()].copy()
    cols = [c + "_next" for c in FEATURES]
    Xtr = tr[cols].replace([np.inf, -np.inf], np.nan).fillna(0)
    Xte = te[cols].replace([np.inf, -np.inf], np.nan).fillna(0)
    y = tr.next3_lu.astype(int)
    pos = int(y.sum()); neg = len(y) - pos
    m = LGBMClassifier(n_estimators=200, learning_rate=0.05, num_leaves=15,
                       min_child_samples=500, subsample=0.8,
                       colsample_bytree=0.8,
                       scale_pos_weight=max(1.0, neg / max(pos, 1)),
                       random_state=7, n_jobs=8)
    m.fit(Xtr, y)
    te["p"] = m.predict_proba(Xte)[:, 1]
    return te


def stats(x, entry_col, exit_col, name):
    x = x.copy()
    x["entry"] = x[entry_col]
    x["ret"] = x[exit_col] / x.entry - 1 - COST
    x = x[x.entry.notna() & x.ret.notna() & (x.entry > 0)]
    print(f"\n[{name}] n={len(x):,} mean={x.ret.mean():+.2%} "
          f"median={x.ret.median():+.2%} hit={(x.ret>0).mean():.0%}")
    x["year"] = x.day.str[:4]
    for y, g in x.groupby("year"):
        print(f"  {y}: n={len(g):,} mean={g.ret.mean():+.2%} "
              f"median={g.ret.median():+.2%} hit={(g.ret>0).mean():.0%}")
    return x


def main():
    df = prep()
    te = fit_score(df)
    picks = te.sort_values("p", ascending=False).groupby(
        "day", group_keys=False).head(20).copy()
    print(f"[picks] n={len(picks):,} days={picks.day.nunique()}")

    # immediate, T+1
    imm = picks[~picks.entry_lim].copy()
    stats(imm, "open1", "open2", "immediate -> T+1 open")
    stats(imm, "open1", "close2", "immediate -> T+1 close")
    stats(imm, "open1", "close3", "immediate -> T+2 close")

    # pullback, T+1
    pb = picks[(~picks.entry_lim) & picks.pb_cond & (~picks.pb_entry_lim)].copy()
    stats(pb, "open2", "open3", "pullback -> T+1 open")
    stats(pb, "open2", "close3", "pullback -> T+1 close")

    # limit-up hit stats
    for name, x in (("immediate", imm), ("pullback", pb)):
        print(f"\n{name}: next-day limit-up open share={x.entry_lim.mean():.1%}, "
              f"within 3d limit-up rate={x.next3_lu.mean():.1%}")


if __name__ == "__main__":
    main()
