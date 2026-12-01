#!/usr/bin/env python3
"""Down-week overlays on top of the consec-15 touch_120 model.

The user's point: every tested configuration loses money in the down week on
an absolute basis. This script tests two portfolio-level overlays that do not
touch stock selection:

1. Causal regime gate: block NEW buys on days where the previous CSI1000 close
   is below MA20 and the trailing return condition holds. Existing positions
   are still sold by the normal weak/14:50 rule.
2. Index hedge (rough): short CSI1000 notional h x capital, daily rebalanced;
   hedged_ret = strategy_ret - h * index_ret. Basis/margin/roll costs excluded.

All decisions use information available before the day opens. Test period is
the same last half month 2026-10-26..11-06.
"""
from __future__ import annotations

import importlib.util
import json

import pandas as pd

AGE_PATH = "/app/backend/scripts/stock_classifier/l2_model_age_study.py"
spec = importlib.util.spec_from_file_location("age", AGE_PATH)
age = importlib.util.module_from_spec(spec)
spec.loader.exec_module(age)
sim = age.sim
m = age.m

OUT = "/tmp/l2_down_week_overlay.json"
IDX = "/data/quantdb/1_kline_data/index_daily"
TEST = ["20261026", "20261027", "20261028", "20261029", "20261030",
        "20261102", "20261103", "20261104", "20261105", "20261106"]
DOWN_WEEK, UP_WEEK = TEST[:5], TEST[5:]


def index_series(symbol="000852.SH") -> pd.Series:
    days = m.cal_days()
    rows = []
    import os
    for d in days:
        p = f"{IDX}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "close"])
        x = df[df.symbol == symbol]
        if len(x):
            rows.append((d, float(x.close.iloc[0])))
    return pd.Series(dict(rows)).sort_index()


def gate_sets(cal, idx: pd.Series) -> dict:
    ma20 = idx.rolling(20).mean()
    r5 = idx.pct_change(5)
    r20 = idx.pct_change(20)

    def prev_day(d):
        i = cal.index(d)
        return cal[i - 1]

    gates = {"none": set(), "ma20": set(), "ma20_r5": set(),
             "ma20_r20": set(), "ma20_r5_r20": set()}
    for d in TEST:
        p = prev_day(d)
        above = idx[p] > ma20[p]
        g5 = r5[p] < -0.02
        g20 = r20[p] < -0.05
        gates["ma20"].add(d) if not above else None
        gates["ma20_r5"].add(d) if (not above and g5) else None
        gates["ma20_r20"].add(d) if (not above and g20) else None
        gates["ma20_r5_r20"].add(d) if (not above and g5 and g20) else None
    return gates


def window_returns(eq: pd.DataFrame) -> dict:
    e = eq.set_index("day")["equity"]
    down_end = float(e.loc[DOWN_WEEK[-1]])
    return {"down_week": down_end / sim.INIT_CAP - 1,
            "up_week": float(e.loc[UP_WEEK[-1]]) / down_end - 1,
            "full": float(e.loc[TEST[-1]]) / sim.INIT_CAP - 1}


def hedge_curve(eq: pd.DataFrame, idx: pd.Series, cal, h: float) -> dict:
    """Daily-rebalanced short index overlay, no basis/costs."""
    rets = []
    for i, d in enumerate(TEST):
        prev = float(eq.equity.iloc[i - 1]) if i else sim.INIT_CAP
        sr = float(eq.equity.iloc[i]) / prev - 1
        p = cal[cal.index(d) - 1]
        ir = float(idx[d]) / float(idx[p]) - 1
        rets.append(sr - h * ir)
    eqh = 1.0
    curve = []
    for d, r in zip(TEST, rets):
        eqh *= 1 + r
        curve.append({"day": d, "equity": sim.INIT_CAP * eqh})
    e = pd.Series({x["day"]: x["equity"] for x in curve})
    down_end = float(e.loc[DOWN_WEEK[-1]])
    return {"down_week": down_end / sim.INIT_CAP - 1,
            "up_week": float(e.loc[UP_WEEK[-1]]) / down_end - 1,
            "full": float(e.loc[TEST[-1]]) / sim.INIT_CAP - 1}


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    train_days = age.window_ending(cal, "20261022", 15)
    print(f"[train] {train_days[0]}..{train_days[-1]} ({len(train_days)}d)", flush=True)
    model = age.train(train_days, cal, inst, "consec15")

    idx = index_series()
    gates = gate_sets(cal, idx)
    for name, days in gates.items():
        print(f"[gate] {name:12s} blocked={sorted(days)}", flush=True)

    result = {"test": TEST, "gates": {k: sorted(v) for k, v in gates.items()},
              "portfolio": {}}
    for gate_name, blocked in gates.items():
        result["portfolio"][gate_name] = {}
        for buy_mode in ("mix", "ev"):
            eq, tr = age.stream_sim(
                TEST, {d: model for d in TEST}, cal, inst,
                exit_mode="weak", buy_mode=buy_mode, p_min=0.3,
                block_buy_days=blocked, tag=f"{gate_name}:{buy_mode}")
            sells = tr[tr.side == "SELL"]
            v = {"cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
                 "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
                 "trades": int(len(sells)),
                 "win": float((sells.ret > 0).mean()) if len(sells) else None,
                 "avg_ret": float(sells.ret.mean()) if len(sells) else None,
                 "week_returns": window_returns(eq)}
            v["hedge"] = {f"{h:.1f}": hedge_curve(eq, idx, cal, h)
                          for h in (0.3, 0.5)}
            result["portfolio"][gate_name][buy_mode] = v
            w = v["week_returns"]
            print(f"[{gate_name:12s}] weak/{buy_mode}: cum={v['cum']:+.2%} "
                  f"dd={v['dd']:.2%} trades={v['trades']} "
                  f"win={(v['win'] or 0):.0%} | down={w['down_week']:+.2%} "
                  f"up={w['up_week']:+.2%} | hedge30 down="
                  f"{v['hedge']['0.3']['down_week']:+.2%} up="
                  f"{v['hedge']['0.3']['up_week']:+.2%} | hedge50 down="
                  f"{v['hedge']['0.5']['down_week']:+.2%} up="
                  f"{v['hedge']['0.5']['up_week']:+.2%}", flush=True)

    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
