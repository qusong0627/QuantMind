#!/usr/bin/env python3
"""Re-run the three-cycle system with the rolling (walk-forward) model score.

Baseline : the platform's `engine_signal_scores` m_score, whose 2025 rows were
           written by a 2026 backfill of unknown model vintage.
Rolling  : m_score_2025 / m_score_2026 from v12_rolling_model.py — trained only
           on years strictly before the target year.

Everything else is frozen: same daily-score blocks, model weight 4, same V3
parameters, same strict fill model.
"""
from __future__ import annotations

import glob
import os
import re
import subprocess

import pandas as pd

ROLL = "/data/l2_study/rolling"
WINDOWS = [
    ("2025-08", "/data/l2_study/panel_v2", "20250804", "20250818"),
    ("2026-01", "/data/l2_study/panel_202601", "20260105", "20260116"),
    ("2026-02", "/data/l2_study/panel_202602", "20260205", "20260227"),
    ("2026-03", "/data/l2_study/panel_202603", "20260302", "20260313"),
    ("2026-05", "/data/l2_study/panel_202605", "20260519", "20260601"),
    ("2026-07", "/data/l2_study/panel_202607", "20260701", "20260714"),
    ("2026-09", "/data/l2_study/panel_202609", "20260901", "20260914"),
    ("2026-09b", "/data/l2_study/panel_202609b", "20260916", "20260930"),
    ("2026-10", "/data/l2_study/panel_2026", "20261008", "20261021"),
    ("2026-11", "/data/l2_study/panel_202611", "20261022", "20261110"),
]
V3 = ["--capital", "500000", "--day-filter", "0.45", "--buy-dip", "-0.015",
      "--entry-pct-max", "0.35", "--stop", "1.0", "--sell-rise", "0.010",
      "--hold-days", "3", "--passive-buy", "--vol-size", "--exit-breadth", "0.45",
      "--max-vol-pace", "1.0", "--max-fall-score", "0.95",
      "--strict-fill", "--fill-start", "1",
      "--fall-table", "/data/l2_study/fall_model_pit.parquet"]


def build_scores():
    jobs = [
        ("20250401", "20251231", f"{ROLL}/m_score_2025_pit.parquet",
         "/data/l2_study/panel_v2/ds_roll_2025.parquet"),
        ("20260105", "20261110", f"{ROLL}/m_score_2026_pit.parquet",
         "/data/l2_study/panel_2026/ds_roll_2026.parquet"),
    ]
    for a, b, model, out in jobs:
        if not os.path.exists(model):
            raise SystemExit(f"模型文件不存在，先跑 v12 + v12b: {model}")
        cmd = ["python", "backend/scripts/tick/v2_daily_score.py",
               "--start", a, "--end", b, "--top", "0",
               "--breadth", "/data/l2_study/panel_2026/stock_breadth.parquet",
               "--model", model, "--model-weight", "4", "--out", out]
        r = subprocess.run(cmd, capture_output=True, text=True)
        print(f"[score] {out} rc={r.returncode}", flush=True)
        if r.returncode != 0:
            print(r.stderr[-800:])
        # the score builder silently drops a missing model file; verify it landed
        s = pd.read_parquet(out)
        print(f"        rows={len(s)} days={s.day.nunique()} "
              f"score mean={s.score.mean():.4f}", flush=True)


def run(panel, score, a, b):
    cmd = (["python", "backend/scripts/tick/v2_cycle_sim.py"] + V3
           + ["--panel", panel, "--score", score, "--start", a, "--end", b])
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    m = re.search(r"\[result\] final=([\d,]+) ret=([+-][\d.]+)% mdd=([+-][\d.]+)% trades=(\d+)", out)
    t = re.search(r"\[trades\] win=(\d+)% avg=([+-]?\d+)", out)
    if not m:
        return None
    return {"ret": float(m.group(2)), "mdd": float(m.group(3)), "n": int(m.group(4)),
            "win": t.group(1) if t else "-", "avg": t.group(2) if t else "-"}


def main():
    build_scores()
    print("\n[A] 2025-04-01 ~ 12-31 连续账户")
    for name, score in (("平台模型(2026回填)", "/data/l2_study/panel_v2/ds_w4_2025h2.parquet"),
                        ("滚动模型(2019-2024训练)", "/data/l2_study/panel_v2/ds_roll_2025.parquet")):
        r = run("/data/l2_study/panel_v2", score, "20250401", "20251231")
        print(f"  {name:24s} " + ("no trades" if not r else
              f"收益{r['ret']:+.2f}% 回撤{r['mdd']:+.2f}% 笔数{r['n']} 胜率{r['win']}% 笔均{r['avg']}"))

    print("\n[B] 10 个窗口")
    print(f"  {'window':9s} {'平台模型':>18s} {'滚动模型':>18s}")
    tot_a = tot_b = 0.0
    for name, panel, a, b in WINDOWS:
        if not os.path.isdir(panel):
            continue
        if name == "2025-08":
            sa = "/data/l2_study/panel_v2/ds_w4_2025.parquet"
            sb = "/data/l2_study/panel_v2/ds_roll_2025.parquet"
        elif name == "2026-11":
            sa = "/data/l2_study/panel_2026/ds_w4_nov.parquet"
            sb = "/data/l2_study/panel_2026/ds_roll_2026.parquet"
        else:
            sa = "/data/l2_study/panel_2026/ds_w4.parquet"
            sb = "/data/l2_study/panel_2026/ds_roll_2026.parquet"
        ra, rb = run(panel, sa, a, b), run(panel, sb, a, b)
        if ra:
            tot_a += ra["ret"]
        if rb:
            tot_b += rb["ret"]
        fa = "-" if not ra else f"{ra['ret']:+6.2f}% n={ra['n']:<3d} w{ra['win']:>3s}"
        fb = "-" if not rb else f"{rb['ret']:+6.2f}% n={rb['n']:<3d} w{rb['win']:>3s}"
        print(f"  {name:9s} {fa:>18s} {fb:>18s}")
    print(f"  {'TOTAL':9s} {tot_a:+17.2f}% {tot_b:+17.2f}%")


if __name__ == "__main__":
    main()
