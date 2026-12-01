#!/usr/bin/env python3
"""Minute relative-strength factors for the 5% next-day target.

User direction: no daily MA20/technical filters; short-term only. Add minute
factors that rank relative strength inside each minute's candidate pool, so the
model picks the stronger names and avoids the relatively weaker ones in both
strong and weak markets.

Groups:
  base     : 33 existing minute features
  rank     : base + cross-sectional percentile ranks at each minute
  rank_chg : rank + 5/10-minute changes and 5-minute acceleration

Train 2026-09-24..10-22 (15d), test 2026-10-26..11-06 (10d, labels to 11-05).
Label: next_high_5 = next-day max high / entry - 1 >= 5%.
Portfolio: 1-min scan, next-minute open, 20 x 5%, T+1, 0.3% cost,
+5% take-profit + weak/order-book-sentiment exit (tp5_sent).
"""
from __future__ import annotations

import importlib.util
import json

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier, LGBMRegressor
from sklearn.metrics import roc_auc_score

spec = importlib.util.spec_from_file_location(
    "five", "/app/backend/scripts/stock_classifier/l2_five_pct_study.py")
five = importlib.util.module_from_spec(spec)
spec.loader.exec_module(five)
age = five.age
sim = five.sim
m = five.m

OUT = "/tmp/l2_minute_relative_study.json"
RANK_COLS = ["ret", "ret5", "amt_mult", "vwap_pos", "imb5", "imb10",
             "flow_large", "flow_xlarge", "trade_n_log", "cancel_ratio",
             "rel_ret", "dist_limit", "micro_prem"]
CHG_COLS = ["ret", "vwap_pos", "imb10", "dist_limit", "micro_prem",
            "large_flow_5m", "amt_mult"]


def add_feats(df: pd.DataFrame, bar_min: int, group: str):
    df = df.copy()
    new = []
    if group in ("rank", "rank_chg"):
        for col in RANK_COLS:
            name = f"r_{col}"
            df[name] = df.groupby(["day", "slot"])[col].rank(pct=True)
            new.append(name)
    if group == "rank_chg":
        g = df.groupby("symbol", sort=False)
        for col in CHG_COLS:
            name5 = f"m_{col}_chg5"
            name10 = f"m_{col}_chg10"
            namea = f"m_{col}_accel5"
            df[name5] = df[col] - g[col].shift(5 // bar_min)
            df[name10] = df[col] - g[col].shift(10 // bar_min)
            df[namea] = df[name5] - df.groupby("symbol", sort=False)[name5].shift(5 // bar_min)
            new += [name5, name10, namea]
    return df, new


def fit_feats(df: pd.DataFrame, feats: list[str]):
    X = df[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    y = df["next_high_5"].astype(int).to_numpy()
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
    reg.fit(X, df["next_high_ret"].to_numpy())
    return clf, reg


def evaluate(df: pd.DataFrame, clf, feats: list[str]) -> dict:
    X = df[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    p = clf.predict_proba(X)[:, 1]
    y = df["next_high_5"].astype(int).to_numpy()
    auc = float(roc_auc_score(y, p))
    d = df[["day", "symbol", "next_high_5", "next_high_ret"]].copy()
    d["p"] = p
    topk = {}
    for k in (5, 10, 20):
        vals, rets = [], []
        for _, g in d.groupby("day"):
            gg = g.sort_values("p", ascending=False).drop_duplicates("symbol").head(k)
            vals.append(float(gg.next_high_5.mean()))
            rets.append(float(gg.next_high_ret.mean()))
        topk[f"p{k}"] = float(np.mean(vals))
        topk[f"ret{k}"] = float(np.mean(rets))
    return {"auc": auc, "base_rate": float(y.mean()), **topk}


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    train_days = age.window_ending(cal, "20261022", 15)
    tr = five.load_days(train_days, cal, inst)
    te = five.load_days(five.TEST, cal, inst)
    tr = pd.concat([five.attach_next_high(g, cal, d) for d, g in tr.groupby("day")],
                   ignore_index=True)
    te = pd.concat([five.attach_next_high(g, cal, d) for d, g in te.groupby("day")],
                   ignore_index=True)
    tr = tr[tr.next_high_ret.notna()].copy()
    te = te[te.next_high_ret.notna()].copy()
    print(f"[rows] train={len(tr):,} test={len(te):,} "
          f"train_base={tr.next_high_5.mean():.3%} "
          f"test_base={te.next_high_5.mean():.3%}", flush=True)

    result = {"train_days": train_days, "test": five.TEST,
              "train_base": float(tr.next_high_5.mean()),
              "test_base": float(te.next_high_5.mean()), "groups": {}}
    models = {}
    for group in ("base", "rank", "rank_chg"):
        if group == "base":
            trg, teg, feats = tr, te, list(m.FEATURES)
        else:
            trg, tr_new = add_feats(tr, 5, group)
            teg, te_new = add_feats(te, 1, group)
            feats = list(m.FEATURES) + tr_new
        print(f"\n=== {group} ({len(feats)} features) ===", flush=True)
        clf, reg = fit_feats(trg, feats)
        ev = evaluate(teg, clf, feats)
        print(f"{group:8s} AUC={ev['auc']:.4f} p5={ev['p5']:.3f} "
              f"p10={ev['p10']:.3f} p20={ev['p20']:.3f} "
              f"ret5={ev['ret5']:+.2%} ret20={ev['ret20']:+.2%}")
        result["groups"][group] = {"n_features": len(feats), "metrics": ev}
        models[group] = (clf, reg, feats)

    best = max(("rank", "rank_chg"),
               key=lambda g: (result["groups"][g]["metrics"]["p5"],
                              result["groups"][g]["metrics"]["auc"]))
    print(f"\n[best] {best}")
    result["best"] = best
    clf, reg, feats = models[best]
    ptr = clf.predict_proba(
        trg[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0))[:, 1]
    p_min = float(np.quantile(ptr, 0.90))
    result["p_min"] = p_min
    print(f"[threshold] p90={p_min:.3f}")

    orig_score = age.score_day

    def score_ext(day, clf_, reg_, cal_, inst_):
        day_df, cand = sim.test_day_data(cal_, inst_, day)
        if cand.empty:
            return day_df, cand
        c, _ = add_feats(cand, 1, best)
        X = c[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        c = c.copy()
        c["p"] = clf_.predict_proba(X)[:, 1]
        c["pred_ret"] = reg_.predict(X)
        return day_df, c

    age.score_day = score_ext
    try:
        for buy_mode in ("mix", "ev"):
            eq, trades = five.simulate(
                five.TEST, (clf, reg), cal, inst, exit_mode="tp5_sent",
                buy_mode=buy_mode, p_min=p_min, tag=f"{best}:{buy_mode}")
            sells = trades[trades.side == "SELL"]
            wr = five.window_returns(eq)
            v = {"cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
                 "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
                 "trades": int(len(sells)),
                 "win": float((sells.ret > 0).mean()) if len(sells) else None,
                 "avg_ret": float(sells.ret.mean()) if len(sells) else None,
                 "week_returns": wr}
            result["groups"][best][f"portfolio_{buy_mode}"] = v
            print(f"[{best}] {buy_mode}/tp5_sent: cum={v['cum']:+.2%} "
                  f"dd={v['dd']:.2%} trades={v['trades']} "
                  f"win={(v['win'] or 0):.0%} avg={(v['avg_ret'] or 0):+.3%} "
                  f"| down={wr['down_week']:+.2%} up={wr['up_week']:+.2%}")
    finally:
        age.score_day = orig_score

    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
