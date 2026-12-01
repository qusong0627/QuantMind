#!/usr/bin/env python3
"""Hedged-account analysis: does the system's excess survive as absolute P&L?

For each validation window:
  1. run the frozen cycle system and read its daily equity + exposure
  2. hedge the invested exposure with the equal-weight market (paper short)
  3. charge a configurable daily hedge cost
Report raw vs hedged per window, and the hedge-cost break-even.
"""
from __future__ import annotations

import argparse
import glob
import os
import subprocess

import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
WINDOWS = [
    ("2025-08", "/out/panel_v2",     "20250804", "20250818"),
    ("2026-02", "/out/panel_202602", "20260205", "20260227"),
    ("2026-03", "/out/panel_202603", "20260302", "20260313"),
    ("2026-05", "/out/panel_202605", "20260519", "20260601"),
    ("2026-07", "/out/panel_202607", "20260701", "20260714"),
    ("2026-09", "/out/panel_202609", "20260901", "20260914"),
    ("2026-10", "/out/panel_2026",   "20261008", "20261021"),
]


def market_daily(a, b):
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (a <= d <= b):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close"])
        x["day"] = d
        rows.append(x)
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    piv = p.pivot(index="symbol", columns="day", values="close")
    r = (piv / piv.shift(1, axis=1) - 1).mean(axis=0, skipna=True)
    return r.dropna()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--score-2026", default="/out/panel_2026/ds_w4.parquet")
    ap.add_argument("--score-2025", default="/out/panel_v2/ds_w4_2025.parquet")
    ap.add_argument("--extra", default="", help="extra sim args, e.g. '--day-filter 0'")
    ap.add_argument("--cost-bps", type=float, default=2.0,
                    help="daily hedge cost in bps of the hedged notional")
    args = ap.parse_args()
    tot_raw = tot_hedged = 0.0
    print(f"{'window':9s} {'raw':>8s} {'avg_exp':>8s} {'hedged':>8s} {'diff':>8s}")
    for name, panel, a, b in WINDOWS:
        score = args.score_2025 if name == "2025-08" else args.score_2026
        cmd = ["python", "backend/scripts/tick/v2_cycle_sim.py",
               "--panel", panel, "--score", score, "--start", a, "--end", b,
               "--capital", "500000", "--day-filter", "0.45",
               "--buy-dip", "-0.015", "--entry-pct-max", "0.35",
               "--stop", "1.0", "--sell-rise", "0.010", "--hold-days", "3"]
        if args.extra:
            cmd += args.extra.split()
        subprocess.run(cmd, capture_output=True, text=True)
        f = f"{panel}/cyc_daily.csv"
        if not os.path.exists(f):
            continue
        d = pd.read_csv(f, dtype={"day": str}).sort_values("day")
        if len(d) < 2:
            continue
        d["sys_ret"] = d.equity.pct_change()
        m = market_daily(a, b)
        d["mkt_ret"] = d.day.map(m).fillna(0.0)
        # hedge the exposure held into each day (previous close exposure)
        d["hedge"] = (d.mv_ratio.shift(1).fillna(0.0)
                      * d.mkt_ret * -1 - d.mv_ratio.shift(1).fillna(0.0) * args.cost_bps / 1e4)
        raw = (1 + d.sys_ret.fillna(0)).prod() - 1
        hed = (1 + d.sys_ret.fillna(0) + d.hedge.fillna(0)).prod() - 1
        tot_raw += raw; tot_hedged += hed
        print(f"{name:9s} {raw:+7.2%} {d.mv_ratio.mean():8.2f} {hed:+7.2%} {hed-raw:+7.2%}")
    print(f"{'TOTAL':9s} {tot_raw:+7.2%} {'':8s} {tot_hedged:+7.2%} {tot_hedged-tot_raw:+7.2%}")


if __name__ == "__main__":
    main()
