#!/usr/bin/env python3
"""Add daily technical indicators to the 5% next-day target.

Hypothesis: in weak markets, stock selection needs prior-close trend /
relative-strength / volatility context, not just intraday microstructure.
All technicals use daily bars up to the PREVIOUS close (known before the
signal day opens) and are merged into the intraday candidate rows by
(day, symbol). No current-day daily bar is used.

Train 2026-09-24..10-22 (15d), test 2026-10-26..11-06 (10d, labels to 11-05).
Baseline: 5% target with the 33 intraday features (already measured:
mix/tp5_sent +3.55% full, down -4.57%, up +8.51%).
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

OUT = "/tmp/l2_technical_feature_study.json"
DAILY = f"{m.BASE}/1_kline_data/daily_unadjusted"
IDX = f"{m.BASE}/1_kline_data/index_daily"
EPS = 1e-9
TECH = [
    "t_ma20_dist", "t_ma60_dist", "t_ma_align", "t_ma20_slope5",
    "t_rsi6", "t_rsi12", "t_macd_hist", "t_ret20", "t_ret60",
    "t_boll_pctb", "t_boll_width", "t_atr14_pct",
    "t_dist_high20", "t_dist_high60",
    "t_vol_ratio5", "t_amt_ma20_log",
    "t_rs_index20", "t_rs_industry20",
]


def build_panel(cal, inst):
    days = [d for d in cal if "20251201" <= d <= "20261106"]
    frames = []
    for d in days:
        p = f"{DAILY}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "open", "high", "low",
                                         "close", "volume", "amount"])
        df["day"] = d
        frames.append(df)
    panel = pd.concat(frames, ignore_index=True)
    panel = panel.sort_values(["symbol", "day"], kind="mergesort")
    g = panel.groupby("symbol", sort=False)

    for n in (5, 10, 20, 60):
        panel[f"ma{n}"] = g["close"].transform(
            lambda s, n=n: s.rolling(n, min_periods=n).mean())
    panel["t_ma20_dist"] = panel.close / panel.ma20 - 1
    panel["t_ma60_dist"] = panel.close / panel.ma60 - 1
    panel["t_ma_align"] = ((panel.ma5 > panel.ma10).astype(int) +
                           (panel.ma10 > panel.ma20).astype(int) +
                           (panel.ma20 > panel.ma60).astype(int))
    panel["ma20_prev5"] = g["ma20"].shift(5)
    panel["t_ma20_slope5"] = panel.ma20 / panel.ma20_prev5 - 1

    delta = g["close"].diff()
    up = delta.clip(lower=0)
    dn = (-delta).clip(lower=0)
    for n in (6, 12):
        au = up.groupby(panel.symbol, sort=False).transform(
            lambda s, n=n: s.rolling(n, min_periods=n).mean())
        ad = dn.groupby(panel.symbol, sort=False).transform(
            lambda s, n=n: s.rolling(n, min_periods=n).mean())
        panel[f"t_rsi{n}"] = 100 - 100 / (1 + au / (ad + EPS))
    ema12 = g["close"].transform(lambda s: s.ewm(span=12, adjust=False).mean())
    ema26 = g["close"].transform(lambda s: s.ewm(span=26, adjust=False).mean())
    dif = ema12 - ema26
    dea = dif.groupby(panel.symbol, sort=False).transform(
        lambda s: s.ewm(span=9, adjust=False).mean())
    panel["t_macd_hist"] = (dif - dea) / (panel.close + EPS)
    panel["t_ret20"] = g["close"].pct_change(20)
    panel["t_ret60"] = g["close"].pct_change(60)

    std20 = g["close"].transform(lambda s: s.rolling(20, min_periods=20).std())
    panel["t_boll_pctb"] = ((panel.close - (panel.ma20 - 2 * std20)) /
                            (4 * std20 + EPS))
    panel["t_boll_width"] = 4 * std20 / (panel.ma20 + EPS)
    prev_close = g["close"].shift(1)
    tr = pd.concat([panel.high - panel.low,
                    (panel.high - prev_close).abs(),
                    (panel.low - prev_close).abs()], axis=1).max(axis=1)
    atr = tr.groupby(panel.symbol, sort=False).transform(
        lambda s: s.rolling(14, min_periods=14).mean())
    panel["t_atr14_pct"] = atr / (panel.close + EPS)
    hi20 = g["high"].transform(lambda s: s.rolling(20, min_periods=20).max())
    hi60 = g["high"].transform(lambda s: s.rolling(60, min_periods=60).max())
    panel["t_dist_high20"] = panel.close / hi20 - 1
    panel["t_dist_high60"] = panel.close / hi60 - 1
    vol_ma5 = g["volume"].transform(lambda s: s.rolling(5, min_periods=5).mean())
    panel["t_vol_ratio5"] = panel.volume / (vol_ma5 + EPS)
    amt_ma20 = g["amount"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    panel["t_amt_ma20_log"] = np.log1p(amt_ma20)

    # index-relative strength (CSI1000), prior close
    idx_rows = []
    for d in days:
        p = f"{IDX}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "close"])
        x = df[df.symbol == "000852.SH"]
        if len(x):
            idx_rows.append((d, float(x.close.iloc[0])))
    idx = pd.Series(dict(idx_rows)).sort_index()
    idx_ret20 = idx.pct_change(20)
    panel["idx_ret20"] = panel.day.map(idx_ret20)
    panel["t_rs_index20"] = panel.t_ret20 - panel.idx_ret20

    panel["industry"] = panel.symbol.map(inst["rs_hyname"])
    ind20 = panel.groupby(["day", "industry"], sort=False)["t_ret20"].transform("mean")
    panel["t_rs_industry20"] = panel.t_ret20 - ind20
    return panel


def attach_tech(df: pd.DataFrame, cal, panel: pd.DataFrame) -> pd.DataFrame:
    out = []
    for day, g in df.groupby("day", sort=False):
        prev = cal[cal.index(day) - 1]
        t = panel[panel.day == prev][["symbol"] + TECH]
        out.append(g.merge(t, on="symbol", how="left"))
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


def evaluate_feats(df: pd.DataFrame, clf, feats: list[str]) -> dict:
    X = df[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    p = clf.predict_proba(X)[:, 1]
    y = df["next_high_5"].astype(int).to_numpy()
    auc = float(roc_auc_score(y, p))
    d = df[["day", "symbol", "next_high_5"]].copy()
    d["p"] = p
    topk = {}
    for k in (5, 10, 20):
        vals = []
        for _, g in d.groupby("day"):
            gg = g.sort_values("p", ascending=False).drop_duplicates("symbol").head(k)
            vals.append(float(gg.next_high_5.mean()))
        topk[f"p{k}"] = float(np.mean(vals))
    return {"auc": auc, "base_rate": float(y.mean()), **topk}


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    print("[panel] building daily technicals ...", flush=True)
    panel = build_panel(cal, inst)
    print(f"[panel] rows={len(panel):,} days={panel.day.nunique()}", flush=True)

    train_days = age.window_ending(cal, "20261022", 15)
    tr = five.load_days(train_days, cal, inst)
    te = five.load_days(five.TEST, cal, inst)
    tr = pd.concat([five.attach_next_high(g, cal, d) for d, g in tr.groupby("day")],
                   ignore_index=True)
    te = pd.concat([five.attach_next_high(g, cal, d) for d, g in te.groupby("day")],
                   ignore_index=True)
    tr = tr[tr.next_high_ret.notna()].copy()
    te_lab = te[te.next_high_ret.notna()].copy()
    tr = attach_tech(tr, cal, panel)
    te_lab = attach_tech(te_lab, cal, panel)
    print(f"[rows] train={len(tr):,} test={len(te_lab):,} "
          f"train_base={tr.next_high_5.mean():.3%} "
          f"test_base={te_lab.next_high_5.mean():.3%}", flush=True)

    result = {"train_days": train_days, "test": five.TEST,
              "train_base": float(tr.next_high_5.mean()),
              "test_base": float(te_lab.next_high_5.mean()), "groups": {}}
    models = {}
    for name, feats in (("base", list(m.FEATURES)),
                        ("tech", list(m.FEATURES) + TECH)):
        print(f"\n=== {name} ({len(feats)} features) ===", flush=True)
        clf, reg = fit_feats(tr, feats)
        ev = evaluate_feats(te_lab, clf, feats)
        print(f"{name:4s} AUC={ev['auc']:.4f} p5={ev['p5']:.3f} "
              f"p10={ev['p10']:.3f} p20={ev['p20']:.3f} base={ev['base_rate']:.3f}")
        result["groups"][name] = {"n_features": len(feats), "metrics": ev}
        models[name] = (clf, reg, feats)

    # portfolio for the technical model, best-known 5% exit (mix + tp5_sent)
    clf, reg, feats = models["tech"]
    orig_score = age.score_day

    def score_tech(day, clf_, reg_, cal_, inst_):
        day_df, cand = sim.test_day_data(cal_, inst_, day)
        if cand.empty:
            return day_df, cand
        prev = cal_[cal_.index(day) - 1]
        t = panel[panel.day == prev][["symbol"] + TECH]
        c = cand.merge(t, on="symbol", how="left")
        X = c[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        c = c.copy()
        c["p"] = clf_.predict_proba(X)[:, 1]
        c["pred_ret"] = reg_.predict(X)
        return day_df, c

    age.score_day = score_tech
    try:
        ptr = clf.predict_proba(
            tr[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0))[:, 1]
        p_min = float(np.quantile(ptr, 0.90))
        result["p_min"] = p_min
        print(f"[threshold] p90={p_min:.3f}")
        for buy_mode in ("mix", "ev"):
            eq, trades = five.simulate(
                five.TEST, (clf, reg), cal, inst, exit_mode="tp5_sent",
                buy_mode=buy_mode, p_min=p_min, tag=f"tech:{buy_mode}")
            sells = trades[trades.side == "SELL"]
            wr = five.window_returns(eq)
            v = {"cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
                 "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
                 "trades": int(len(sells)),
                 "win": float((sells.ret > 0).mean()) if len(sells) else None,
                 "avg_ret": float(sells.ret.mean()) if len(sells) else None,
                 "week_returns": wr}
            result["groups"]["tech"][f"portfolio_{buy_mode}"] = v
            print(f"[tech] {buy_mode}/tp5_sent: cum={v['cum']:+.2%} "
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
