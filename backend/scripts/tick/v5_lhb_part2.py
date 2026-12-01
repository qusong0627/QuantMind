#!/usr/bin/env python3
"""LHB study, part 2: rank IC, corrected portfolios, and the avoid-list test.

Part 1 (v5_lhb_study.py) found:
  - institutional net-buy intensity has NO monotonic link to next-day returns;
  - the dragon-tiger TOTAL net-buy ratio is *negatively* ordered in all 3 years
    (top quintile underperforms) -> a contrarian / avoid signal;
  - limit-up names are negative next-day regardless of institution side,
    but net-sell limit-ups are the worst cell in all 3 years.

Part 2 pins down: rank IC per year, a corrected signed portfolio, and whether
the avoid rule actually improves an equal-weight LHB base pool.
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

SM = "/data/quantdb/2_base_sector/smart_money"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
COST = 0.0025


def load_daily(start="20230901", end="20261110"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "close", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    return p.sort_values(["symbol", "day"], kind="mergesort")


def build():
    seat = pd.read_parquet(f"{SM}/lhb_seat.parquet")
    seat["trade_date"] = seat.trade_date.astype(str).str.replace("-", "")
    inst = seat[seat.seat_name.str.contains("机构", na=False)]
    inst = inst.groupby(["trade_date", "symbol"], as_index=False).agg(
        inst_buy=("buy_amount", "sum"), inst_sell=("sell_amount", "sum"),
        inst_net=("net_amount", "sum"))
    det = pd.read_parquet(f"{SM}/lhb_detail.parquet")
    det["trade_date"] = det.trade_date.astype(str).str.replace("-", "")
    det = det[["trade_date", "symbol", "pct_chg", "lhb_net_buy", "lhb_amount",
               "market_amount", "turnover", "float_mktcap", "reason"]]
    det = det.drop_duplicates(["trade_date", "symbol"], keep="first")
    m = det.merge(inst, on=["trade_date", "symbol"], how="outer")
    for c in ("inst_buy", "inst_sell", "inst_net"):
        m[c] = m[c].fillna(0.0)
    m["inst_gross"] = m.inst_buy + m.inst_sell
    m["has_inst"] = m.inst_gross > 0
    m["inst_ratio"] = m.inst_net / m.market_amount.replace(0, np.nan)
    m["lhb_ratio"] = m.lhb_net_buy / m.market_amount.replace(0, np.nan)
    m["inst_share"] = m.inst_gross / m.lhb_amount.replace(0, np.nan)

    p = load_daily()
    g = p.groupby("symbol", sort=False)
    p["n_open"] = g["open"].shift(-1)
    p["n_close"] = g["close"].shift(-1)
    p["n3_close"] = g["close"].shift(-3)
    p["n5_close"] = g["close"].shift(-5)
    p["ret_oc"] = p.n_close / p.n_open - 1
    p["ret_o3"] = p.n3_close / p.n_open - 1
    p["ret_o5"] = p.n5_close / p.n_open - 1
    p["limit_up"] = p.close >= (g["close"].shift(1) * 1.098).round(2) - 0.005
    q = p[["symbol", "day", "limit_up", "ret_oc", "ret_o3", "ret_o5"]].rename(
        columns={"day": "trade_date"})
    m = m.merge(q, on=["trade_date", "symbol"], how="inner")
    m["yr"] = m.trade_date.str[:4]
    return m[m.trade_date >= "20240101"].copy()


def rank_ic(m, col, label):
    x = m.dropna(subset=[col, "ret_oc"]).copy()
    out = []
    for yr in ("2024", "2025", "2026"):
        s = x[x.yr == yr]
        if s.empty:
            continue
        ic = s.groupby("trade_date").apply(
            lambda z: z[col].rank().corr(z.ret_oc.rank()), include_groups=False)
        out.append(f"{yr}: IC={ic.mean():+.4f} t={ic.mean()/ic.std()*np.sqrt(len(ic)):+.1f} "
                   f"n天={len(ic)}")
    print(f"  {label:14s} " + " | ".join(out))


def portfolio(m, name, mask, score_col, topn, ascending=False):
    x = m[mask].dropna(subset=[score_col, "ret_oc"]).copy()
    if x.empty:
        return
    x["rk"] = x.groupby("trade_date")[score_col].rank(ascending=ascending, method="first")
    sel = x[x.rk <= topn]
    d = sel.groupby(["trade_date", "yr"]).ret_oc.mean().reset_index()
    d["net"] = d.ret_oc - COST
    parts = []
    for yr in ("2024", "2025", "2026"):
        s = d[d.yr == yr]
        if s.empty:
            parts.append(f"{yr}: -")
            continue
        parts.append(f"{yr}: 累计{(1+s.net).prod()-1:+6.1%} 日均{s.net.mean():+.3%} "
                     f"胜率{(s.net>0).mean():.0%} n={len(s)}")
    print(f"  {name:34s} " + " | ".join(parts))


def main():
    m = build()
    print(f"[data] rows={len(m)} days={m.trade_date.nunique()}", flush=True)

    print("\n[分年 rank IC] 信号值 vs 次日开盘->收盘")
    for c, lbl in (("inst_ratio", "机构净买/成交额"), ("lhb_ratio", "龙虎榜净买/成交额"),
                   ("inst_share", "机构成交占龙虎榜"), ("pct_chg", "当日涨跌幅")):
        rank_ic(m, c, lbl)

    print("\n[日组合 · T+1 开盘买、收盘卖，扣 0.25%]")
    hu = m.has_inst
    portfolio(m, "A 机构净买+非涨停 top5", hu & (m.inst_net > 0) & (~m.limit_up),
              "inst_ratio", 5)
    portfolio(m, "A 机构净买+非涨停 top10", hu & (m.inst_net > 0) & (~m.limit_up),
              "inst_ratio", 10)
    portfolio(m, "B 机构净买+非涨停 top20", hu & (m.inst_net > 0) & (~m.limit_up),
              "inst_ratio", 20)
    portfolio(m, "C 机构净卖最狠 top5(反向)", hu & (m.inst_net < 0), "inst_ratio", 5,
              ascending=True)
    portfolio(m, "D 龙虎榜净买比最低 top10", hu, "lhb_ratio", 10, ascending=True)
    portfolio(m, "E 龙虎榜净买比最高 top10(追热)", hu, "lhb_ratio", 10, ascending=False)
    portfolio(m, "F 全池等权(基准)", hu, "lhb_ratio", 10_000, ascending=True)

    print("\n[避雷测试：在全池基础上剔除指定格，看日均变化]")
    base = m[hu].dropna(subset=["ret_oc"]).copy()
    base["net"] = base.ret_oc - COST
    print(f"  基准全池: 日均{base.net.mean():+.3%} 胜率{(base.net>0).mean():.0%} n={len(base)}")
    for cond, nm in (
            ((base.limit_up) & (base.inst_net < 0), "剔除 涨停+机构净卖"),
            ((base.limit_up), "剔除 全部涨停"),
            ((base.inst_net < 0), "剔除 全部机构净卖"),
            ((base.limit_up) & (base.inst_net > 0), "剔除 涨停+机构净买")):
        sub = base[~cond]
        print(f"  {nm:20s} 日均{sub.net.mean():+.3%} 胜率{(sub.net>0).mean():.0%} "
              f"n={len(sub)} 变化{sub.net.mean()-base.net.mean():+.3%}")


if __name__ == "__main__":
    main()
