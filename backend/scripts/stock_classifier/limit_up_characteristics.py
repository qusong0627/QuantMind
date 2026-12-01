#!/usr/bin/env python3
"""What characterises stocks that limit-up today or tomorrow? Causal study.

Two prediction times:
1. same-day limit-up (touch): features from the PRIOR close (d-1);
2. next-day limit-up (touch): features from today's close (d).

Labels use the exchange limit price (10%/20%/30%, ST 5%) with PIT ST where
available. Features are 35 daily/L2-factor columns from l1_l2_factors.
Universe: price>=2, amount>0, listed>=15d, non-ST.

Output:
- event rates;
- univariate AUC / decile lift for each feature;
- LightGBM train 2022-2024 / test 2025-2026: AUC, precision@20/day, lift;
- feature importance (top 15).
"""
from __future__ import annotations

import os

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.metrics import roc_auc_score

FACT = "/data/quantdb/6_ml_datasets/l1_l2_factors"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
START, END = "20220101", "20261106"
TRAIN_END = "20241231"
FEATURES = [
    "mom_ret_5d", "mom_ret_20d", "mom_ma_gap_20", "tech_close_to_high_20",
    "tech_bb_pos", "mom_rsi_14", "mom_macd_hist", "vol_atr_14", "vol_std_20",
    "turn_1", "turn_ratio_1_5", "amt_ratio_1_5",
    "amt_ratio_5_20", "amt_z_20", "vol_amp_20",
    "flow_net_ratio", "flow_large_net", "flow_large_ratio",
    "micro_depth_imbalance_5", "micro_vpin_20",
    "micro_trade_buy_pressure",
    "ind_strength_20", "ind_netflow_rank_20", "concept_hot_score",
    "concept_leader_score",
    "fun_float_mv", "fun_mv_rank", "fun_pe", "fun_pb",
]


def limit_pct(sym, is_st):
    s = sym.split(".")[0]
    if s.startswith(("300", "301", "688", "689")):
        return 0.20
    if s.startswith(("4", "8", "92")):
        return 0.30
    return 0.05 if is_st else 0.10


def load_daily(cal):
    frames = []
    for d in cal:
        if not (START <= d <= END):
            continue
        p = f"{DAILY}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "open", "high", "low",
                                         "close", "volume", "amount"])
        df["day"] = d
        frames.append(df)
    return pd.concat(frames, ignore_index=True).sort_values(
        ["symbol", "day"], kind="mergesort")


def load_factors(cal):
    frames = []
    for d in cal:
        if not (START <= d <= END):
            continue
        p = f"{FACT}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "date"] + FEATURES)
        df["day"] = d
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


