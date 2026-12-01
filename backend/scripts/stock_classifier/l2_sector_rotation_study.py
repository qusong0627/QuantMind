#!/usr/bin/env python3
"""Intraday sector/industry big-money rotation features for the 5% target.

User example: in a weak market, if big money is entering banks, the model
should see that rotation and pick the stronger stocks inside the inflow
sector. Everything here is computed from the current minute's L2 snapshot
(plus backward-looking 5-minute changes); no daily MA20/technical filters.

Industry features (all stocks in the industry, not just the candidate pool):
  s_ind_ret / s_ind_breadth           industry mean return / up ratio
  s_ind_flow_large / flow_xlarge      industry large/xlarge net flow / amount
  s_ind_amt_mult                      industry amount / 5-day same-minute base
  s_ind_amt_share                     industry amount / market amount
  ranks across industries at the minute
  s_ind_ret_chg5 / flow_chg5          5-minute change

Train 2026-09-24..10-22 (15d), test 2026-10-26..11-06 (10d, labels to 11-05).
"""
from __future__ import annotations

import importlib.util
import json
import os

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

OUT = "/tmp/l2_sector_rotation_study.json"
CACHE = "/tmp/ind_flow_cache"
os.makedirs(CACHE, exist_ok=True)
EPS = 1e-9
SECTOR = ["s_ind_ret", "s_ind_breadth", "s_ind_flow_large", "s_ind_flow_xlarge",
          "s_ind_amt_mult", "s_ind_amt_share",
          "s_ind_ret_rank", "s_ind_flow_large_rank", "s_ind_amt_mult_rank",
          "s_ind_amt_share_rank", "s_ind_ret_chg5", "s_ind_flow_chg5"]


def build_ind_day(cal, day, inst) -> pd.DataFrame:
    p = f"{CACHE}/{day}.parquet"
    if os.path.exists(p):
        return pd.read_parquet(p)
    df = pd.read_parquet(
        f"{m.L2}/dt={day}/data.parquet",
        columns=["symbol", "time", "close", "amount",
                 "large_buy_amount", "large_sell_amount",
                 "xlarge_buy_amount", "xlarge_sell_amount"])
    df = df[df.amount > 0].copy()
    df["minute"] = df.time.dt.strftime("%H%M")
    prev = m.daily(m.prev_days(cal, day, 1)[0])["close"].to_dict()
    df["ret"] = df.close / df.symbol.map(prev) - 1
    df["industry"] = df.symbol.map(inst["rs_hyname"])
    base = m.build_base(cal, day)
    df = df.merge(base, on=["symbol", "minute"], how="left")
    df["large_net"] = df.large_buy_amount - df.large_sell_amount
    df["xlarge_net"] = df.xlarge_buy_amount - df.xlarge_sell_amount
    g = df.groupby(["minute", "industry"], sort=False).agg(
        s_ind_ret=("ret", "mean"),
        s_ind_breadth=("ret", lambda x: float((x > 0).mean())),
        ind_amt=("amount", "sum"),
        ind_base_amt=("base_amt", "sum"),
        ind_large_net=("large_net", "sum"),
        ind_xlarge_net=("xlarge_net", "sum"),
    ).reset_index()
    g["s_ind_flow_large"] = g.ind_large_net / (g.ind_amt + EPS)
    g["s_ind_flow_xlarge"] = g.ind_xlarge_net / (g.ind_amt + EPS)
    g["s_ind_amt_mult"] = g.ind_amt / (g.ind_base_amt + EPS)
    mkt_amt = g.groupby("minute")["ind_amt"].transform("sum")
    g["s_ind_amt_share"] = g.ind_amt / (mkt_amt + EPS)
    for col in ("s_ind_ret", "s_ind_flow_large", "s_ind_amt_mult",
                "s_ind_amt_share"):
        g[f"{col}_rank"] = g.groupby("minute")[col].rank(pct=True)
    g = g.sort_values(["industry", "minute"], kind="mergesort")
    gg = g.groupby("industry", sort=False)
    g["s_ind_ret_chg5"] = g.s_ind_ret - gg["s_ind_ret"].shift(5)
    g["s_ind_flow_chg5"] = g.s_ind_flow_large - gg["s_ind_flow_large"].shift(5)
    g["slot"] = g.minute.astype(int)
    keep = ["slot", "industry"] + SECTOR
    out = g[keep].copy()
    tmp = p + ".tmp"
    out.to_parquet(tmp, index=False)
    os.replace(tmp, p)
    return out


def attach_sector(df, cal, inst):
    out = []
    for day, g in df.groupby("day", sort=False):
        ind = build_ind_day(cal, day, inst)
        out.append(g.merge(ind, on=["slot", "industry"], how="left"))
    return pd.concat(out, ignore_index=True)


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
    print("[sector] building industry features ...", flush=True)
    tr = attach_sector(tr, cal, inst)
    te = attach_sector(te, cal, inst)
    print(f"[rows] train={len(tr):,} test={len(te):,} "
          f"train_base={tr.next_high_5.mean():.3%} "
          f"test_base={te.next_high_5.mean():.3%}", flush=True)

    result = {"train_days": train_days, "test": five.TEST,
              "train_base": float(tr.next_high_5.mean()),
              "test_base": float(te.next_high_5.mean()), "groups": {}}
    models = {}
    for name, feats in (("base", list(m.FEATURES)),
                        ("sector", list(m.FEATURES) + SECTOR)):
        print(f"\n=== {name} ({len(feats)} features) ===", flush=True)
        clf, reg = fit_feats(tr, feats)
        ev = evaluate(te, clf, feats)
        print(f"{name:6s} AUC={ev['auc']:.4f} p5={ev['p5']:.3f} "
              f"p10={ev['p10']:.3f} p20={ev['p20']:.3f} "
              f"ret5={ev['ret5']:+.2%} ret20={ev['ret20']:+.2%}")
        result["groups"][name] = {"n_features": len(feats), "metrics": ev}
        models[name] = (clf, reg, feats)

    clf, reg, feats = models["sector"]
    ptr = clf.predict_proba(
        tr[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0))[:, 1]
    p_min = float(np.quantile(ptr, 0.90))
    result["p_min"] = p_min
    print(f"[threshold] p90={p_min:.3f}")

    orig_score = age.score_day

    def score_sector(day, clf_, reg_, cal_, inst_):
        day_df, cand = sim.test_day_data(cal_, inst_, day)
        if cand.empty:
            return day_df, cand
        ind = build_ind_day(cal_, day, inst_)
        c = cand.merge(ind, on=["slot", "industry"], how="left")
        X = c[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        c = c.copy()
        c["p"] = clf_.predict_proba(X)[:, 1]
        c["pred_ret"] = reg_.predict(X)
        return day_df, c

    age.score_day = score_sector
    try:
        for buy_mode in ("mix", "ev"):
            eq, trades = five.simulate(
                five.TEST, (clf, reg), cal, inst, exit_mode="tp5_sent",
                buy_mode=buy_mode, p_min=p_min, tag=f"sector:{buy_mode}")
            sells = trades[trades.side == "SELL"]
            wr = five.window_returns(eq)
            v = {"cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
                 "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
                 "trades": int(len(sells)),
                 "win": float((sells.ret > 0).mean()) if len(sells) else None,
                 "avg_ret": float(sells.ret.mean()) if len(sells) else None,
                 "week_returns": wr}
            result["groups"]["sector"][f"portfolio_{buy_mode}"] = v
            print(f"[sector] {buy_mode}/tp5_sent: cum={v['cum']:+.2%} "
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
