#!/usr/bin/env python3
"""Layer 1b: the sentiment signal lives in the overnight gap, not intraday.

Tradable form: on day T at 14:57 the day's breadth is already known (nearly all
names have traded). Buy the equal-weight basket at the close, sell at T+1 09:25.
That is T+1 compliant (one overnight hold) and needs no intraday data.

Compares three legs by within-year breadth quintile:
    overnight  T close -> T+1 open      (the tradable leg)
    intraday   T+1 open -> T+1 close
    close-close
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

BREADTH = "/data/quantdb/5_technical_derived/market_breadth/trin_daily.parquet"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"


def market_returns():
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
    p = p[p.amount > 0].sort_values(["symbol", "day"], kind="mergesort")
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
    m = market_returns()
    d = b.join(m, how="left")
    d["f_oc"] = d.oc.shift(-1)
    d["f_co"] = d.co.shift(-1)
    d["f_cc"] = d.cc.shift(-1)
    # the tradable overnight leg: buy at T close, sell at T+1 open
    d["on_ret"] = d.oc.shift(-1)
    d["yr"] = d.index.year
    return d


def main():
    d = build()
    print(f"[data] {d.index.min().date()} ~ {d.index.max().date()}")

    print("\n[基准] 无条件三腿均值（全市场等权）")
    for yr in range(2016, 2027):
        s = d[d.yr == yr]
        if len(s) < 60:
            continue
        print(f"  {yr}: 隔夜{s.on_ret.mean():+.4%} 日内{s.f_co.mean():+.4%} "
              f"收收{s.f_cc.mean():+.4%} 天数{len(s)}")

    print("\n[分年广度五分位 -> 次日三腿]  q0=最弱, q4=最强")
    for yr in (2024, 2025, 2026):
        s = d[d.yr == yr].dropna(subset=["breadth_up", "on_ret", "f_co"]).copy()
        if len(s) < 60:
            continue
        s["q"] = pd.qcut(s.breadth_up.rank(method="first"), 5, labels=False)
        g = s.groupby("q").agg(n=("on_ret", "size"), 隔夜=("on_ret", "mean"),
                               日内=("f_co", "mean"), 收收=("f_cc", "mean"),
                               夜跌02=("on_ret", lambda z: (z < -0.02).mean()))
        print(f"\n  --- {yr} ---")
        print((g.set_index(g.index.astype(int)) * 1).round(4).to_string())

    print("\n[可交易] 只做得天广度前20%的日子：T日14:57收盘买、T+1开盘卖")
    for yr in range(2016, 2027):
        s = d[d.yr == yr].dropna(subset=["breadth_up", "on_ret"]).copy()
        if len(s) < 60:
            continue
        s["q"] = pd.qcut(s.breadth_up.rank(method="first"), 5, labels=False)
        top = s[s.q == 4]
        base = s.on_ret.mean()
        net = (top.on_ret - 0.0010).mean()   # 0.10% round trip on the basket
        print(f"  {yr}: 天数{len(top):3d} 隔夜毛{top.on_ret.mean():+.4%} "
              f"扣费{net:+.4%} 对比全样本{base:+.4%} 增量{top.on_ret.mean()-base:+.4%} "
              f"隔夜胜率{(top.on_ret > 0).mean():.0%}")

    print("\n[可交易·反向] 只做得天广度后20%的日子（同一腿）")
    for yr in range(2016, 2027):
        s = d[d.yr == yr].dropna(subset=["breadth_up", "on_ret"]).copy()
        if len(s) < 60:
            continue
        s["q"] = pd.qcut(s.breadth_up.rank(method="first"), 5, labels=False)
        bot = s[s.q == 0]
        net = (bot.on_ret - 0.0010).mean()
        print(f"  {yr}: 天数{len(bot):3d} 隔夜毛{bot.on_ret.mean():+.4%} 扣费{net:+.4%} "
              f"隔夜胜率{(bot.on_ret > 0).mean():.0%}")

    print("\n[连续分] 用前一日广度五分位 × 当日五分位的 5x5 隔夜矩阵（2024-2026）")
    s = d[d.yr >= 2024].dropna(subset=["breadth_up", "on_ret"]).copy()
    s["q"] = s.groupby("yr").breadth_up.transform(
        lambda z: pd.qcut(z.rank(method="first"), 5, labels=False))
    s["q_prev"] = s.groupby("yr").breadth_up.shift(1)
    s["qp"] = s.groupby("yr").q_prev.transform(
        lambda z: pd.qcut(z.rank(method="first"), 5, labels=False))
    print(s.pivot_table(index="qp", columns="q", values="on_ret", aggfunc="mean").round(4).to_string())
    print("样本数:")
    print(s.pivot_table(index="qp", columns="q", values="on_ret", aggfunc="size").to_string())


if __name__ == "__main__":
    main()
