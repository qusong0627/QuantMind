#!/usr/bin/env python3
"""V3 + intraday net-active-buy day gate: full re-run over every window.

The post-hoc split of daily equity suggested that days with a positive first
hour of net active buying carry all of the P&L. But a gate changes which names
get entered, so it has to be re-simulated, not inferred.

Variants:
  base    V3 as frozen (breadth >= 0.45 at 10:00)
  nb1000  V3 AND (nb_1000 > 0)      breadth gate kept
  nb1030  V3 AND (nb_1030 > 0)      breadth gate kept
  only30  nb_1030 > 0 ONLY           breadth gate disabled (--day-filter 0)
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import subprocess

import pandas as pd

SENT = "/data/l2_study/intraday_sentiment.parquet"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
FALL = "/data/l2_study/fall_model_pit.parquet"
WINDOWS = [
    ("2025-08", "/data/l2_study/panel_v2", "/data/l2_study/panel_v2/ds_w4_2025.parquet", "20250804", "20250818"),
    ("2026-01", "/data/l2_study/panel_202601", "/data/l2_study/panel_2026/ds_w4.parquet", "20260105", "20260116"),
    ("2026-02", "/data/l2_study/panel_202602", "/data/l2_study/panel_2026/ds_w4.parquet", "20260205", "20260227"),
    ("2026-03", "/data/l2_study/panel_202603", "/data/l2_study/panel_2026/ds_w4.parquet", "20260302", "20260313"),
    ("2026-05", "/data/l2_study/panel_202605", "/data/l2_study/panel_2026/ds_w4.parquet", "20260519", "20260601"),
    ("2026-07", "/data/l2_study/panel_202607", "/data/l2_study/panel_2026/ds_w4.parquet", "20260701", "20260714"),
    ("2026-09", "/data/l2_study/panel_202609", "/data/l2_study/panel_2026/ds_w4.parquet", "20260901", "20260914"),
    ("2026-09b", "/data/l2_study/panel_202609b", "/data/l2_study/panel_2026/ds_w4.parquet", "20260916", "20260930"),
    ("2026-10", "/data/l2_study/panel_2026", "/data/l2_study/panel_2026/ds_w4.parquet", "20261008", "20261021"),
    ("2026-11", "/data/l2_study/panel_202611", "/data/l2_study/panel_2026/ds_w4_nov.parquet", "20261022", "20261110"),
]
V2 = ["--day-filter", "0.45", "--buy-dip", "-0.015", "--entry-pct-max", "0.35",
      "--stop", "1.0", "--sell-rise", "0.010", "--hold-days", "3",
      "--passive-buy", "--vol-size", "--exit-breadth", "0.45",
      "--max-vol-pace", "1.0", "--max-fall-score", "0.95",
      "--fall-table", FALL]


def build_gates():
    s = pd.read_parquet(SENT, columns=["day", "nb_1000", "nb_1030"])
    out = {}
    for key, col in (("nb1000", "nb_1000"), ("nb1030", "nb_1030")):
        g = s.dropna(subset=[col])[["day", col]].copy()
        g["gate"] = (g[col] > 0).astype(int)
        p = f"/data/l2_study/gate_{key}.parquet"
        g[["day", "gate"]].to_parquet(p, index=False)
        out[key] = p
    # trailing 250-session percentile, causal: today's rank among the prior
    # observations only, so the size multiplier never looks ahead
    s = s.sort_values("day").reset_index(drop=True)
    s["pct"] = s.nb_1030.rolling(250, min_periods=60).apply(
        lambda w: float((w[:-1] < w[-1]).mean()) if len(w) > 1 else 0.5, raw=True)
    ps = "/data/l2_study/size_nb1030.parquet"
    s.dropna(subset=["pct"])[["day", "pct"]].to_parquet(ps, index=False)
    out["size"] = ps
    return out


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


def run(panel, score, a, b, extra):
    cmd = (["python", "backend/scripts/tick/v2_cycle_sim.py", "--capital", "500000"]
           + V2 + ["--panel", panel, "--score", score, "--start", a, "--end", b] + extra)
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    m = re.search(r"\[result\] final=([\d,]+) ret=([+-][\d.]+)% mdd=([+-][\d.]+)% trades=(\d+)", out)
    t = re.search(r"\[trades\] win=(\d+)% avg=([+-]?\d+)", out)
    if not m:
        return None
    return {"ret": float(m.group(2)), "mdd": float(m.group(3)), "n": int(m.group(4)),
            "win": t.group(1) if t else "-", "avg": t.group(2) if t else "-"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--variants", default="base,nb1000,nb1030,only30")
    args = ap.parse_args()
    gates = build_gates()
    variants = args.variants.split(",")
    print(f"{'window':9s} {'market':>7s} " + " ".join(f"{v:>16s}" for v in variants))
    totals = {v: 0.0 for v in variants}
    for name, panel, score, a, b in WINDOWS:
        if not os.path.isdir(panel):
            print(f"{name}: panel missing")
            continue
        mk = ew_return(a, b) * 100
        cells = []
        for v in variants:
            if v == "base":
                r = run(panel, score, a, b, [])
            elif v == "nb1000":
                r = run(panel, score, a, b, ["--day-gate-file", gates["nb1000"]])
            elif v == "nb1030":
                r = run(panel, score, a, b, ["--day-gate-file", gates["nb1030"]])
            elif v == "only30":
                r = run(panel, score, a, b, ["--day-filter", "0",
                                             "--day-gate-file", gates["nb1030"]])
            elif v == "nogate":
                r = run(panel, score, a, b, ["--day-filter", "0"])
            elif v == "size":
                r = run(panel, score, a, b, ["--day-size-file", gates["size"]])
            elif v == "strict":
                r = run(panel, score, a, b, ["--strict-fill"])
            elif v == "nextmin":
                r = run(panel, score, a, b, ["--fill-start", "1"])
            elif v == "strict_next":
                r = run(panel, score, a, b, ["--strict-fill", "--fill-start", "1"])
            elif v == "strict_next3":
                r = run(panel, score, a, b, ["--strict-fill", "--fill-start", "1",
                                             "--fill-window", "3"])
            else:
                r = None
            if r is None:
                cells.append(f"{'no trades':>16s}")
            else:
                totals[v] += r["ret"]
                cells.append(f"{r['ret']:+7.2f}% n={r['n']:<4d}w{r['win']:>3s}")
        print(f"{name:9s} {mk:+6.2f}% " + " ".join(cells))
    print(f"{'TOTAL':9s} {'':7s} " + " ".join(f"{totals[v]:+15.2f}%" for v in variants))


if __name__ == "__main__":
    main()
