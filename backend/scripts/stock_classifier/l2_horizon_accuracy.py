#!/usr/bin/env python3
"""Horizon-label + seal-dynamics accuracy study.

Compare labels: touch within 30/60/120 minutes vs seal-by-close.
Compare feature sets: base 30 features vs base + seal dynamics (limit queue,
open-count, bid-at-limit, last-10m flow).
Train LGBM classifier, walk-forward; report AUC and precision@K/day.

Historical data: l2_min1 2026-01..11; this run uses 10-day train + 5-day test.
"""
from __future__ import annotations
import importlib.util
import os
import sys
import numpy as np
import pandas as pd

def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod

m = load_mod("sealmod", "/app/backend/scripts/stock_classifier/l2_seal_model_validate.py")
sim = load_mod("sim", "/app/backend/scripts/stock_classifier/l2_portfolio_sim.py")
from lightgbm import LGBMClassifier
from sklearn.metrics import roc_auc_score

CACHE = "/tmp/horizon_cache"
os.makedirs(CACHE, exist_ok=True)
SLOTS = ["0945", "1015", "1045", "1115", "1315", "1345", "1415"]
BASE_FEATURES = list(m.FEATURES)
EXTRA = ["limit_close_10m", "open_count_30m", "touch_count_30m",
         "bid1_limit_vol_10m", "bid1_at_limit_now", "askv1_at_limit_now",
         "buy_ratio_10m", "large_flow_10m", "dist_limit_min_30m", "ret10m"]
ALL_FEATURES = BASE_FEATURES + EXTRA
COST = 0.003


def add_dynamics(day_df):
    g = day_df.groupby("symbol", sort=False)
    lim = day_df.limit_px
    at = (day_df.high >= lim - 0.005)
    close_at = (day_df.close >= lim - 0.005)
    open_at = at & ~close_at
    bid_at = (day_df.limit_px - day_df.bid1).abs() < 0.005
    day_df["_at"] = at.astype(int); day_df["_open_at"] = open_at.astype(int)
    day_df["_close_at"] = close_at.astype(int)
    day_df["_bid_at"] = bid_at.astype(int)
    day_df["_bidv_limit"] = np.where(bid_at, day_df.bidv1.fillna(0), 0.0)
    day_df["_buy"] = day_df.buy_amount.fillna(0); day_df["_sell"] = day_df.sell_amount.fillna(0)
    day_df["_lb"] = day_df.large_buy_amount.fillna(0); day_df["_ls"] = day_df.large_sell_amount.fillna(0)
    for src, dst, n in (("_at", "touch_count_30m", 30), ("_open_at", "open_count_30m", 30),
                        ("_close_at", "limit_close_10m", 10), ("_buy", "buy_amt_10m", 10),
                        ("_sell", "sell_amt_10m", 10), ("_lb", "lb_10m", 10), ("_ls", "ls_10m", 10)):
        day_df[dst] = g[src].transform(lambda s, n=n: s.rolling(n, min_periods=1).sum())
    day_df["bid1_limit_vol_10m"] = g["_bidv_limit"].transform(lambda s: s.rolling(10, min_periods=1).max())
    day_df["bid1_at_limit_now"] = day_df["_bid_at"]
    day_df["askv1_at_limit_now"] = np.where(bid_at, day_df.askv1.fillna(0), 0.0)
    day_df["buy_ratio_10m"] = day_df["buy_amt_10m"] / (day_df["buy_amt_10m"] + day_df["sell_amt_10m"] + 1e-9)
    day_df["large_flow_10m"] = (day_df["lb_10m"] - day_df["ls_10m"]) / (day_df["lb_10m"] + day_df["ls_10m"] + 1e-9)
    day_df["dist_limit_min_30m"] = g["dist_limit"].transform(lambda s: s.rolling(30, min_periods=1).min())
    day_df["ret10m"] = day_df.close / g["close"].shift(10) - 1
    return day_df


