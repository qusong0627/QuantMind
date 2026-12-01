#!/usr/bin/env python3
"""Part 4: is the LHB non-limit-up edge the overnight gap (i.e. "buy the gap
down at the open") and is it stable month by month?

Decomposition for the same pool:
    T close -> T+1 open   = gap        (NOT capturable: we don't know the list
                                        until after T close, and we cannot buy
                                        at T close)
    T+1 open -> T+1 close = intraday   (capturable: opening auction + close)

Then monthly P&L of "buy every non-limit-up LHB name at T+1 open, sell at
T+1 close", equal weight, 0.15% and 0.25% cost.
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
SM = "/data/quantdb/2_base_sector/smart_money"


def load_daily(start="20231201", end="20261110"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "high", "low", "close",
                                        "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    return p.sort_values(["symbol", "day"], kind="mergesort")


def main():
    p = load_daily()
    g = p.groupby("symbol", sort=False)
    p["prev_close"] = g["close"].shift(1)
    p["n_open"] = g["open"].shift(-1)
    p["n_close"] = g["close"].shift(-1)
    p["gap"] = p.n_open / p.close - 1
    p["intra"] = p.n_close / p.n_open - 1
    p["tot"] = p.n_close / p.close - 1
    p["day_ret"] = p.close / p.prev_close - 1
    p["limit_up"] = p.close >= (p.prev_close * 1.098).round(2) - 0.005
    p["yr"] = p.day.str[:4]
    p["mo"] = p.day.str[:6]

    det = pd.read_parquet(f"{SM}/lhb_detail.parquet")
    det["trade_date"] = det.trade_date.astype(str).str.replace("-", "")
    det = det[["trade_date", "symbol"]].drop_duplicates().rename(columns={"trade_date": "day"})
    m = p[p.day >= "20240101"].merge(det, on=["day", "symbol"], how="inner")
    nl = m[~m.limit_up & (m.volume > 0)].dropna(subset=["intra", "gap"]).copy()
    print(f"[pool] 龙虎榜非涨停 n={len(nl)} days={nl.day.nunique()}", flush=True)

    print("\n[分解] 跳空 vs 日内（按年）")
    for yr in ("2024", "2025", "2026"):
        s = nl[nl.yr == yr]
        print(f"  {yr}: n={len(s):6d} 跳空{s.gap.mean():+.3%} "
              f"日内{s.intra.mean():+.3%} 合计{s.tot.mean():+.3%} "
              f"| 中位 跳空{s.gap.median():+.3%} 日内{s.intra.median():+.3%}")

    print("\n[分月] 全池等权 开盘买→收盘卖（毛 / 扣0.15% / 扣0.25%）")
    d = nl.groupby(["mo", "yr"]).intra.mean().reset_index()
    rows = []
    for mo, s in d.groupby("mo"):
        if len(s) == 0:
            continue
        rows.append((mo, s.yr.iloc[0], s.intra.mean(), (s.intra - 0.0015).mean(),
                     (s.intra - 0.0025).mean(), len(s)))
    t = pd.DataFrame(rows, columns=["mo", "yr", "gross", "net15", "net25", "days"])
    for yr in ("2024", "2025", "2026"):
        s = t[t.yr == yr]
        if s.empty:
            continue
        neg = int((s.gross <= 0).sum())
        print(f"  {yr}: 月数={len(s)} 月均毛{s.gross.mean():+.3%} "
              f"扣15bp月均{s.net15.mean():+.3%} 扣25bp月均{s.net25.mean():+.3%} "
              f"负月={neg} 最差月{s.gross.min():+.3%} 最好月{s.gross.max():+.3%}")

    print("\n  2026 逐月:")
    s26 = t[t.yr == "2026"]
    print(s26[["mo", "days", "gross", "net15"]].round(4).to_string(index=False))

    print("\n[流动性分层] 按当日成交额四分位（2026）")
    s = nl[nl.yr == "2026"].copy()
    s["amtq"] = pd.qcut(s.amount.rank(method="first"), 4, labels=False)
    print(s.groupby("amtq").agg(n=("intra", "size"), amt_wan=("amount", "median"),
                                gap=("gap", "mean"), intra=("intra", "mean"),
                                tot=("tot", "mean")).round(4).to_string())

    print("\n[市值/价格分层] 2026 按收盘价")
    s = nl[nl.yr == "2026"].copy()
    s["pq"] = pd.qcut(s.close.rank(method="first"), 4, labels=False)
    print(s.groupby("pq").agg(n=("intra", "size"), px=("close", "median"),
                              gap=("gap", "mean"), intra=("intra", "mean")).round(4).to_string())

    print("\n[后段衰减检查] 2026H2 逐月")
    s = nl[(nl.day >= "20260701")]
    print(s.groupby("mo").agg(n=("intra", "size"), gap=("gap", "mean"),
                              intra=("intra", "mean")).round(4).to_string())


if __name__ == "__main__":
    main()
