#!/usr/bin/env python3
"""Capacity: how big can this book get before the fills stop being real?

Runs the strictest realistic fill model (must trade THROUGH the limit, and the
order can only fill from the minute after the signal) over every window, then
measures each entry against the minute it actually filled:

    participation = notional / (minute amount)
    depth_cover   = notional / (5-level depth in CNY)

Reports the distribution, the share of entries above common participation
limits, and how P&L varies with participation.
"""
from __future__ import annotations

import glob
import os
import re
import subprocess

import numpy as np
import pandas as pd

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
      "--strict-fill", "--fill-start", "1",
      "--fall-table", "/data/l2_study/fall_model_pit.parquet"]


def main():
    rows = []
    for name, panel, score, a, b in WINDOWS:
        if not os.path.isdir(panel):
            continue
        cmd = (["python", "backend/scripts/tick/v2_cycle_sim.py", "--capital", "500000"]
               + V2 + ["--panel", panel, "--score", score, "--start", a, "--end", b])
        out = subprocess.run(cmd, capture_output=True, text=True).stdout
        m = re.search(r"\[result\] final=([\d,]+) ret=([+-][\d.]+)%", out)
        f = f"{panel}/cyc_trades.csv"
        if not os.path.exists(f):
            continue
        d = pd.read_csv(f)
        d["win"] = name
        rows.append(d)
        print(f"{name}: ret={m.group(2) if m else '?'}% trades={len(d)}", flush=True)
    t = pd.concat(rows, ignore_index=True)
    t["notional"] = t.entry_px * t.qty
    t["min_amt"] = t.entry_amt5 / 5.0
    t["partic"] = t.notional / t.min_amt.replace(0, np.nan)
    t["depth_cny"] = t.entry_depth * t.entry_px
    t["dcov"] = t.notional / t.depth_cny.replace(0, np.nan)

    print(f"\n[样本] {len(t)} 笔，{t.day.nunique()} 个交易日，单笔名义中位 "
          f"{t.notional.median():.0f} 元")
    print("\n[参与率 = 本笔名义 / 成交当分钟成交额]")
    print(t.partic.describe(percentiles=[.5, .75, .9, .95, .99]).round(4).to_string())
    for thr in (0.01, 0.02, 0.05, 0.10, 0.20):
        print(f"  参与率 >{thr:4.0%}: {(t.partic > thr).mean():6.1%} 笔")

    print("\n[深度覆盖 = 本笔名义 / 五档挂单总额]")
    print(t.dcov.describe(percentiles=[.5, .75, .9, .95, .99]).round(4).to_string())

    print("\n[按参与率分组看每笔盈亏]")
    t["pb"] = pd.cut(t.partic, [-1, 0.01, 0.05, 0.10, 0.20, 9],
                     labels=["<1%", "1-5%", "5-10%", "10-20%", ">20%"])
    g = t.groupby("pb", observed=False).agg(
        n=("pnl", "size"), 每笔=("pnl", "mean"), 胜率=("pnl", lambda z: (z > 0).mean()),
        名义=("notional", "median"))
    print(g.round(3).to_string())

    print("\n[资金放大到 N 倍时的参与率中位/95分位]")
    for mult in (1, 2, 5, 10, 20, 50):
        p = t.partic * mult
        print(f"  {mult:3d}x ({500000*mult/1e4:6.0f}万): 中位{p.median():.2%} "
              f"95分位{p.quantile(0.95):.2%} 超过10%的笔数占比{(p > 0.10).mean():.1%}")

    print("\n[窗口盈亏（严格成交口径）]")
    print(t.groupby("win").pnl.agg(["size", "sum", "mean"]).round(1).to_string())

    print("\n[利润集中度：按参与率分组的盈亏贡献]")
    tot = t.pnl.sum()
    g2 = t.groupby("pb", observed=False).pnl.agg(["size", "sum"])
    g2["占总盈亏"] = g2["sum"] / tot
    print(g2.round(3).to_string())
    print(f"  总盈亏 {tot:.0f} 元")

    print("\n[去掉高参与率笔数后的总盈亏]")
    for thr in (0.05, 0.10, 0.20, 0.30):
        sub = t[(t.partic <= thr) | t.partic.isna()]
        print(f"  只保留参与率 <={thr:4.0%}: {len(sub):3d} 笔 盈亏 {sub.pnl.sum():+9.0f} 元 "
              f"（原 {len(t)} 笔 {tot:+.0f}）")

    print("\n[按名义金额上限缩放：把单笔名义压到不超过 N 元]")
    for cap in (5000, 8000, 10000, 12500):
        scale = np.minimum(1.0, cap / t.notional)
        # 手续费按比例缩放（最低 5 元佣金粗算）
        pnl = t.pnl * scale
        print(f"  单笔上限 {cap:5d} 元: 缩放后盈亏 {pnl.sum():+9.0f} 元 "
              f"（平均缩放 {scale.mean():.0%}）")

    t.to_parquet("/data/l2_study/cap_trades.parquet", index=False)
    print("\n[out] /data/l2_study/cap_trades.parquet")


if __name__ == "__main__":
    main()
