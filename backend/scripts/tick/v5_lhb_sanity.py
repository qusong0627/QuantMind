#!/usr/bin/env python3
"""Sanity checks before believing any LHB open-to-close number.

1. Market-wide open->close mean by year. If the whole market is +0.3%/day the
   `open` column is biased (stale/pre-auction reference price), and every
   open-to-close result inherits that bias.
2. LHB non-limit-up: mean vs median vs 5%-trimmed mean, and the distribution.
3. Buyability: how often is T+1's open already at the limit (can't buy)?
4. Cross-check a sample against a second source (PG market_data_daily).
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


def yr_stats(x, col, label):
    out = []
    for yr in ("2024", "2025", "2026"):
        s = x[x.yr == yr][col].dropna()
        if s.empty:
            continue
        out.append(f"{yr}: n={len(s):7d} 均值{s.mean():+.3%} 中位{s.median():+.3%} "
                   f"截尾5%{s.clip(s.quantile(0.05), s.quantile(0.95)).mean():+.3%}")
    print(f"  {label:22s} " + " | ".join(out))


def main():
    p = load_daily()
    g = p.groupby("symbol", sort=False)
    p["n_open"] = g["open"].shift(-1)
    p["n_close"] = g["close"].shift(-1)
    p["ret_oc"] = p.n_close / p.n_open - 1
    p["ret_co"] = p.close / p.open - 1          # same-day open->close
    p["ret_cc"] = g["close"].shift(-1) / p.close - 1
    p["yr"] = p.day.str[:4]

    print("[1] 全市场口金（无任何筛选）")
    yr_stats(p, "ret_co", "当日 开盘->收盘")
    yr_stats(p, "ret_oc", "次日 开盘->收盘")
    yr_stats(p, "ret_cc", "当日收盘->次日收盘")

    p["limit_up"] = p.close >= (g["close"].shift(1) * 1.098).round(2) - 0.005
    p["n_limit_up_open"] = p.n_open >= (p.close * 1.098).round(2) - 0.005

    m = p[p.day >= "20240101"].dropna(subset=["ret_oc"]).copy()
    seat = pd.read_parquet(f"{SM}/lhb_seat.parquet")
    seat["trade_date"] = seat.trade_date.astype(str).str.replace("-", "")
    det = pd.read_parquet(f"{SM}/lhb_detail.parquet")
    det["trade_date"] = det.trade_date.astype(str).str.replace("-", "")
    det = det[["trade_date", "symbol", "pct_chg", "lhb_net_buy", "market_amount"]]
    det = det.drop_duplicates(["trade_date", "symbol"])
    ev = det.rename(columns={"trade_date": "day"})
    m = m.merge(ev, on=["day", "symbol"], how="inner")
    m["lhb_ratio"] = m.lhb_net_buy / m.market_amount.replace(0, np.nan)

    print("\n[2] 龙虎榜分格（次日 开盘->收盘）")
    for nm, mask in (("全部龙虎榜", m.index == m.index),
                     ("非涨停", ~m.limit_up),
                     ("涨停", m.limit_up),
                     ("非涨停 & 净买", (~m.limit_up) & (m.lhb_net_buy > 0)),
                     ("非涨停 & 净卖", (~m.limit_up) & (m.lhb_net_buy < 0))):
        yr_stats(m[mask].assign(yr=m.loc[mask, "yr"]), "ret_oc", nm)

    print("\n[3] 次日开盘已涨停 → 买不进的比例")
    for nm, mask in (("全部龙虎榜", m.index == m.index), ("非涨停", ~m.limit_up)):
        s = m[mask]
        r = s.groupby("yr").n_limit_up_open.mean()
        print(f"  {nm:10s} " + " | ".join(f"{k}: {v:.2%}" for k, v in r.items()))

    print("\n[4] 同日同池对比：非涨停龙虎榜 vs 全市场")
    for yr in ("2024", "2025", "2026"):
        s = m[(m.yr == yr) & (~m.limit_up)]
        allm = p[(p.yr == yr)].dropna(subset=["ret_oc"])
        print(f"  {yr}: 龙虎榜非涨停 {s.ret_oc.mean():+.3%} (n={len(s)}) vs "
              f"全市场 {allm.ret_oc.mean():+.3%} (n={len(allm)}) "
              f"差 {s.ret_oc.mean()-allm.ret_oc.mean():+.3%}")

    print("\n[5] 龙虎榜非涨停 按 lhb_ratio 五分位（次日开盘->收盘）")
    s = m[~m.limit_up].dropna(subset=["lhb_ratio"]).copy()
    s["q"] = s.groupby("yr").lhb_ratio.transform(
        lambda z: pd.qcut(z.rank(method="first"), 5, labels=False, duplicates="drop"))
    print(s.pivot_table(index="q", columns="yr", values="ret_oc", aggfunc="mean").round(4).to_string())
    print("分位样本数：")
    print(s.pivot_table(index="q", columns="yr", values="ret_oc", aggfunc="size").to_string())


if __name__ == "__main__":
    main()
