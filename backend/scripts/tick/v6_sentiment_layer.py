#!/usr/bin/env python3
"""Layer 1: market / sentiment — does day-T breadth predict day-T+1?

Data : data/quantdb/5_technical_derived/market_breadth/trin_daily.parquet
       (the same panel behind the platform's 大盘情绪 board), 2016-2026.
Target: equal-weight market return on T+1, measured three ways
        - overnight  (T close -> T+1 open)
        - intraday   (T+1 open -> T+1 close)   <- what an intraday book earns
        - close-close(T close -> T+1 close)
Split : fit/select 2016-2023, validate 2024-2025, test 2026.

Two questions, deliberately separated:
  Q1 prediction  : rank IC of each raw feature vs the T+1 target.
  Q2 risk        : P(next-day market drops > 2%) by sentiment bucket — a gate
                   can still be worth using even when the mean IC is ~0.
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

BREADTH = "/data/quantdb/5_technical_derived/market_breadth/trin_daily.parquet"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"

FEATS = [
    "breadth_up", "limit_balance", "pct_above_ma20", "pct_above_ma60", "hl_balance",
    "trin_amt", "adr", "mcclellan", "ret_ew", "disp", "amt_ratio",
    "idx_mom20", "idx_dist_ma60",
]


def market_returns():
    """Equal-weight market open->close and close->close from daily bars."""
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if d < "20150101":
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "close", "amount"])
        x["day"] = d
        rows.append(x)
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p[p.amount > 0]
    p = p.sort_values(["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["prev_close"] = g["close"].shift(1)
    p["co"] = p.close / p.open - 1
    p["cc"] = p.close / p.prev_close - 1
    p["oc"] = p.open / p.prev_close - 1
    d = p.groupby("day").agg(co=("co", "mean"), cc=("cc", "mean"), oc=("oc", "mean"),
                             n=("co", "size"))
    d.index = pd.to_datetime(d.index)
    return d


def build():
    b = pd.read_parquet(BREADTH)
    b["date"] = pd.to_datetime(b["date"])
    b = b.sort_values("date").set_index("date")
    b["breadth_up"] = b.n_up / b.n_total.replace(0, np.nan)
    b["limit_balance"] = (b.n_limit_up - b.n_limit_down) / b.n_total.replace(0, np.nan)
    b["hl_balance"] = (b.n_high_52w - b.n_low_52w) / b.n_total.replace(0, np.nan)
    b["ret_ew"] = b.ret_equal_weight / 100.0
    b["disp"] = b.ret_disp / 100.0
    b["amt_ratio"] = b.amt_total / b.amt_total.rolling(20, min_periods=10).mean()
    idx = b["close_000852.SH"]
    b["idx_mom20"] = idx / idx.shift(20) - 1
    ma60 = idx.rolling(60, min_periods=40).mean()
    b["idx_dist_ma60"] = idx / ma60 - 1
    m = market_returns()
    d = b.join(m, how="left")
    # forward targets: T+1's returns, known only after T+1 closes
    d["f_co"] = d.co.shift(-1)
    d["f_cc"] = d.cc.shift(-1)
    d["f_oc"] = d.oc.shift(-1)
    d["f2_cc"] = d.cc.shift(-2)
    return d


def ic_by_year(d, col, target):
    out = []
    for yr in range(2016, 2027):
        s = d[d.index.year == yr][[col, target]].dropna()
        if len(s) < 60:
            continue
        ic = s[col].rank().corr(s[target].rank())
        out.append((yr, ic, len(s)))
    return out


def main():
    d = build()
    print(f"[data] {d.index.min().date()} ~ {d.index.max().date()} rows={len(d)}")

    for target, lbl in (("f_co", "次日 开盘->收盘"), ("f_cc", "次日 收盘->收盘"),
                        ("f_oc", "次日 隔夜")):
        print(f"\n[Q1 rank IC] 信号(T) vs {lbl}")
        print(f"  {'feature':14s} " + " ".join(f"{y:>6d}" for y in range(2016, 2027)))
        for c in FEATS:
            vals = dict((y, ic) for y, ic, _ in ic_by_year(d, c, target))
            line = " ".join(f"{vals.get(y, float('nan')):+6.3f}" for y in range(2016, 2027))
            print(f"  {c:14s} {line}")

    print("\n[Q2 风险] 用当日广度分桶，看次日尾跌概率")
    d["bq"] = pd.qcut(d.breadth_up.rank(method="first"), 5, labels=False)
    for yr in (2024, 2025, 2026):
        s = d[d.index.year == yr].dropna(subset=["f_co", "bq"])
        if len(s) < 60:
            continue
        g = s.groupby("bq").f_co.agg(
            n="size", mean="mean",
            p_down2=lambda z: (z < -0.02).mean(),
            p_up2=lambda z: (z > 0.02).mean())
        print(f"\n  --- {yr} ---")
        print(g.round(4).to_string())

    print("\n[Q3] 极值桶：涨停家数占比 与 次日")
    d["lu_ratio"] = d.n_limit_up / d.n_total
    d["luq"] = pd.qcut(d.lu_ratio.rank(method="first"), 5, labels=False)
    for yr in (2024, 2025, 2026):
        s = d[d.index.year == yr].dropna(subset=["f_co", "luq"])
        if len(s) < 60:
            continue
        g = s.groupby("luq").f_co.agg(n="size", mean="mean",
                                      p_down2=lambda z: (z < -0.02).mean())
        print(f"  {yr}: " + " | ".join(
            f"q{int(q)} {r['mean']:+.3%}/跌2%{r['p_down2']:.1%}" for q, r in g.iterrows()))

    print("\n[Q4] 复合情绪分（2016-2023 定符号，扩张窗口 z 分数）")
    train = d[d.index.year <= 2023]
    signs = {}
    for c in FEATS:
        s = train[[c, "f_co"]].dropna()
        if len(s) < 200:
            continue
        ic = s[c].rank().corr(s.f_co.rank())
        signs[c] = np.sign(ic) if abs(ic) > 0.01 else 0.0
    print("  入选（|IC|>0.01）:", {k: int(v) for k, v in signs.items() if v})
    z = pd.DataFrame(index=d.index)
    for c, sg in signs.items():
        if sg == 0:
            continue
        mu = d[c].expanding(250).mean()
        sd = d[c].expanding(250).std()
        z[c] = sg * ((d[c] - mu) / sd.replace(0, np.nan))
    comp = z.mean(axis=1, skipna=True)
    d["comp"] = comp
    for yr in (2024, 2025, 2026):
        s = d[d.index.year == yr].dropna(subset=["comp", "f_co"]).copy()
        if len(s) < 60:
            continue
        s["cq"] = pd.qcut(s.comp.rank(method="first"), 5, labels=False)
        g = s.groupby("cq").f_co.agg(n="size", mean="mean",
                                     p_down2=lambda zz: (zz < -0.02).mean())
        print(f"  {yr}: " + " | ".join(
            f"q{int(q)} {r['mean']:+.3%}/跌2%{r['p_down2']:.1%}" for q, r in g.iterrows()))


if __name__ == "__main__":
    main()
