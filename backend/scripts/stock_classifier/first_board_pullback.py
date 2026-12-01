#!/usr/bin/env python3
"""First-board model + pullback-after-first-board T+1 event study.

Findings from the prior audit: the 45% precision@20 was almost entirely
prior-day limit-up stocks (连板), many unbuyable at open. Here:
1. exclude prior-day limit-up and retrain a FIRST-BOARD model;
2. audit buyability (open at limit-up);
3. test pullback confirmation after a first board vs chasing the next open.

Data: /tmp/limit_up_characteristics.parquet (daily + l1_l2_factors, 2022-2026).
Train <=2024, test >=2025 for models. Pullback event study uses 2022-2026 with
2025-2026 as the held-out period.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.metrics import roc_auc_score

P = "/tmp/limit_up_characteristics.parquet"
FEATURES = ["mom_ret_5d", "mom_ret_20d", "mom_ma_gap_20",
            "tech_close_to_high_20", "tech_bb_pos", "mom_rsi_14",
            "mom_macd_hist", "vol_atr_14", "vol_std_20", "turn_1",
            "turn_ratio_1_5", "amt_ratio_1_5", "amt_ratio_5_20", "amt_z_20",
            "vol_amp_20", "flow_net_ratio", "flow_large_net",
            "flow_large_ratio", "micro_depth_imbalance_5", "micro_vpin_20",
            "micro_trade_buy_pressure", "ind_strength_20",
            "ind_netflow_rank_20", "concept_hot_score",
            "concept_leader_score", "fun_float_mv", "fun_mv_rank",
            "fun_pe", "fun_pb"]
COST = 0.003  # round trip


def first_board_models(df):
    g = df.groupby("symbol", sort=False)
    df["prior_lu_close"] = g["lu_close"].shift(1)
    df["open_at_limit"] = (df.open >= df.limit_px - 0.005).astype(float)
    df["open1"] = g["open"].shift(-1)
    df["limit_px1"] = g["limit_px"].shift(-1)
    df["open1_lim"] = (df.open1 >= df.limit_px1 - 0.005).astype(float)

    for label, suffix, name, excl in (
        ("lu_touch", "same", "same-day first board", df.prior_lu_close != 1),
        ("next_lu_touch", "next", "next-day first board", df.lu_close != 1),
    ):
        sub = df[excl & df[label].notna()].copy()
        tr = sub[sub.day <= "20241231"]
        te = sub[sub.day > "20241231"].copy()
        cols = [c + "_" + suffix for c in FEATURES]
        Xtr = tr[cols].replace([np.inf, -np.inf], np.nan).fillna(0)
        Xte = te[cols].replace([np.inf, -np.inf], np.nan).fillna(0)
        ytr = tr[label].astype(int); yte = te[label].astype(int)
        pos = int(ytr.sum()); neg = len(ytr) - pos
        m = LGBMClassifier(n_estimators=250, learning_rate=0.05,
                           num_leaves=31, min_child_samples=300,
                           subsample=0.8, colsample_bytree=0.8,
                           scale_pos_weight=max(1.0, neg / max(pos, 1)),
                           random_state=7, n_jobs=8)
        m.fit(Xtr, ytr)
        p = m.predict_proba(Xte)[:, 1]
        te["p"] = p
        picks = te.sort_values("p", ascending=False).groupby(
            "day", group_keys=False).head(20)
        print(f"\n=== {name}: train<=2024 test>=2025 ===")
        print(f"base={yte.mean():.3%} AUC={roc_auc_score(yte, p):.4f} "
              f"precision@20={picks[label].mean():.3%} "
              f"lift={picks[label].mean()/max(yte.mean(),1e-9):.1f}x "
              f"n_test={len(te):,}")
        buy_col = "open_at_limit" if suffix == "same" else "open1_lim"
        print(f"open-at-limit share among picks={picks[buy_col].mean():.1%}")
        buyable = picks[picks[buy_col] != 1]
        print(f"buyable picks n={len(buyable)} precision={buyable[label].mean():.3%}")
        imp = pd.Series(m.feature_importances_, index=cols).sort_values(
            ascending=False)
        print(imp.head(12).to_string())


def pullback_study(df):
    g = df.groupby("symbol", sort=False)
    df["prior_lu_close"] = g["lu_close"].shift(1)
    # next 1/2/3 day fields
    for k in (1, 2, 3):
        for c in ("open", "high", "low", "close", "volume", "limit_px"):
            df[f"{c}{k}"] = g[c].shift(-k)
    df["open1_lim"] = (df.open1 >= df.limit_px1 - 0.005).astype(float)
    df["open2_lim"] = (df.open2 >= df.limit_px2 - 0.005).astype(float)
    # first board event: touched limit, prior day not limit-up
    ev = df[(df.lu_touch == 1) & (df.prior_lu_close != 1)].copy()
    print(f"\n=== pullback events: first-board touches n={len(ev):,} ===")
    # variants
    variants = {
        "chase_d1": (ev.open1_lim != 1, ev.open1, ev.open2, ev.close2),
        "pullback_hold_open": ((ev.open1_lim != 1) & (ev.low1 <= ev.open) &
                               (ev.close1 >= ev.open) &
                               (ev.volume1 < 0.8 * ev.volume) &
                               (ev.open2_lim != 1), ev.open2, ev.open3, ev.close3),
        "pullback_retrace3": ((ev.open1_lim != 1) &
                              (ev.low1 <= ev.high * 0.97) &
                              (ev.close1 >= ev.open) &
                              (ev.open2_lim != 1), ev.open2, ev.open3, ev.close3),
    }
    for name, (mask, entry, exit_o, exit_c) in variants.items():
        x = ev[mask].copy()
        x["entry"] = entry[mask]
        x["t1_open"] = exit_o[mask] / x.entry - 1 - COST
        x["t1_close"] = exit_c[mask] / x.entry - 1 - COST
        x = x[x.entry.notna() & x.t1_open.notna() & x.t1_close.notna()]
        print(f"\n[{name}] n={len(x):,}")
        for c in ("t1_open", "t1_close"):
            print(f"  {c}: mean={x[c].mean():+.2%} median={x[c].median():+.2%} "
                  f"hit={(x[c]>0).mean():.0%}")
        x["year"] = x.day.str[:4]
        for y in ("2022", "2023", "2024", "2025", "2026"):
            s = x[x.year == y]
            if len(s):
                print(f"  {y}: n={len(s):,} t1_open={s.t1_open.mean():+.2%} "
                      f"t1_close={s.t1_close.mean():+.2%} "
                      f"hit={(s.t1_open>0).mean():.0%}")


def main():
    cols = (["symbol", "day", "open", "high", "low", "close", "volume",
             "limit_px", "lu_touch", "lu_close", "next_lu_touch"] +
            [c + "_same" for c in FEATURES] + [c + "_next" for c in FEATURES])
    df = pd.read_parquet(P, columns=cols)
    df = df.sort_values(["symbol", "day"], kind="mergesort")
    first_board_models(df)
    pullback_study(df)


if __name__ == "__main__":
    main()
