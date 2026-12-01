#!/usr/bin/env python3
"""Random-window validation: 2025 Q4, never used for any tuning.

The panel exists for every session in 2025, and the daily score can be rebuilt
for the whole quarter (breadth + platform model; the chip block starts 2026-04
so it is neutral here, exactly as in the 2025-08 window that was part of the
original set). Same frozen V3 parameters, same strict fill model as v10.

Three non-overlapping 10-session windows are drawn with a fixed seed so the
draw is reproducible and obviously not cherry-picked.
"""
from __future__ import annotations

import glob
import os
import random
import re
import subprocess

import pandas as pd

PANEL = "/data/l2_study/panel_v2"
SCORE = f"{PANEL}/ds_w4_2025q4.parquet"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
SEED = 20261112
N_WIN, LEN = 3, 10
V3 = ["--capital", "500000", "--day-filter", "0.45", "--buy-dip", "-0.015",
      "--entry-pct-max", "0.35", "--stop", "1.0", "--sell-rise", "0.010",
      "--hold-days", "3", "--passive-buy", "--vol-size", "--exit-breadth", "0.45",
      "--max-vol-pace", "1.0", "--max-fall-score", "0.95",
      "--strict-fill", "--fill-start", "1",
      "--fall-table", "/data/l2_study/fall_model_pit.parquet"]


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
    return float((piv[b] / piv[a] - 1).dropna().mean())


def main():
    days = sorted(os.path.basename(p)[5:13] for p in glob.glob(f"{PANEL}/date=*.parquet"))
    days = [d for d in days if "20250901" <= d <= "20251231"]
    print(f"[pool] {len(days)} 个交易日 {days[0]} ~ {days[-1]}")
    rnd = random.Random(SEED)
    starts, used = [], set()
    while len(starts) < N_WIN:
        i = rnd.randrange(0, len(days) - LEN + 1)
        idx = set(range(i, i + LEN))
        if idx & used:
            continue
        used |= idx
        starts.append(i)
    wins = [(days[i], days[i + LEN - 1]) for i in sorted(starts)]
    print(f"[draw] seed={SEED} windows={wins}")

    print(f"\n{'window':23s} {'market':>8s} {'system':>8s} {'excess':>8s} "
          f"{'trades':>7s} {'win':>4s} {'avg':>6s} {'mdd':>7s}")
    tot_sys = tot_mk = 0.0
    for a, b in wins:
        cmd = (["python", "backend/scripts/tick/v2_cycle_sim.py"] + V3
               + ["--panel", PANEL, "--score", SCORE, "--start", a, "--end", b])
        out = subprocess.run(cmd, capture_output=True, text=True).stdout
        m = re.search(r"\[result\] final=([\d,]+) ret=([+-][\d.]+)% mdd=([+-][\d.]+)% trades=(\d+)", out)
        t = re.search(r"\[trades\] win=(\d+)% avg=([+-]?\d+)", out)
        if not m:
            print(f"{a}~{b}: no trades")
            continue
        ret, mdd, n = float(m.group(2)), float(m.group(3)), int(m.group(4))
        mk = ew_return(a, b) * 100
        tot_sys += ret; tot_mk += mk
        print(f"{a}~{b} {mk:+7.2f}% {ret:+7.2f}% {ret-mk:+7.2f}% "
              f"{n:7d} {t.group(1) if t else '-':>3s}% {t.group(2) if t else '-':>6s} "
              f"{mdd:+6.2f}%")
    print(f"{'TOTAL':23s} {tot_mk:+7.2f}% {tot_sys:+7.2f}% {tot_sys-tot_mk:+7.2f}%")


if __name__ == "__main__":
    main()
