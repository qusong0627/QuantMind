#!/usr/bin/env python3
"""Part 3: decompose the LHB non-limit-up edge.

Questions:
  a) why is the median open->close exactly 0?  (suspended / stale rows?)
  b) is the edge just short-term reversal of big down days (already exploited
     by the 3-cycle system), or does it survive inside up days?
  c) does the contrarian LHB-ratio signal hold inside each pct_chg bucket?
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


def bucket(s):
    return pd.cut(s, [-1, -0.07, -0.04, -0.02, 0.0, 0.02, 0.04, 0.07, 0.095, 1],
                  labels=["<-7%", "-7~-4", "-4~-2", "-2~0", "0~2", "2~4", "4~7",
                          "7~9.5", ">9.5"])


def main():
    p = load_daily()
    g = p.groupby("symbol", sort=False)
    p["n_open"] = g["open"].shift(-1)
    p["n_close"] = g["close"].shift(-1)
    p["ret_oc"] = p.n_close / p.n_open - 1
    p["ret_co"] = p.close / p.open - 1
    p["prev_close"] = g["close"].shift(1)
    p["day_ret"] = p.close / p.prev_close - 1
    p["yr"] = p.day.str[:4]

    print("[a] 零收益行占比（open==close）")
    for yr in ("2024", "2025", "2026"):
        s = p[p.yr == yr]
        z = s.ret_co.abs() < 1e-9
        print(f"  {yr}: 当日零幅 {z.mean():.2%} | 其中成交量=0 占 "
              f"{(s.loc[z, 'volume'] == 0).mean():.1%} | "
              f"次日开盘=收盘 {(s.ret_oc.abs() < 1e-9).mean():.2%} | "
              f"成交量=0 行占比 {(s.volume == 0).mean():.2%}")

    seat = pd.read_parquet(f"{SM}/lhb_seat.parquet")
    seat["trade_date"] = seat.trade_date.astype(str).str.replace("-", "")
    det = pd.read_parquet(f"{SM}/lhb_detail.parquet")
    det["trade_date"] = det.trade_date.astype(str).str.replace("-", "")
    det = det[["trade_date", "symbol", "pct_chg", "lhb_net_buy", "market_amount"]]
    det = det.drop_duplicates(["trade_date", "symbol"]).rename(columns={"trade_date": "day"})
    m = p[p.day >= "20240101"].dropna(subset=["ret_oc"]).merge(det, on=["day", "symbol"], how="inner")
    m["lhb_ratio"] = m.lhb_net_buy / m.market_amount.replace(0, np.nan)
    m["limit_up"] = m.close >= (m.prev_close * 1.098).round(2) - 0.005
    nl = m[~m.limit_up & (m.volume > 0)].copy()
    nl["b"] = bucket(nl.day_ret)
    print(f"\n[b] 龙虎榜非涨停按当日涨跌幅（有效成交 n={len(nl)}）")
    t = nl.pivot_table(index="b", columns="yr", values="ret_oc",
                       aggfunc=["size", "mean"], observed=False)
    print(t.round(4).to_string())

    print("\n[c] 每个涨幅桶内 lhb_ratio 五分位（q0=净买最少, q4=净买最多）的次日开盘->收盘")
    for yr in ("2024", "2025", "2026"):
        s = nl[(nl.yr == yr)].dropna(subset=["lhb_ratio"]).copy()
        s["q"] = pd.qcut(s.lhb_ratio.rank(method="first"), 5, labels=False, duplicates="drop")
        piv = s.pivot_table(index="b", columns="q", values="ret_oc", aggfunc="mean",
                            observed=False).round(4)
        cnt = s.pivot_table(index="b", columns="q", values="ret_oc", aggfunc="size",
                            observed=False)
        print(f"\n  --- {yr} ---")
        print(piv.to_string())
        print("  样本数:")
        print(cnt.to_string())

    print("\n[d] 单纯的'当日大跌次日反转'（不要求龙虎榜），同期对照")
    allp = p[p.day >= "20240101"].dropna(subset=["ret_oc"])
    allp = allp[allp.volume > 0].copy()
    allp["b"] = bucket(allp.day_ret)
    t2 = allp.pivot_table(index="b", columns="yr", values="ret_oc",
                          aggfunc=["size", "mean"], observed=False)
    print(t2.round(4).to_string())


if __name__ == "__main__":
    main()
