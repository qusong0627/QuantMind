#!/usr/bin/env python3
"""Long training window: July-October 2026, tested on the last half month.

User question: what if we train on the whole July-October stretch instead of
10/15/24 days?

- train: every trading day from 2026-07-01 to 2026-10-22 (last return label
  uses 2026-10-23, so the test starting 2026-10-26 is clean);
- test: 2026-10-26..11-06, 10 trading days, one continuous portfolio;
- same standard ladder: 1-min scan, next-minute open, T+1, weak/14:50,
  20 x 5%, 0.3% round-trip cost;
- baseline numbers are the already-measured consec 15/24-day models on the
  same test (from l2_regime_stitch_study).
"""
from __future__ import annotations

import importlib.util
import json
import time

import pandas as pd

AGE_PATH = "/app/backend/scripts/stock_classifier/l2_model_age_study.py"
spec = importlib.util.spec_from_file_location("age", AGE_PATH)
age = importlib.util.module_from_spec(spec)
spec.loader.exec_module(age)
sim = age.sim
m = age.m

OUT = "/tmp/l2_long_window_study.json"
TRAIN_START = "20260701"
TRAIN_END = "20261022"
TEST = ["20261026", "20261027", "20261028", "20261029", "20261030",
        "20261102", "20261103", "20261104", "20261105", "20261106"]
DOWN_WEEK, UP_WEEK = TEST[:5], TEST[5:]
IDX = "/data/quantdb/1_kline_data/index_daily"


def index_return(start_day: str, end_day: str, symbol="000852.SH") -> float:
    def close(day):
        df = pd.read_parquet(f"{IDX}/dt={day}/data.parquet",
                             columns=["symbol", "close"])
        x = df[df.symbol == symbol]
        return float(x.close.iloc[0]) if len(x) else float("nan")
    return close(end_day) / close(start_day) - 1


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
    train_days = [d for d in cal if TRAIN_START <= d <= TRAIN_END]
    assert max(train_days) == TRAIN_END
    print(f"[train] {len(train_days)}d {train_days[0]}..{train_days[-1]}", flush=True)
    print(f"[test] {TEST[0]}..{TEST[-1]} ({len(TEST)}d)")

    t0 = time.time()
    model = age.train(train_days, cal, inst, "jul_oct")
    print(f"[train done] {time.time()-t0:.0f}s", flush=True)
    clf, reg = model

    cls = age.block_metrics(TEST, clf, reg, cal, inst)
    print(f"[jul_oct] AUC={cls.get('auc', float('nan')):.3f} "
          f"p5={cls.get('p5', float('nan')):.3f} "
          f"p10={cls.get('p10', float('nan')):.3f} "
          f"p20={cls.get('p20', float('nan')):.3f} "
          f"base={cls.get('base_rate', float('nan')):.3f}")

    result = {"train_days": train_days, "test": TEST,
              "classification": cls, "portfolio": {},
              "benchmark": {
                  "down_week": index_return("20261023", "20261030"),
                  "up_week": index_return("20261030", "20261106"),
                  "full": index_return("20261023", "20261106")}}
    print("benchmark:", {k: f"{v:+.2%}" for k, v in result["benchmark"].items()})

    for buy_mode in ("mix", "ev"):
        eq, tr = age.stream_sim(
            TEST, {d: model for d in TEST}, cal, inst,
            exit_mode="weak", buy_mode=buy_mode, p_min=0.3,
            tag=f"jul_oct:{buy_mode}")
        sells = tr[tr.side == "SELL"]
        wr = window_returns(eq)
        v = {"cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
             "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
             "trades": int(len(sells)),
             "win": float((sells.ret > 0).mean()) if len(sells) else None,
             "avg_ret": float(sells.ret.mean()) if len(sells) else None,
             "week_returns": wr}
        result["portfolio"][buy_mode] = v
        print(f"[jul_oct] weak/{buy_mode}: cum={v['cum']:+.2%} dd={v['dd']:.2%} "
              f"trades={v['trades']} win={(v['win'] or 0):.0%} "
              f"avg={(v['avg_ret'] or 0):+.3%} | "
              f"down={wr['down_week']:+.2%} up={wr['up_week']:+.2%}")

    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
