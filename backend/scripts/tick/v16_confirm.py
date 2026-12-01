#!/usr/bin/env python3
"""Confirm the frozen config (range-position filter removed) across everything.

Reports 2025 continuous and the ten windows, for both model scores, with the
average exposure so a result cannot be mistaken for leverage.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from v3_config import V3_ARGS, WINDOWS_ROLL  # noqa: E402

CONT = ("/data/l2_study/panel_v2", "20250401", "20251231")
CONT_SCORES = {
    "滚动": "/data/l2_study/panel_v2/ds_roll_2025.parquet",
    "集成": "/data/l2_study/panel_v2/ds_ens_2025.parquet",
}
WIN_SCORES = {"滚动": 2, "集成": None}


def run(panel, score, a, b):
    cmd = (["python", "backend/scripts/tick/v2_cycle_sim.py"] + V3_ARGS
           + ["--panel", panel, "--score", score, "--start", a, "--end", b])
    o = subprocess.run(cmd, capture_output=True, text=True).stdout
    m = re.search(r"\[result\] final=([\d,]+) ret=([+-][\d.]+)% mdd=([+-][\d.]+)% trades=(\d+)", o)
    t = re.search(r"\[trades\] win=(\d+)% avg=([+-]?\d+)", o)
    if not m:
        return None
    try:
        ex = pd.read_csv(f"{panel}/cyc_daily.csv").mv_ratio.mean()
    except Exception:  # noqa: BLE001
        ex = float("nan")
    return {"ret": float(m.group(2)), "mdd": float(m.group(3)), "n": int(m.group(4)),
            "win": t.group(1) if t else "-", "avg": t.group(2) if t else "-", "exp": ex}


def main():
    for lbl, sc in CONT_SCORES.items():
        r = run(CONT[0], sc, CONT[1], CONT[2])
        print(f"2025-04~12 连续 用{lbl}分: " + ("no trades" if not r else
              f"收益{r['ret']:+.2f}% 回撤{r['mdd']:+.2f}% 笔数{r['n']} "
              f"胜率{r['win']}% 笔均{r['avg']} 敞口{r['exp']:.2f} "
              f"收益/敞口{r['ret']/r['exp']:.1f}"), flush=True)

    print("\n10 窗口：")
    for lbl in ("滚动", "集成"):
        tot = 0.0
        parts = []
        exs = []
        ns = 0
        for w in WINDOWS_ROLL:
            name, panel, sroll, a, b = w
            if name == "2025-08":
                score = ("/data/l2_study/panel_v2/ds_roll_2025.parquet" if lbl == "滚动"
                         else "/data/l2_study/panel_v2/ds_ens_2025.parquet")
            else:
                score = (sroll if lbl == "滚动"
                         else "/data/l2_study/panel_2026/ds_ens_2026.parquet")
            r = run(panel, score, a, b)
            if not r:
                continue
            tot += r["ret"]
            ns += r["n"]
            exs.append(r["exp"])
            parts.append(f"{name[-2:]}:{r['ret']:+.1f}")
        exp = sum(exs) / len(exs) if exs else float("nan")
        print(f"  {lbl}: TOTAL {tot:+.2f}% 笔数{ns} 平均敞口{exp:.2f} "
              f"| {' '.join(parts)}", flush=True)


if __name__ == "__main__":
    main()