def build_day(cal, day, inst):
    base = m.build_base(cal, day)
    day_df = m.load_day(cal, day, inst, base)
    day_df = add_dynamics(day_df)
    cands = m.day_candidates(day_df, day)
    cands = cands[cands.slot.astype(str).isin(SLOTS)].copy()
    if cands.empty:
        return None
    prices = sim.day_prices(day_df)
    groups = {s: g.sort_values("minute_i") for s, g in day_df.groupby("symbol", sort=False)}
    rows = []
    for _, x in cands.iterrows():
        s = x.symbol; slot = int(x.slot); g = groups.get(s)
        if g is None: continue
        mi = g.minute_i.to_numpy(); hi = g.high.to_numpy(); cl = g.close.to_numpy(); lim = float(g.limit_px.iloc[0])
        entry = sim.next_open(prices[s], slot)
        if not np.isfinite(entry) or entry <= 0: continue
        fut = mi > slot
        def touch(n):
            m2 = fut & (mi <= slot + n)
            return bool((hi[m2] >= lim - 0.005).any()) if m2.any() else False
        row = {"day": day, "symbol": s, "slot": slot, "entry": entry,
               "touch_30": touch(30), "touch_60": touch(60), "touch_120": touch(120),
               "seal_close": bool(float(cl[-1]) >= lim - 0.005)}
        for f in ALL_FEATURES:
            row[f] = x.get(f, np.nan)
        rows.append(row)
    return pd.DataFrame(rows)


def load_or_build(cal, inst, days):
    frames = []
    for day in days:
        p = f"{CACHE}/{day}.parquet"
        if os.path.exists(p):
            frames.append(pd.read_parquet(p)); continue
        print(f"[cache] {day}", flush=True)
        df = build_day(cal, day, inst)
        if df is None or df.empty: continue
        df.to_parquet(p, index=False)
        frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def precision_at_k(test, label, feature_set, k):
    preds = []
    for day, g in test.groupby("day"):
        X = g[feature_set].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        g = g.copy(); g["p"] = test.model_pred.loc[g.index]
        top = g.nlargest(k, "p")
        preds.append(top[label].mean())
    return float(np.mean(preds)) if preds else np.nan


def run(train_days, test_days, cal, inst):
    tr = load_or_build(cal, inst, train_days)
    te = load_or_build(cal, inst, test_days)
    if tr.empty or te.empty:
        print("empty cache"); return
    print(f"train rows={len(tr)} test rows={len(te)}", flush=True)
    for label in ("touch_30", "touch_60", "touch_120", "seal_close"):
        for fname, feats in (("base", BASE_FEATURES), ("base+dyn", ALL_FEATURES)):
            Xtr = tr[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
            ytr = tr[label].astype(int).to_numpy()
            pos = int(ytr.sum()); neg = len(ytr) - pos
            clf = LGBMClassifier(n_estimators=300, learning_rate=0.05, num_leaves=15,
                                 min_child_samples=200, subsample=0.8, colsample_bytree=0.8,
                                 scale_pos_weight=max(1.0, neg / max(pos, 1)), random_state=7, n_jobs=4)
            clf.fit(Xtr, ytr)
            Xte = te[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
            p = clf.predict_proba(Xte)[:, 1]
            te2 = te.copy(); te2["p"] = p
            yte = te[label].astype(int).to_numpy()
            auc = roc_auc_score(yte, p) if len(set(yte)) > 1 else np.nan
            prec = {}
            for k in (5, 10, 20, 50):
                vals = []
                for day, g in te2.groupby("day"):
                    top = g.nlargest(k, "p")
                    vals.append(top[label].mean())
                prec[k] = float(np.mean(vals)) if vals else np.nan
            print(f"{label:10s} {fname:8s} auc={auc:.3f} "
                  f"p@5={prec[5]:.3f} p@10={prec[10]:.3f} p@20={prec[20]:.3f} p@50={prec[50]:.3f}", flush=True)


if __name__ == "__main__":
    train = sys.argv[1].split(",") if len(sys.argv) > 1 else [
        "20261016","20261019","20261020","20261021","20261022","20261023",
        "20261026","20261027","20261028","20261029"]
    test = sys.argv[2].split(",") if len(sys.argv) > 2 else [
        "20261102","20261103","20261104","20261105","20261106"]
    cal = m.cal_days()
    inst = pd.read_parquet(m.INST, columns=["Symbol","rs_hyname","J_start","IsSTGP"]).set_index("Symbol")
    run(train, test, cal, inst)
