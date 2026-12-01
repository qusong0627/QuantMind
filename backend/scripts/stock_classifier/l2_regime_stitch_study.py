#!/usr/bin/env python3
"""Regime-stitched training set vs consecutive windows, tested on the last
half month (2026-10-26..11-06).

User specification:
- training set is stitched from up / range / down market segments,
  8-12 trading days each (this run uses 8 per regime = 24 days);
- regime labels are causal: CSI1000 trailing 5-trading-day return as of the
  previous close (known before the day opens):
    UP > +2%, DOWN < -2%, RANGE within +/-2%;
- all training days are <= 2026-10-22, so every return label is realised by
  2026-10-23, before the test starts;
- inference/test is the most recent half month, 10 trading days, run as one
  continuous portfolio so overnight positions carry across the weekend;
- actual returns, no leakage, standard ladder (1-min scan, next-minute open,
  T+1, weak/14:50 exit, 20 x 5%, 0.3% round-trip cost).

Baselines: 15 and 24 consecutive trading days ending 2026-10-22.
"""
from __future__ import annotations

import importlib.util
import json
import os

import pandas as pd

AGE_PATH = "/app/backend/scripts/stock_classifier/l2_model_age_study.py"
spec = importlib.util.spec_from_file_location("age", AGE_PATH)
age = importlib.util.module_from_spec(spec)
spec.loader.exec_module(age)
sim = age.sim
m = age.m

# Separate cache dirs so this study can run alongside the model-age study.
m.CACHE = "/tmp/l2_cum_cache_stitch"
m.TRAIN_CACHE = "/tmp/regime_stitch_train_cache"
m.CACHE_VERSION = "v3_touch120_ret1450_stitch"
os.makedirs(m.CACHE, exist_ok=True)
os.makedirs(m.TRAIN_CACHE, exist_ok=True)

OUT = "/tmp/l2_regime_stitch_study.json"
IDX = "/data/quantdb/1_kline_data/index_daily"

# 8 trading days per regime, all <= 2026-10-22, no overlap between segments.
SEGMENTS = {
    "up": ["20260804", "20260805", "20260806", "20260807",
           "20260810", "20260811", "20260812", "20260813"],
    "down": ["20261009", "20261012", "20261013", "20261014",
             "20261015", "20261016", "20261019", "20261020"],
    "range": ["20260826", "20260902", "20260908", "20260909",
              "20260910", "20260916", "20260917", "20260924"],
}
STITCHED = sorted(sum(SEGMENTS.values(), []))

TEST = ["20261026", "20261027", "20261028", "20261029", "20261030",
        "20261102", "20261103", "20261104", "20261105", "20261106"]
DOWN_WEEK = TEST[:5]
UP_WEEK = TEST[5:]


def index_return(start_day: str, end_day: str, symbol="000852.SH") -> float:
    def close(day):
        df = pd.read_parquet(f"{IDX}/dt={day}/data.parquet",
                             columns=["symbol", "close"])
        x = df[df.symbol == symbol]
        return float(x.close.iloc[0]) if len(x) else float("nan")
    return close(end_day) / close(start_day) - 1


def composition(days, cal, inst) -> dict:
    X, meta = m.build(days, cal, inst)
    return {"days": days, "rows": int(len(meta)),
            "touch120_rate": float(meta.touch_120.mean()),
            "ret1450_mean": float(meta.ret_1450.mean())}


def window_returns(eq: pd.DataFrame) -> dict:
    e = eq.set_index("day")["equity"]
    def ret(start_equity: float, end_day: str) -> float:
        return float(e.loc[end_day]) / start_equity - 1
    down_end = float(e.loc[DOWN_WEEK[-1]])
    return {"down_week": ret(sim.INIT_CAP, DOWN_WEEK[-1]),
            "up_week": ret(down_end, UP_WEEK[-1]),
            "full": ret(sim.INIT_CAP, TEST[-1])}


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")

    assert max(STITCHED) <= "20261022", "training day after boundary"
    assert min(TEST) > "20261023", "test overlaps training boundary"
    print(f"[stitched] {STITCHED}")
    print(f"[test] {TEST[0]}..{TEST[-1]} ({len(TEST)}d)")

    last_train = "20261022"
    baseline15 = age.window_ending(cal, last_train, 15)
    baseline24 = age.window_ending(cal, last_train, 24)
    train_sets = {
        "stitched24": STITCHED,
        "consec24": baseline24,
        "consec15": baseline15,
    }
    for name, days in train_sets.items():
        assert max(days) <= last_train, (name, max(days))
        print(f"[{name}] {len(days)}d {days[0]}..{days[-1]}", flush=True)

    print("\n=== training-set composition ===")
    comps = {}
    for name, days in train_sets.items():
        c = composition(days, cal, inst)
        comps[name] = c
        print(f"{name:10s} rows={c['rows']:,} touch_120={c['touch120_rate']:.3%} "
              f"ret1450={c['ret1450_mean']:+.3%}")

    models = {}
    for name, days in train_sets.items():
        models[name] = age.train(days, cal, inst, name)

    bench = {
        "down_week": index_return("20261023", "20261030"),
        "up_week": index_return("20261030", "20261106"),
        "full": index_return("20261023", "20261106"),
    }
    print("\n=== CSI1000 benchmark ===")
    print({k: f"{v:+.2%}" for k, v in bench.items()})

    result = {"segments": SEGMENTS, "train_sets": train_sets,
              "composition": comps, "test": TEST, "benchmark": bench,
              "models": {}}

    print(f"\n=== test {TEST[0]}..{TEST[-1]} ===")
    for model_name, model in models.items():
        clf, reg = model
        cls = age.block_metrics(TEST, clf, reg, cal, inst)
        print(f"[{model_name}] AUC={cls.get('auc', float('nan')):.3f} "
              f"p5={cls.get('p5', float('nan')):.3f} "
              f"p10={cls.get('p10', float('nan')):.3f} "
              f"p20={cls.get('p20', float('nan')):.3f} "
              f"base={cls.get('base_rate', float('nan')):.3f}")
        variants = {}
        for buy_mode in ("mix", "ev"):
            eq, tr = age.stream_sim(
                TEST, {d: model for d in TEST}, cal, inst,
                exit_mode="weak", buy_mode=buy_mode,
                p_min=0.3, tag=f"{model_name}:{buy_mode}")
            sells = tr[tr.side == "SELL"]
            wr = window_returns(eq)
            v = {
                "cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
                "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
                "trades": int(len(sells)),
                "win": float((sells.ret > 0).mean()) if len(sells) else None,
                "avg_ret": float(sells.ret.mean()) if len(sells) else None,
                "week_returns": wr,
                "daily": eq.to_dict(orient="records"),
            }
            variants[buy_mode] = v
            print(f"[{model_name}] weak/{buy_mode}: cum={v['cum']:+.2%} "
                  f"dd={v['dd']:.2%} trades={v['trades']} "
                  f"win={(v['win'] or 0):.0%} avg={(v['avg_ret'] or 0):+.3%} | "
                  f"down={wr['down_week']:+.2%} up={wr['up_week']:+.2%}")
        result["models"][model_name] = {
            "classification": cls, "portfolio": {
                k: {kk: vv for kk, vv in v.items() if kk != "daily"}
                for k, v in variants.items()},
            "daily": {k: v["daily"] for k, v in variants.items()},
        }

    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"\n[saved] {OUT}")


if __name__ == "__main__":
    main()
