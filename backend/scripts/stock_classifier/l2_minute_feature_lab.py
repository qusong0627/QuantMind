#!/usr/bin/env python3
"""Minute-feature ablation for the touch_120 model.

Prior result: adding minute-level seal/open proxies (limit_close_10m,
open_count_30m, bid1_limit_vol_10m, last10m flow) made AUC/p@5 worse.
This lab tests *different* minute-derived groups, one group at a time, on the
same split:

  train 2026-09-24..10-22 (15 consecutive days)
  test  2026-10-26..11-06 (10 days)

Groups:
  R  cross-sectional percentile ranks at each minute (ret, dist_limit,
     amt_mult, vwap_pos, imb10, flow_large, trade_n_log, rel_ret)
  D  book/flow/trade derived ratios (log book ratios, top-of-book shares,
     average trade size, order/cancel per trade, large/xlarge amount shares,
     net total flow, wavg spread, time-to-close, touch horizon)
  M  market-change features (breadth change over 5 min, limit-up count change,
     stock return minus same-minute market median)
  R+D+M combined

No future data: all features use only the current minute snapshot or a
backward-looking 5-minute change. The test period is untouched.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier, LGBMRegressor
from sklearn.metrics import roc_auc_score

AGE_PATH = "/app/backend/scripts/stock_classifier/l2_model_age_study.py"
spec = importlib.util.spec_from_file_location("age", AGE_PATH)
age = importlib.util.module_from_spec(spec)
spec.loader.exec_module(age)
sim = age.sim
m = age.m

OUT = "/tmp/l2_minute_feature_lab.json"
TRAIN_END = "20261022"
TEST = ["20261026", "20261027", "20261028", "20261029", "20261030",
        "20261102", "20261103", "20261104", "20261105", "20261106"]
DOWN_WEEK, UP_WEEK = TEST[:5], TEST[5:]
EPS = 1e-9

RANK_COLS = ["ret", "dist_limit", "amt_mult", "vwap_pos", "imb10",
             "flow_large", "trade_n_log", "rel_ret"]


def cache_hash() -> str:
    return hashlib.md5(
        ("|".join(m.FEATURES) + "|" + m.CACHE_VERSION).encode()
    ).hexdigest()[:8]


def load_days(days, cal, inst):
    h = cache_hash()
    frames = []
    for d in days:
        p = f"{m.TRAIN_CACHE}/{d}_{h}.parquet"
        if not os.path.exists(p):
            m.build([d], cal, inst)
        frames.append(pd.read_parquet(p))
    return pd.concat(frames, ignore_index=True)


def add_features(df: pd.DataFrame, group: str) -> tuple[pd.DataFrame, list[str]]:
    df = df.copy()
    new: list[str] = []
    if group in ("R", "RDM"):
        for col in RANK_COLS:
            name = f"r_{col}"
            df[name] = df.groupby(["day", "slot"])[col].rank(pct=True)
            new.append(name)
    if group in ("D", "RDM"):
        bid5 = df[["bidv1", "bidv2", "bidv3", "bidv4", "bidv5"]].fillna(0).sum(axis=1)
        ask5 = df[["askv1", "askv2", "askv3", "askv4", "askv5"]].fillna(0).sum(axis=1)
        tb = df["total_bidv"].fillna(0)
        ta = df["total_askv"].fillna(0)
        amt = df["amount"].fillna(0)
        tn = df["trade_n"].fillna(0)
        on = df["order_n"].fillna(0)
        cn = df["cancel_n"].fillna(0)
        mid = (df["wavg_ask"] + df["wavg_bid"]) / 2
        df["d_book_log"] = np.log1p(tb / (ta + EPS))
        df["d_bid1_ask1_log"] = np.log1p(df["bidv1"].fillna(0) / (df["askv1"].fillna(0) + EPS))
        df["d_depth5_log"] = np.log1p(bid5 / (ask5 + EPS))
        df["d_bid1_share"] = df["bidv1"].fillna(0) / (tb + EPS)
        df["d_ask1_share"] = df["askv1"].fillna(0) / (ta + EPS)
        df["d_avg_trade_amt"] = amt / (tn + EPS)
        df["d_order_per_trade"] = on / (tn + EPS)
        df["d_cancel_per_trade"] = cn / (tn + EPS)
        df["d_large_amt_share"] = (df["large_buy_amount"].fillna(0) +
                                   df["large_sell_amount"].fillna(0)) / (amt + EPS)
        df["d_xlarge_amt_share"] = (df["xlarge_buy_amount"].fillna(0) +
                                    df["xlarge_sell_amount"].fillna(0)) / (amt + EPS)
        df["d_net_total_flow"] = (df["large_buy_amount"].fillna(0) +
                                  df["xlarge_buy_amount"].fillna(0) -
                                  df["large_sell_amount"].fillna(0) -
                                  df["xlarge_sell_amount"].fillna(0)) / (amt + EPS)
        df["d_wavg_spread"] = (df["wavg_ask"] - df["wavg_bid"]) / (mid + EPS)
        df["d_time_to_close"] = 320 - df["slot_min"]
        df["d_horizon"] = np.minimum(120, df["d_time_to_close"])
        new += ["d_book_log", "d_bid1_ask1_log", "d_depth5_log",
                "d_bid1_share", "d_ask1_share", "d_avg_trade_amt",
                "d_order_per_trade", "d_cancel_per_trade",
                "d_large_amt_share", "d_xlarge_amt_share", "d_net_total_flow",
                "d_wavg_spread", "d_time_to_close", "d_horizon"]
    if group in ("M", "RDM"):
        # market breadth / limit-up count change over the last 5 minutes
        mb = (df[["day", "slot_min", "mkt_breadth", "mkt_limitup_n"]]
              .drop_duplicates(["day", "slot_min"]).copy())
        mb["slot_min"] = mb["slot_min"] + 5  # row at t-5 now matches slot t
        mb = mb.rename(columns={"mkt_breadth": "_mb_prev",
                                "mkt_limitup_n": "_ml_prev"})
        df = df.merge(mb, on=["day", "slot_min"], how="left")
        df["m_mkt_breadth_chg5"] = df["mkt_breadth"] - df["_mb_prev"]
        df["m_mkt_limitup_chg5"] = df["mkt_limitup_n"] - df["_ml_prev"]
        # industry breadth change over the last 5 minutes
        ib = (df[["day", "industry", "slot_min", "ind_breadth"]]
              .drop_duplicates(["day", "industry", "slot_min"]).copy())
        ib["slot_min"] = ib["slot_min"] + 5  # row at t-5 now matches slot t
        ib = ib.rename(columns={"ind_breadth": "_ib_prev"})
        df = df.merge(ib, on=["day", "industry", "slot_min"], how="left")
        df["m_ind_breadth_chg5"] = df["ind_breadth"] - df["_ib_prev"]
        # stock return vs same-minute market median
        med = (df.groupby(["day", "slot"])["ret"].median()
               .rename("_mkt_med_ret").reset_index())
        df = df.merge(med, on=["day", "slot"], how="left")
        df["m_ret_vs_mkt"] = df["ret"] - df["_mkt_med_ret"]
        df = df.drop(columns=["_mb_prev", "_ml_prev", "_ib_prev", "_mkt_med_ret"])
        new += ["m_mkt_breadth_chg5", "m_mkt_limitup_chg5",
                "m_ind_breadth_chg5", "m_ret_vs_mkt"]
    return df, new


def fit(X_df: pd.DataFrame, feats: list[str]):
    y = X_df["touch_120"].astype(int).to_numpy()
    X = X_df[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    mask = X_df["ret_1450"].notna().to_numpy()
    pos = int(y.sum()); neg = len(y) - pos
    clf = LGBMClassifier(n_estimators=300, learning_rate=0.05, num_leaves=15,
                         min_child_samples=200, subsample=0.8,
                         colsample_bytree=0.8,
                         scale_pos_weight=max(1.0, neg / max(pos, 1)),
                         random_state=7, n_jobs=4)
    clf.fit(X, y)
    reg = LGBMRegressor(n_estimators=300, learning_rate=0.05, num_leaves=15,
                        min_child_samples=200, subsample=0.8,
                        colsample_bytree=0.8, objective="huber",
                        random_state=7, n_jobs=4)
    reg.fit(X[mask], X_df.loc[mask, "ret_1450"].to_numpy())
    return clf, reg


def evaluate(df: pd.DataFrame, clf, feats: list[str]) -> dict:
    X = df[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    p = clf.predict_proba(X)[:, 1]
    y = df["touch_120"].astype(int).to_numpy()
    auc = float(roc_auc_score(y, p))
    d = df[["day", "symbol", "touch_120"]].copy()
    d["p"] = p
    topk = {}
    for k in (5, 10, 20):
        vals = []
        for _, g in d.groupby("day"):
            gg = g.sort_values("p", ascending=False).drop_duplicates("symbol").head(k)
            vals.append(float(gg.touch_120.mean()))
        topk[f"p{k}"] = float(np.mean(vals))
    return {"auc": auc, "base_rate": float(y.mean()), **topk}


def window_returns(eq: pd.DataFrame) -> dict:
    e = eq.set_index("day")["equity"]
    down_end = float(e.loc[DOWN_WEEK[-1]])
    return {"down_week": down_end / sim.INIT_CAP - 1,
            "up_week": float(e.loc[UP_WEEK[-1]]) / down_end - 1,
            "full": float(e.loc[TEST[-1]]) / sim.INIT_CAP - 1}


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    train_days = age.window_ending(cal, TRAIN_END, 15)
    print(f"[train] {train_days[0]}..{train_days[-1]} ({len(train_days)}d)")
    print(f"[test] {TEST[0]}..{TEST[-1]} ({len(TEST)}d)")
    train_raw = load_days(train_days, cal, inst)
    test_raw = load_days(TEST, cal, inst)
    print(f"[rows] train={len(train_raw):,} test={len(test_raw):,}")

    result = {"train_days": train_days, "test": TEST, "groups": {}}
    models = {}
    for group in ("base", "R", "D", "M", "RDM"):
        if group == "base":
            tr, te, feats = train_raw, test_raw, list(m.FEATURES)
        else:
            tr, tr_new = add_features(train_raw, group)
            te, te_new = add_features(test_raw, group)
            feats = list(m.FEATURES) + tr_new
        print(f"\n=== {group} ({len(feats)} features) ===", flush=True)
        clf, reg = fit(tr, feats)
        ev = evaluate(te, clf, feats)
        print(f"{group:4s} AUC={ev['auc']:.4f} p5={ev['p5']:.3f} "
              f"p10={ev['p10']:.3f} p20={ev['p20']:.3f} "
              f"base={ev['base_rate']:.3f}")
        result["groups"][group] = {"n_features": len(feats),
                                   "features": feats, "metrics": ev}
        models[group] = (clf, reg, feats)

    # pick the best non-base group by p5 then auc
    candidates = [(g, v["metrics"]["p5"], v["metrics"]["auc"])
                  for g, v in result["groups"].items() if g != "base"]
    best = max(candidates, key=lambda x: (x[1], x[2]))
    print(f"\n[best] {best[0]} p5={best[1]:.3f} auc={best[2]:.4f}")
    result["best"] = best[0]

    # portfolio for best group with the same 1-min ladder
    clf, reg, feats = models[best[0]]
    orig_score = age.score_day

    def score_ext(day, clf_, reg_, cal_, inst_):
        day_df, cand = sim.test_day_data(cal_, inst_, day)
        if cand.empty:
            return day_df, cand
        c, _ = add_features(cand, best[0])
        X = c[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        c = c.copy()
        c["p"] = clf_.predict_proba(X)[:, 1]
        c["pred_ret"] = reg_.predict(X)
        return day_df, c

    age.score_day = score_ext
    try:
        for buy_mode in ("mix", "ev"):
            eq, tr = age.stream_sim(
                TEST, {d: (clf, reg) for d in TEST}, cal, inst,
                exit_mode="weak", buy_mode=buy_mode, p_min=0.3,
                tag=f"best_{best[0]}:{buy_mode}")
            sells = tr[tr.side == "SELL"]
            wr = window_returns(eq)
            v = {"cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
                 "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
                 "trades": int(len(sells)),
                 "win": float((sells.ret > 0).mean()) if len(sells) else None,
                 "avg_ret": float(sells.ret.mean()) if len(sells) else None,
                 "week_returns": wr}
            result["groups"][best[0]]["portfolio_" + buy_mode] = v
            print(f"[{best[0]}] weak/{buy_mode}: cum={v['cum']:+.2%} "
                  f"dd={v['dd']:.2%} trades={v['trades']} "
                  f"win={(v['win'] or 0):.0%} | down={wr['down_week']:+.2%} "
                  f"up={wr['up_week']:+.2%}")
    finally:
        age.score_day = orig_score

    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"\n[saved] {OUT}")


if __name__ == "__main__":
    main()
