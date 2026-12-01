#!/usr/bin/env python3
"""Run the frozen cycle system over every validation window in one shot.

Each window is a (panel dir, daily-score file, start, end) tuple. The market
benchmark is the equal-weight return of all A-shares (ST/BJ not filtered here
because the benchmark is only a reference) between the same two dates.

Usage:
  python v2_validate_all.py [--score-suffix _w4] [--extra sim args...]
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import subprocess
import sys

import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
WINDOWS = [
    ("2025-08", "/out/panel_v2",     "/out/panel_v2/ds_w4_2025.parquet", "20250804", "20250818"),
    ("2026-02", "/out/panel_202602", "/out/panel_2026/ds_w4.parquet",    "20260205", "20260227"),
    ("2026-03", "/out/panel_202603", "/out/panel_2026/ds_w4.parquet",    "20260302", "20260313"),
    ("2026-05", "/out/panel_202605", "/out/panel_2026/ds_w4.parquet",    "20260519", "20260601"),
    ("2026-07", "/out/panel_202607", "/out/panel_2026/ds_w4.parquet",    "20260701", "20260714"),
    ("2026-09", "/out/panel_202609", "/out/panel_2026/ds_w4.parquet",    "20260901", "20260914"),
    ("2026-10", "/out/panel_2026",   "/out/panel_2026/ds_w4.parquet",    "20261008", "20261021"),
    ("2026-09b", "/out/panel_202609b", "/out/panel_2026/ds_w4.parquet",  "20260916", "20260930"),
    ("2026-01", "/out/panel_202601", "/out/panel_2026/ds_w4.parquet",    "20260105", "20260116"),
]


def ew_return(a, b):
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (a <= d <= b):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close"])
        x["day"] = d
        rows.append(x)
    if not rows:
        return float("nan")
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    piv = p.pivot(index="symbol", columns="day", values="close")
    if a not in piv.columns or b not in piv.columns:
        return float("nan")
    r = (piv[b] / piv[a] - 1).dropna()
    return float(r.mean())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--capital", type=float, default=500_000)
    ap.add_argument("--score-2026", default="/out/panel_2026/ds_w4.parquet")
    ap.add_argument("--score-2025", default="/out/panel_v2/ds_w4_2025.parquet")
    args, extra = ap.parse_known_args()
    base = ["python", "backend/scripts/tick/v2_cycle_sim.py",
            "--capital", str(args.capital),
            "--day-filter", "0.45", "--buy-dip", "-0.015",
            "--entry-pct-max", "0.35", "--stop", "1.0",
            "--sell-rise", "0.010", "--hold-days", "3"]
    rows = []
    tot = 0.0
    print(f"{'window':9s} {'market':>8s} {'system':>8s} {'excess':>8s} "
          f"{'trades':>7s} {'win':>5s} {'avg':>6s} {'mdd':>7s}")
    for name, panel, score, a, b in WINDOWS:
        if name == "2025-08":
            score = args.score_2025
        else:
            score = args.score_2026
        if not os.path.isdir(panel):
            print(f"{name:9s} panel missing")
            continue
        cmd = base + ["--panel", panel, "--score", score, "--start", a, "--end", b] + extra
        out = subprocess.run(cmd, capture_output=True, text=True).stdout
        m = re.search(r"\[result\] final=([\d,]+) ret=([+-][\d.]+)% mdd=([+-][\d.]+)% trades=(\d+)", out)
        t = re.search(r"\[trades\] win=(\d+)% avg=([+-]?\d+)", out)
        if not m:
            print(f"{name:9s} no trades")
            continue
        ret, mdd, ntr = float(m.group(2)), float(m.group(3)), int(m.group(4))
        win = t.group(1) if t else "—"
        avg = t.group(2) if t else "—"
        mk = ew_return(a, b) * 100
        ex = ret - mk
        tot += ret
        print(f"{name:9s} {mk:+7.2f}% {ret:+7.2f}% {ex:+7.2f}% "
              f"{ntr:7d} {win:>4s}% {avg:>6s} {mdd:+6.2f}%")
    print(f"{'TOTAL':9s} {'':8s} {tot:+7.2f}%")


if __name__ == "__main__":
    main()
