#!/usr/bin/env python3
"""2024-2026 multi-quarter walk-forward for the 5% strategy.

Scope: 2024Q2 .. 2026Q4 (2024Q1 is skipped because its 15-day training window
would need 2023 L2 data, which is absent locally). For each quarter, take the
first 10 trading days of the quarter as an independent test block; train on the
15 trading days ending 2 days before the block (so the last return label is
realised before the block).

Strategy (current best): next_high_5 label, 33 minute features, LightGBM
classifier + regressor, mix (p >= train-window p90, rank by predicted next-day
high return), exit next day at +5% take-profit / weak / order-book sentiment /
14:50; 20 x 5%, T+1, 0.3% round-trip cost.

Each block starts with 1,000,000 and is marked at the block-end close, so
blocks are independent (no positions across quarter gaps). Report block return
vs CSI1000, AUC/p@5, trades, win rate, and yearly aggregates.
"""
from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime

import numpy as np
import pandas as pd

spec = importlib.util.spec_from_file_location(
    "five", "/app/backend/scripts/stock_classifier/l2_five_pct_study.py")
five = importlib.util.module_from_spec(spec)
spec.loader.exec_module(five)
age = five.age
sim = five.sim
m = five.m

OUT = "/tmp/l2_multi_year_walkforward.json"
START, END = "20240401", "20261106"
TRAIN_DAYS = 15
BLOCK_DAYS = 10
IDX = f"{m.BASE}/1_kline_data/index_daily"


def quarters(cal):
    out = []
    for y in (2024, 2025, 2026):
        for q, months in enumerate((("01", "02", "03"), ("04", "05", "06"),
                                    ("07", "08", "09"), ("10", "11", "12")), 1):
            days = [d for d in cal if d[:4] == str(y) and d[4:6] in months]
            if not days:
                continue
            # first 10 trading days of the quarter, clipped to available data
            block = [d for d in days if START <= d <= END][:BLOCK_DAYS]
            if len(block) < BLOCK_DAYS:
                continue
            out.append((f"{y}Q{q}", block))
    return out


def index_close(cal):
    rows = []
    for d in cal:
        p = f"{IDX}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "close"])
        x = df[df.symbol == "000852.SH"]
        if len(x):
            rows.append((d, float(x.close.iloc[0])))
    return pd.Series(dict(rows)).sort_index()


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    blocks = quarters(cal)
    print(f"[plan] {len(blocks)} quarterly blocks: "
          f"{blocks[0][1][0]}..{blocks[-1][1][-1]}", flush=True)

    idx = index_close(cal)
    rows = []
    for bi, (qname, block) in enumerate(blocks):
        last = cal[cal.index(block[0]) - 2]
        tr_days = age.window_ending(cal, last, TRAIN_DAYS)
        print(f"\n[{qname}] block={block[0]}..{block[-1]} "
              f"train={tr_days[0]}..{tr_days[-1]}", flush=True)
        tr = five.load_days(tr_days, cal, inst)
        tr = pd.concat([five.attach_next_high(g, cal, d)
                        for d, g in tr.groupby("day")], ignore_index=True)
        tr = tr[tr.next_high_ret.notna()].copy()
        clf, reg, feats = five.fit(tr)
        ptr = clf.predict_proba(
            tr[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0))[:, 1]
        p_min = float(np.quantile(ptr, 0.90))

        te = five.load_days(block, cal, inst)
        te = pd.concat([five.attach_next_high(g, cal, d)
                        for d, g in te.groupby("day")], ignore_index=True)
        te_lab = te[te.next_high_ret.notna()].copy()
        ev = five.evaluate(te_lab, clf, feats) if len(te_lab) else {}

        eq, trades = five.simulate(
            block, (clf, reg), cal, inst, exit_mode="tp5_sent",
            buy_mode="mix", p_min=p_min, tag=qname)
        sells = trades[trades.side == "SELL"]
        ret = float(eq.equity.iloc[-1] / sim.INIT_CAP - 1)
        dd = float((eq.equity / eq.equity.cummax() - 1).min())
        prev = cal[cal.index(block[0]) - 1]
        bench = float(idx[block[-1]] / idx[prev] - 1) if prev in idx.index else np.nan
        row = {"quarter": qname, "start": block[0], "end": block[-1],
               "train_start": tr_days[0], "train_end": tr_days[-1],
               "p_min": p_min, "auc": ev.get("auc"), "p5": ev.get("p5"),
               "p20": ev.get("p20"), "base": ev.get("base_rate"),
               "ret": ret, "dd": dd, "bench": bench, "excess": ret - bench,
               "trades": int(len(sells)),
               "win": float((sells.ret > 0).mean()) if len(sells) else None,
               "avg_ret": float(sells.ret.mean()) if len(sells) else None}
        rows.append(row)
        print(f"[{qname}] AUC={row['auc']:.3f} p5={row['p5']:.3f} "
              f"ret={ret:+.2%} bench={bench:+.2%} excess={ret-bench:+.2%} "
              f"trades={row['trades']} win={(row['win'] or 0):.0%}", flush=True)

    df = pd.DataFrame(rows)
    result = {"start": START, "end": END, "train_days": TRAIN_DAYS,
              "block_days": BLOCK_DAYS, "blocks": rows}
    print("\n=== quarterly ===")
    print(df[["quarter", "start", "end", "auc", "p5", "ret", "bench",
              "excess", "trades", "win"]].to_string(index=False))
    print("\n=== aggregate ===")
    for y in ("2024", "2025", "2026"):
        g = df[df.quarter.str.startswith(y)]
        if len(g):
            print(f"{y}: blocks={len(g)} mean_ret={g.ret.mean():+.2%} "
                  f"median_ret={g.ret.median():+.2%} "
                  f"mean_excess={g.excess.mean():+.2%} "
                  f"positive={ (g.ret>0).mean():.0%} beat={ (g.excess>0).mean():.0%}")
    print(f"ALL: blocks={len(df)} mean_ret={df.ret.mean():+.2%} "
          f"median_ret={df.ret.median():+.2%} mean_excess={df.excess.mean():+.2%} "
          f"positive={(df.ret>0).mean():.0%} beat={(df.excess>0).mean():.0%}")
    result["aggregate"] = {
        "mean_ret": float(df.ret.mean()), "median_ret": float(df.ret.median()),
        "mean_excess": float(df.excess.mean()),
        "positive": float((df.ret > 0).mean()),
        "beat": float((df.excess > 0).mean())}
    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
