#!/usr/bin/env python3
"""Screen: does a lagged strong-sector filter improve the 5% stock model?

Two-layer idea from the user: buy strong stocks inside strong sectors.
The filter must be known before the trading day opens, so for trade day d we
use sector strength computed at d-1 (prior close):
- ret_strong  : top 20% of industries by 5-day industry return at d-1;
- flow_strong : industry 5-day net-flow sum > 0 and positive on >=4 of 5 days
                at d-1.

This screen is classification-only (5-min candidates), no 1-min portfolio:
for each block, train on 15 days and compare all-market vs ret_strong-filtered
on the same held-out block. If the filter does not lift p@5/p@20, skip the
portfolio test.

Blocks: 2024Q2, 2024Q3, 2026Q3, 2026Q4 (first 10 trading days each).
"""
from __future__ import annotations

import importlib.util
import json
import os

import numpy as np
import pandas as pd

spec = importlib.util.spec_from_file_location(
    "five", "/app/backend/scripts/stock_classifier/l2_five_pct_study.py")
five = importlib.util.module_from_spec(spec)
spec.loader.exec_module(five)
age = five.age
m = five.m

OUT = "/tmp/l2_sector_filter_screen.json"
FACT = "/data/quantdb/6_ml_datasets/l1_l2_factors"
COLS = ["symbol", "date", "ind_ret_5", "flow_net_ratio"]
FLAGS = "/tmp/sector_flags.parquet"
BLOCKS = {
    "2024Q2": ["20240401", "20240402", "20240403", "20240408", "20240409",
               "20240410", "20240411", "20240412", "20240415", "20240416"],
    "2024Q3": ["20240701", "20240702", "20240703", "20240704", "20240705",
               "20240708", "20240709", "20240710", "20240711", "20240712"],
    "2026Q3": ["20260701", "20260702", "20260703", "20260706", "20260707",
               "20260708", "20260709", "20260710", "20260713", "20260714"],
    "2026Q4": ["20261008", "20261009", "20261012", "20261013", "20261014",
               "20261015", "20261016", "20261019", "20261020", "20261021"],
}


def build_flags(cal, inst):
    if os.path.exists(FLAGS):
        return pd.read_parquet(FLAGS)
    frames = []
    for d in cal:
        if not ("20240101" <= d <= "20261106"):
            continue
        p = f"{FACT}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=COLS)
        df["date"] = d
        frames.append(df)
    df = pd.concat(frames, ignore_index=True)
    df["industry"] = df.symbol.map(inst["rs_hyname"])
    ind = df.groupby(["date", "industry"], sort=False).agg(
        ind_ret5=("ind_ret_5", "mean"),
        ind_flow=("flow_net_ratio", "mean"),
    ).reset_index().sort_values(["industry", "date"], kind="mergesort")
    g = ind.groupby("industry", sort=False)
    ind["flow_5d"] = g["ind_flow"].transform(
        lambda s: s.rolling(5, min_periods=5).sum())
    ind["flow_pos"] = g["ind_flow"].transform(
        lambda s: (s > 0).astype(int).rolling(5, min_periods=5).sum())
    ind["ret_rank"] = ind.groupby("date")["ind_ret5"].rank(pct=True)
    ind["ret_strong"] = ind.ret_rank >= 0.8
    ind["flow_strong"] = (ind.flow_5d > 0) & (ind.flow_pos >= 4)
    # lag: flags at d-1 apply to trade day d
    dates = sorted(ind.date.unique())
    prev = {dates[i]: dates[i - 1] for i in range(1, len(dates))}
    lagged = []
    for trade_day, prev_day in prev.items():
        x = ind[ind.date == prev_day].copy()
        x["trade_day"] = trade_day
        lagged.append(x)
    out = pd.concat(lagged, ignore_index=True)
    out = out[["trade_day", "industry", "ret_strong", "flow_strong",
               "ret_rank", "flow_5d", "flow_pos"]]
    out.to_parquet(FLAGS, index=False)
    return out


def attach_flags(df, flags):
    return df.merge(flags, left_on=["day", "industry"],
                    right_on=["trade_day", "industry"], how="left")


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    flags = build_flags(cal, inst)
    print(f"[flags] rows={len(flags):,} days={flags.trade_day.nunique()}", flush=True)

    result = {"blocks": {}}
    for name, block in BLOCKS.items():
        last = cal[cal.index(block[0]) - 2]
        tr_days = age.window_ending(cal, last, 15)
        tr = five.load_days(tr_days, cal, inst)
        te = five.load_days(block, cal, inst)
        tr = pd.concat([five.attach_next_high(g, cal, d)
                        for d, g in tr.groupby("day")], ignore_index=True)
        te = pd.concat([five.attach_next_high(g, cal, d)
                        for d, g in te.groupby("day")], ignore_index=True)
        tr = tr[tr.next_high_ret.notna()].copy()
        te = te[te.next_high_ret.notna()].copy()
        tr = attach_flags(tr, flags)
        te = attach_flags(te, flags)
        print(f"\n[{name}] train={tr_days[0]}..{tr_days[-1]} "
              f"train_rows={len(tr):,} test_rows={len(te):,}", flush=True)

        row = {}
        for label, trf, tef in (
            ("all", tr, te),
            ("ret_strong", tr[tr.ret_strong == True], te[te.ret_strong == True]),
            ("flow_strong", tr[tr.flow_strong == True], te[te.flow_strong == True]),
        ):
            if len(trf) < 5000 or len(tef) < 500:
                print(f"  {label}: too few rows train={len(trf)} test={len(tef)}")
                continue
            clf, reg, feats = five.fit(trf)
            ev = five.evaluate(tef, clf, feats)
            row[label] = {"rows_train": int(len(trf)), "rows_test": int(len(tef)),
                          **ev}
            print(f"  {label:12s} train={len(trf):>8,} test={len(tef):>8,} "
                  f"AUC={ev['auc']:.4f} p5={ev['p5']:.3f} p10={ev['p10']:.3f} "
                  f"p20={ev['p20']:.3f} base={ev['base_rate']:.3f}")
        result["blocks"][name] = row

    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
