#!/usr/bin/env python3
"""3-month walk-forward for the touch_120 defensive model (fallback check).

Same blocks/test span as the 5% walk-forward:
- test 2026-08-03..11-06, 5-day blocks, retrain on the trailing 15 days ending
  2 days before each block;
- label touch_120, features m.FEATURES, LightGBM classifier + ret_1450
  regressor;
- buy mix: p >= 0.3, rank by predicted ret_1450; exit weak/14:50; 20 x 5%,
  T+1, 0.3% cost;
- continuous portfolio across blocks, monthly vs CSI1000, AUC/p@5.
The 1-minute test caches were already built by the 5% walk-forward.
"""
from __future__ import annotations

import importlib.util
import json
import os

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

spec = importlib.util.spec_from_file_location(
    "five", "/app/backend/scripts/stock_classifier/l2_five_pct_study.py")
five = importlib.util.module_from_spec(spec)
spec.loader.exec_module(five)
age = five.age
sim = five.sim
m = five.m

OUT = "/tmp/l2_touch120_walkforward.json"
START, END = "20260803", "20261106"
TRAIN_DAYS = 15
BLOCK = 5
P_MIN = 0.3
IDX = f"{m.BASE}/1_kline_data/index_daily"


def index_monthly(cal):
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
    out = {}
    for month, g in s.groupby(s.index.str[:6]):
        i = s.index.get_loc(g.index[0])
        prev = float(s.iloc[i - 1]) if i > 0 else float(g.iloc[0])
        out[month] = float(g.iloc[-1] / prev - 1)
    return out


def eval_touch(df: pd.DataFrame, clf) -> dict:
    X = df[m.FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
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


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    days = [d for d in cal if START <= d <= END]
    blocks = [days[i:i + BLOCK] for i in range(0, len(days), BLOCK)]
    print(f"[plan] {days[0]}..{days[-1]} {len(days)}d, {len(blocks)} blocks",
          flush=True)

    model_for_day = {}
    block_rows = []
    for bi, block in enumerate(blocks):
        last = cal[cal.index(block[0]) - 2]
        tr_days = age.window_ending(cal, last, TRAIN_DAYS)
        clf, reg = sim.train_model(
            tr_days, cal, inst, family="lgb", label_mode="touch120",
            ret_col="ret_1450")
        for d in block:
            model_for_day[d] = (clf, reg)
        te = five.load_days(block, cal, inst)
        ev = eval_touch(te, clf) if len(te) else {}
        row = {"block": bi, "start": block[0], "end": block[-1],
               "train_start": tr_days[0], "train_end": tr_days[-1],
               "auc": ev.get("auc"), "p5": ev.get("p5"),
               "p20": ev.get("p20"), "base": ev.get("base_rate")}
        block_rows.append(row)
        print(f"b{bi:02d} {block[0]}..{block[-1]} train={tr_days[0]}..{tr_days[-1]} "
              f"AUC={row['auc']:.3f} p5={row['p5']:.3f} p20={row['p20']:.3f}",
              flush=True)

    print("\n[sim] continuous portfolio ...", flush=True)
    eq, trades = age.stream_sim(
        days, model_for_day, cal, inst, exit_mode="weak", buy_mode="mix",
        p_min=P_MIN, tag="touch120_wf")
    eq["month"] = eq.day.str[:6]
    sells = trades[trades.side == "SELL"].copy()
    sells["month"] = sells.day.str[:6]
    bench = index_monthly(cal)

    monthly = []
    prev_eq = sim.INIT_CAP
    for month, g in eq.groupby("month"):
        end_eq = float(g.equity.iloc[-1])
        ret = end_eq / prev_eq - 1
        s = sells[sells.month == month]
        monthly.append({"month": month, "ret": ret,
                        "bench": bench.get(month),
                        "excess": ret - bench.get(month, 0.0),
                        "trades": int(len(s)),
                        "win": float((s.ret > 0).mean()) if len(s) else None})
        prev_eq = end_eq
        print(f"{month}: strat={ret:+.2%} bench={bench.get(month,0.0):+.2%} "
              f"excess={ret-bench.get(month,0.0):+.2%} trades={len(s)} "
              f"win={(s.ret>0).mean() if len(s) else 0:.0%}")

    result = {"start": START, "end": END, "train_days": TRAIN_DAYS,
              "block": BLOCK, "blocks": block_rows, "monthly": monthly,
              "total": {"cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
                        "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
                        "trades": int(len(sells)),
                        "win": float((sells.ret > 0).mean()) if len(sells) else None}}
    print(f"\nTOTAL cum={result['total']['cum']:+.2%} "
          f"dd={result['total']['dd']:.2%} trades={result['total']['trades']} "
          f"win={result['total']['win']:.0%}")
    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
