#!/usr/bin/env python3
"""Entry-condition sweep: the two thresholds that were never tested.

  --buy-dip        how deep the intraday drawdown must be (default -1.5%)
  --entry-pct-max  where in the day's range the price must sit (default 0.35)

Both were set by judgement, not fitted. One axis at a time; everything else
frozen (rolling model score, strict fill, vol sizing, breadth gate).

Every result reports the average exposure and return/exposure as well, because
a threshold that just changes how much capital gets deployed is not a signal.
"""
from __future__ import annotations

import argparse
import re
import subprocess

import pandas as pd

BASE = ["--capital", "500000", "--day-filter", "0.45", "--stop", "1.0",
        "--sell-rise", "0.010", "--hold-days", "3", "--passive-buy",
        "--vol-size", "--exit-breadth", "0.45", "--max-vol-pace", "1.0",
        "--max-fall-score", "0.95", "--strict-fill", "--fill-start", "1",
        "--fall-table", "/data/l2_study/fall_model_pit.parquet"]
CONT = ("/data/l2_study/panel_v2", "/data/l2_study/panel_v2/ds_roll_2025.parquet",
        "20250401", "20251231")
WINDOWS = [
    ("2025-08", "/data/l2_study/panel_v2", "/data/l2_study/panel_v2/ds_roll_2025.parquet", "20250804", "20250818"),
    ("2026-01", "/data/l2_study/panel_202601", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260105", "20260116"),
    ("2026-02", "/data/l2_study/panel_202602", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260205", "20260227"),
    ("2026-03", "/data/l2_study/panel_202603", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260302", "20260313"),
    ("2026-05", "/data/l2_study/panel_202605", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260519", "20260601"),
    ("2026-07", "/data/l2_study/panel_202607", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260701", "20260714"),
    ("2026-09", "/data/l2_study/panel_202609", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260901", "20260914"),
    ("2026-09b", "/data/l2_study/panel_202609b", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260916", "20260930"),
    ("2026-10", "/data/l2_study/panel_2026", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20261008", "20261021"),
    ("2026-11", "/data/l2_study/panel_202611", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20261022", "20261110"),
]


def one(panel, score, a, b, extra):
    cmd = (["python", "backend/scripts/tick/v2_cycle_sim.py"] + BASE + extra
           + ["--panel", panel, "--score", score, "--start", a, "--end", b])
    o = subprocess.run(cmd, capture_output=True, text=True).stdout
    m = re.search(r"\[result\] final=([\d,]+) ret=([+-][\d.]+)% mdd=([+-][\d.]+)% trades=(\d+)", o)
    if not m:
        return None
    try:
        ex = pd.read_csv(f"{panel}/cyc_daily.csv").mv_ratio.mean()
    except Exception:  # noqa: BLE001
        ex = float("nan")
    return {"ret": float(m.group(2)), "mdd": float(m.group(3)), "n": int(m.group(4)), "exp": ex}


def evaluate(extra):
    c = one(*CONT, extra)
    tot = 0.0
    n = 0
    exs = []
    for _, p, s, a, b in WINDOWS:
        r = one(p, s, a, b, extra)
        if r:
            tot += r["ret"]
            n += r["n"]
            exs.append(r["exp"])
    return c, tot, n, sum(exs) / len(exs) if exs else float("nan")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--axis", default="both", choices=["dip", "pct", "both"])
    args = ap.parse_args()
    variants = []
    if args.axis in ("dip", "both"):
        for d in (-0.010, -0.015, -0.020, -0.025):
            variants.append((f"dip{d:+.3f} pct0.35",
                             ["--buy-dip", str(d), "--entry-pct-max", "0.35"]))
    if args.axis in ("pct", "both"):
        for q in (0.20, 0.35, 0.50, 0.70, 1.01):
            if args.axis == "both" and q == 0.35:
                continue
            variants.append((f"dip-0.015 pct{q:.2f}",
                             ["--buy-dip", "-0.015", "--entry-pct-max", str(q)]))
    print(f"{'variant':22s} {'2025':>8s} {'回撤':>7s} {'笔':>5s} {'敞口':>5s} {'收益/敞口':>9s} "
          f"{'10窗口':>8s} {'笔':>5s} {'敞口':>5s} {'收益/敞口':>9s}", flush=True)
    for name, extra in variants:
        c, tot, n, exp = evaluate(extra)
        if c is None:
            print(f"{name:22s}  no trades")
            continue
        rpe_c = c["ret"] / c["exp"] if c["exp"] else float("nan")
        rpe_w = tot / exp if exp else float("nan")
        print(f"{name:22s} {c['ret']:+7.2f}% {c['mdd']:+6.2f}% {c['n']:5d} "
              f"{c['exp']:5.2f} {rpe_c:9.1f} {tot:+7.2f}% {n:5d} {exp:5.2f} {rpe_w:9.1f}",
              flush=True)


if __name__ == "__main__":
    main()
