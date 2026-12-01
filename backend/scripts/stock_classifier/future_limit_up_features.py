#!/usr/bin/env python3
"""Features of stocks that will limit-up LATER (not first-board-only).

Universe: stocks NOT limit-up today (lu_touch == 0), so we are not just
counting today's board. Labels: limit-up touch within the next 3 / 5 trading
days. Features: today's close daily/L2 factors (all causal); train 2022-2024,
test 2025-2026 untouched. To avoid overfitting:
- feature selection (top 10 by univariate AUC) is done on TRAIN only;
- report train CV AUC, test AUC, precision@20/day, lift, and the gap;
- no test-time threshold tuning.

Data: /tmp/limit_up_characteristics.parquet.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import TimeSeriesSplit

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


def main():
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    i = cal.index("20250102")
    last_train = cal[i - 6]  # labels use d+1..d+5; must end before test start
    print(f"[split] last_train={last_train} test_start=20250102 (purged 5d)")
    cols = (["symbol", "day", "lu_touch", "lu_close"] +
            [c + "_next" for c in FEATURES])
    df = pd.read_parquet(P, columns=cols)
    df = df.sort_values(["symbol", "day"], kind="mergesort")
    g = df.groupby("symbol", sort=False)
    # correct future labels: max of lu_touch at d+1..d+N (do NOT use rolling on
    # shift(-1), which accidentally includes d-1/d past values)
    for n in (3, 5):
        df[f"next{n}_lu_touch"] = pd.concat(
            [g["lu_touch"].shift(-k) for k in range(1, n + 1)], axis=1).max(axis=1)
    # universe: not limit-up today; tomorrow's label is future
    df = df[(df.lu_touch == 0) & (df.lu_close == 0)].copy()
    print(f"[universe] rows={len(df):,} days={df.day.nunique()}")

    for label in ("next3_lu_touch", "next5_lu_touch"):
        sub = df[df[label].notna()].copy()
        tr = sub[sub.day <= last_train].sort_values("day", kind="mergesort")
        te = sub[sub.day >= "20250102"].sort_values("day", kind="mergesort").copy()
        print(f"\n=== {label}: train<=2024 test>=2025 ===")
        print(f"train base={tr[label].mean():.3%} n={len(tr):,}; "
              f"test base={te[label].mean():.3%} n={len(te):,}")

        # univariate on train only
        uni = []
        for c in FEATURES:
            x = tr[c + "_next"].replace([np.inf, -np.inf], np.nan)
            m = x.notna()
            if m.sum() < 10000 or x[m].nunique() < 20:
                continue
            uni.append((c, roc_auc_score(tr.loc[m, label].astype(int), x[m])))
        uni = pd.DataFrame(uni, columns=["feature", "auc"]).sort_values(
            "auc", key=lambda s: (s - 0.5).abs(), ascending=False)
        print("top train univariate:")
        print(uni.head(10).to_string(index=False))
        top = uni.head(10).feature.tolist()
        sets = {"all29": FEATURES, "top10": top}

        for name, fs in sets.items():
            cols_f = [c + "_next" for c in fs]
            Xtr = tr[cols_f].replace([np.inf, -np.inf], np.nan).fillna(0)
            Xte = te[cols_f].replace([np.inf, -np.inf], np.nan).fillna(0)
            ytr = tr[label].astype(int).to_numpy()
            pos = int(ytr.sum()); neg = len(ytr) - pos
            params = dict(n_estimators=200, learning_rate=0.05, num_leaves=15,
                          min_child_samples=500, subsample=0.8,
                          colsample_bytree=0.8,
                          scale_pos_weight=max(1.0, neg / max(pos, 1)),
                          random_state=7, n_jobs=8)
            # time-series CV on train
            tscv = TimeSeriesSplit(n_splits=4)
            cvs = []
            for itr, iva in tscv.split(Xtr):
                m = LGBMClassifier(**params)
                m.fit(Xtr.iloc[itr], ytr[itr])
                cvs.append(roc_auc_score(
                    ytr[iva], m.predict_proba(Xtr.iloc[iva])[:, 1]))
            m = LGBMClassifier(**params)
            m.fit(Xtr, ytr)
            p = m.predict_proba(Xte)[:, 1]
            te[name] = p
            auc = roc_auc_score(te[label].astype(int), p)
            picks = te.sort_values(name, ascending=False).groupby(
                "day", group_keys=False).head(20)
            print(f"  {name:6s} CV_AUC={np.mean(cvs):.4f} test_AUC={auc:.4f} "
                  f"gap={np.mean(cvs)-auc:+.4f} "
                  f"precision@20={picks[label].mean():.3%} "
                  f"lift={picks[label].mean()/max(te[label].mean(),1e-9):.1f}x")
            if name == "top10":
                imp = pd.Series(m.feature_importances_, index=cols_f).sort_values(
                    ascending=False)
                print(imp.head(10).to_string())


if __name__ == "__main__":
    main()