def main():
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    inst = pd.read_parquet(
        "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet",
        columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]).set_index("Symbol")
    st = pd.read_parquet("/data/quantdb/2_base_sector/st_pit/st_pit.parquet")
    st = st.rename(columns={"time": "day"})[["symbol", "day", "is_st"]]

    print("[load] daily ...", flush=True)
    df = load_daily(cal)
    df["is_st_cur"] = df.symbol.map(inst["IsSTGP"]).astype(str).eq("1")
    start = df.symbol.map(inst["J_start"])
    df["days_listed"] = (pd.to_datetime(df.day, format="%Y%m%d") -
                         pd.to_datetime(start, format="%Y%m%d",
                                        errors="coerce")).dt.days
    df = df.merge(st, on=["symbol", "day"], how="left")
    df["is_st"] = df["is_st"].fillna(df["is_st_cur"]).astype(bool)
    g = df.groupby("symbol", sort=False)
    df["prev_close"] = g["close"].shift(1)
    df["prev_day"] = g["day"].shift(1)
    df["limit_px"] = [
        round(p * (1 + limit_pct(s, st_)), 2)
        if np.isfinite(p) else np.nan
        for p, s, st_ in zip(df.prev_close, df.symbol, df.is_st)
    ]
    df["lu_touch"] = (df.high >= df.limit_px - 0.005).astype(float)
    df["lu_close"] = (df.close >= df.limit_px - 0.005).astype(float)
    df.loc[df.limit_px.isna(), ["lu_touch", "lu_close"]] = np.nan
    df["next_lu_touch"] = g["lu_touch"].shift(-1)
    df["next_lu_close"] = g["lu_close"].shift(-1)
    df["next3_lu_touch"] = g["lu_touch"].transform(
        lambda s: s.shift(-1).rolling(3, min_periods=1).max())
    df = df[(df.close >= 2) & (df.amount > 0) &
            (df.days_listed.fillna(0) >= 15) & (~df.is_st)].copy()
    print(f"[daily] rows={len(df):,} days={df.day.nunique()}", flush=True)

    print("[load] factors ...", flush=True)
    fac = load_factors(cal)
    print(f"[factors] rows={len(fac):,}", flush=True)

    # same-day: features from prior close
    f_prev = fac.rename(columns={"day": "prev_day"})
    df = df.merge(f_prev[["symbol", "prev_day"] + FEATURES],
                  on=["symbol", "prev_day"], how="left", suffixes=("", "_same"))
    # next-day: features from today's close
    df = df.merge(fac[["symbol", "day"] + FEATURES],
                  on=["symbol", "day"], how="left", suffixes=("", "_next"))
    for c in FEATURES:
        df[f"{c}_same"] = df[c] if f"{c}_same" not in df else df[f"{c}_same"]
        df[f"{c}_next"] = df[c] if f"{c}_next" not in df else df[f"{c}_next"]
    print(f"[merged] rows={len(df):,}", flush=True)

    def univariate(label, suffix):
        sub = df[df[label].notna()].copy()
        out = []
        for c in FEATURES:
            col = f"{c}_{suffix}"
            x = sub[col].replace([np.inf, -np.inf], np.nan)
            m = x.notna() & sub[label].notna()
            if m.sum() < 10000 or x[m].nunique() < 20:
                continue
            auc = roc_auc_score(sub.loc[m, label].astype(int), x[m])
            # decile lift
            q = pd.qcut(x[m], 10, labels=False, duplicates="drop")
            top = sub.loc[m][q == q.max()][label].mean()
            bot = sub.loc[m][q == q.min()][label].mean()
            out.append({"feature": c, "auc": auc,
                        "top_decile_rate": top, "bottom_decile_rate": bot,
                        "lift": top / max(bot, 1e-9)})
        return pd.DataFrame(out).sort_values("auc", key=lambda s: (s - 0.5).abs(),
                                             ascending=False)

    print("\n=== same-day limit-up touch: prior-close features ===")
    print(f"base rate={df.lu_touch.mean():.3%} n={df.lu_touch.notna().sum():,}")
    u1 = univariate("lu_touch", "same")
    print(u1.head(12).to_string(index=False))
    print("\n=== next-day limit-up touch: today-close features ===")
    print(f"base rate={df.next_lu_touch.mean():.3%} n={df.next_lu_touch.notna().sum():,}")
    u2 = univariate("next_lu_touch", "next")
    print(u2.head(12).to_string(index=False))
    print("\n=== next 3-day limit-up touch ===")
    print(f"base rate={df.next3_lu_touch.mean():.3%}")
    u3 = univariate("next3_lu_touch", "next")
    print(u3.head(12).to_string(index=False))

    # models
    for label, suffix, name in (("lu_touch", "same", "same-day"),
                                ("next_lu_touch", "next", "next-day")):
        cols = [f"{c}_{suffix}" for c in FEATURES]
        sub = df[df[label].notna()].copy()
        tr = sub[sub.day <= TRAIN_END]
        te = sub[sub.day > TRAIN_END]
        Xtr = tr[cols].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        Xte = te[cols].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        ytr = tr[label].astype(int)
        yte = te[label].astype(int)
        pos = int(ytr.sum()); neg = len(ytr) - pos
        clf = LGBMClassifier(n_estimators=250, learning_rate=0.05, num_leaves=31,
                             min_child_samples=300, subsample=0.8,
                             colsample_bytree=0.8,
                             scale_pos_weight=max(1.0, neg / max(pos, 1)),
                             random_state=7, n_jobs=8)
        clf.fit(Xtr, ytr)
        p = clf.predict_proba(Xte)[:, 1]
        auc = roc_auc_score(yte, p)
        te = te.copy(); te["p"] = p
        top = []
        for _, g in te.groupby("day"):
            gg = g.sort_values("p", ascending=False).drop_duplicates("symbol").head(20)
            top.append(gg[label].mean())
        print(f"\n=== model {name}: train<=2024 test>=2025 ===")
        print(f"base={yte.mean():.3%} AUC={auc:.4f} "
              f"precision@20/day={np.mean(top):.3%} "
              f"lift={np.mean(top)/max(yte.mean(),1e-9):.1f}x n_test={len(te):,}")
        imp = pd.Series(clf.feature_importances_, index=cols).sort_values(ascending=False)
        print(imp.head(15).to_string())

    df.to_parquet("/tmp/limit_up_characteristics.parquet", index=False)
    print("[saved] /tmp/limit_up_characteristics.parquet")


if __name__ == "__main__":
    main()
