#!/usr/bin/env python3
"""Part 6: respect T+1. A-shares bought today cannot be sold today.

Tradable variants after the LHB / big-move signal on day T:
   a) buy T+1 open, sell T+2 open   (hold one overnight)
   b) buy T+1 open, sell T+2 close
   c) buy T+1 open, sell T+3 close
   d) buy T+1 close, sell T+2 close (control: skip the gap)

Also runs the same rule on 2018-2023 daily data as a pre-period check
(the LHB file starts 2023-10, so pre-period uses the price/volume rule only).
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
SM = "/data/quantdb/2_base_sector/smart_money"
COST = 0.0015


def load_daily(start="20180101", end="20261110"):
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


def feats(p):
    g = p.groupby("symbol", sort=False)
    p["prev_close"] = g["close"].shift(1)
    p["day_ret"] = p.close / p.prev_close - 1
    p["o1"] = g["open"].shift(-1)
    p["c1"] = g["close"].shift(-1)
    p["o2"] = g["open"].shift(-2)
    p["c2"] = g["close"].shift(-2)
    p["c3"] = g["close"].shift(-3)
    p["c5"] = g["close"].shift(-5)
    p["v_oo"] = p.o2 / p.o1 - 1
    p["v_oc2"] = p.c2 / p.o1 - 1
    p["v_oc3"] = p.c3 / p.o1 - 1
    p["v_oc5"] = p.c5 / p.o1 - 1
    p["v_cc1"] = p.c1 / p.c1 - 1  # placeholder removed below
    p["v_c1c2"] = p.c2 / p.c1 - 1
    p["limit_up"] = p.close >= (p.prev_close * 1.098).round(2) - 0.005
    p["limit_dn"] = p.close <= (p.prev_close * 0.902).round(2) + 0.005
    p["yr"] = p.day.str[:4]
    return p


def report(x, label, cols=("v_oo", "v_oc2", "v_oc3", "v_oc5", "v_c1c2")):
    print(f"\n  {label}")
    for yr in sorted(x.yr.unique()):
        s = x[x.yr == yr]
        if len(s) < 100:
            continue
        parts = []
        for c in cols:
            v = s[c].dropna()
            if len(v) == 0:
                continue
            parts.append(f"{c.replace('v_', ''):5s} {v.mean()-COST:+.2%}")
        print(f"    {yr} n={len(s):7d} " + " | ".join(parts))


def main():
    p = load_daily()
    p = feats(p)
    det = pd.read_parquet(f"{SM}/lhb_detail.parquet")
    det["trade_date"] = det.trade_date.astype(str).str.replace("-", "")
    det = det[["trade_date", "symbol"]].drop_duplicates().rename(columns={"trade_date": "day"})
    det["on_lhb"] = True
    p = p.merge(det, on=["day", "symbol"], how="left")
    p["on_lhb"] = p.on_lhb.fillna(False).astype(bool)
    p = p[(p.volume > 0) & (p.amount >= 5000)].copy()   # >= 50M CNY, excludes illiquid

    print("[A] 龙虎榜非涨停（可用期 2024-2026）T+1 约束下")
    lhb = p[p.on_lhb & ~p.limit_up]
    report(lhb, "全部龙虎榜非涨停")

    print("\n[B] 大波动+流动性 规则（不含龙虎榜信息，可覆盖 2018-2026）")
    rule = p[~p.limit_up & (p.day_ret <= -0.04)]
    report(rule, "当日跌≥4%、非跌停")

    print("\n[C] 反向：当日涨≥7%、非涨停")
    up = p[~p.limit_up & (p.day_ret >= 0.07)]
    report(up, "当日涨≥7%、非涨停")

    print("\n[D] 当日跌≥4% 且 成交额≥2亿（更严的流动性）")
    rule2 = p[~p.limit_up & (p.day_ret <= -0.04) & (p.amount >= 20000)]
    report(rule2, "跌≥4%、成交额≥2亿")

    print("\n[E] 分年样本量（跌≥4%规则）")
    print(rule.groupby("yr").size().to_string())

    print("\n[F] 可投资组合：每日最多取 N 只（按当日成交额最大优先），500k 等权")
    for N in (10, 20, 30):
        for yr in sorted(rule.yr.unique()):
            s = rule[rule.yr == yr].dropna(subset=["v_oc2"]).copy()
            s["rk"] = s.groupby("day").amount.rank(ascending=False, method="first")
            sel = s[s.rk <= N]
            d = sel.groupby("day").v_oc2.mean()
            if len(d) < 20:
                continue
            eq = (1 + d - COST).cumprod()
            shp = (d - COST).mean() / (d - COST).std() * np.sqrt(250)
            print(f"    N={N:2d} {yr}: 天数{len(d):3d} 日均{(d-COST).mean():+.3%} "
                  f"夏普{shp:.2f} 累计{eq.iloc[-1]-1:+.1%} 回撤{(eq/eq.cummax()-1).min():.1%}")
        print()


if __name__ == "__main__":
    main()
