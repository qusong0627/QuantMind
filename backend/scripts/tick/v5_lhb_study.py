#!/usr/bin/env python3
"""LHB institutional-seat signal study — both directions.

Forward (正向): institutional net BUY on the dragon-tiger list -> next-day open
                is the first tradable price (the list is published after close).
Reverse (反向): institutional net SELL -> is it an avoid list / a short-side
                signal (A-shares cannot short single names, so the usable form
                is "skip" or "exit")?

Horizons: T+1 open->close (intraday), T+1 open->T+3 close, ->T+5 close.
Split   : dev 2024 / validation 2025 / test 2026.
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

SM = "/data/quantdb/2_base_sector/smart_money"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
COST = 0.0025  # 0.25% round-trip, conservative


def load_daily(start="20230901", end="20261110"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "high", "low", "close", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    return p.sort_values(["symbol", "day"], kind="mergesort")


def build_signal():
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
    m["inst_buy"] = m.inst_buy.fillna(0.0)
    m["inst_sell"] = m.inst_sell.fillna(0.0)
    m["inst_net"] = m.inst_net.fillna(0.0)
    m["inst_gross"] = m.inst_buy + m.inst_sell
    m["has_inst"] = m.inst_gross > 0
    m["inst_ratio"] = m.inst_net / m.market_amount.replace(0, np.nan)
    m["lhb_ratio"] = m.lhb_net_buy / m.market_amount.replace(0, np.nan)
    m["inst_share"] = m.inst_gross / m.lhb_amount.replace(0, np.nan)
    return m


def add_returns(m):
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
    p["limit_dn"] = p.close <= (g["close"].shift(1) * 0.902).round(2) + 0.005
    q = p[["symbol", "day", "limit_up", "limit_dn", "ret_oc", "ret_o3", "ret_o5"]].rename(
        columns={"day": "trade_date"})
    m = m.merge(q, on=["trade_date", "symbol"], how="inner")
    m["yr"] = m.trade_date.str[:4]
    return m


def qtable(x, col, label):
    """Equal-count quantiles of `col` with net forward returns per year."""
    print(f"\n[{label}] 分位 → T+1 开盘买，扣费后收益")
    y = x.dropna(subset=[col, "ret_oc"]).copy()
    y["q"] = y.groupby("yr")[col].transform(
        lambda s: pd.qcut(s.rank(method="first"), 5, labels=False, duplicates="drop"))
    rows = []
    for yr in ("2024", "2025", "2026"):
        s = y[y.yr == yr]
        if s.empty:
            continue
        g = s.groupby("q").agg(n=("ret_oc", "size"), oc=("ret_oc", "mean"),
                               o3=("ret_o3", "mean"), o5=("ret_o5", "mean"),
                               win=("ret_oc", lambda z: (z > COST).mean()))
        for c in ("oc", "o3", "o5"):
            g[c] -= COST
        g["yr"] = yr
        rows.append(g.reset_index())
    if not rows:
        return
    t = pd.concat(rows)
    piv = t.pivot(index="q", columns="yr")
    print(piv.round(4).to_string())


def side_table(m, label):
    print(f"\n[{label}] 机构净买 vs 净卖（扣费后）")
    for yr in ("2024", "2025", "2026"):
        s = m[(m.yr == yr) & m.has_inst]
        pos = s[s.inst_net > 0]
        neg = s[s.inst_net < 0]
        out = [f"  {yr}"]
        for nm, z in (("净买", pos), ("净卖", neg)):
            if len(z) < 30:
                out.append(f"{nm} n<30")
                continue
            out.append(f"{nm} n={len(z):5d} T+1 {z.ret_oc.mean()-COST:+.2%} "
                       f"胜率{(z.ret_oc > COST).mean():.0%} "
                       f"T+3 {z.ret_o3.mean()-COST:+.2%} T+5 {z.ret_o5.mean()-COST:+.2%}")
        print(" | ".join(out))


def daily_portfolio(m, sign, topn=5):
    """Long the top-n by inst_ratio each day (sign=+1 buy side, sign=-1 sell side)."""
    x = m[m.has_inst].dropna(subset=["inst_ratio", "ret_oc"]).copy()
    x = x[x.inst_ratio * sign > 0]
    x["rk"] = x.groupby("trade_date")["inst_ratio"].rank(ascending=False, method="first")
    sel = x[x.rk <= topn]
    d = sel.groupby(["trade_date", "yr"]).ret_oc.mean().reset_index()
    d["net"] = d.ret_oc - COST
    print(f"\n[日组合 top{topn} 按机构净买强度 · sign={sign:+d}]")
    for yr in ("2024", "2025", "2026"):
        s = d[d.yr == yr]
        if s.empty:
            continue
        eq = (1 + s.net).prod() - 1
        print(f"  {yr}: 天数={len(s):3d} 累计{eq:+.2%} 日均{s.net.mean():+.3%} "
              f"日胜率{(s.net > 0).mean():.0%} 最差单日{s.net.min():+.2%}")


def main():
    m = add_returns(build_signal())
    m = m[m.trade_date >= "20240101"]
    print(f"[data] rows={len(m)} days={m.trade_date.nunique()} "
          f"symbols={m.symbol.nunique()} inst_rows={int(m.has_inst.sum())}", flush=True)

    side_table(m, "正向/反向")

    x = m[m.has_inst]
    qtable(x, "inst_ratio", "机构净买强度")
    qtable(x, "lhb_ratio", "龙虎榜总净买比")

    print("\n[机构净买 × 当日涨停] 扣费后")
    for yr in ("2024", "2025", "2026"):
        s = x[x.yr == yr]
        for nm, z in (("净买", s[s.inst_net > 0]), ("净卖", s[s.inst_net < 0])):
            for lu in (True, False):
                w = z[z.limit_up == lu]
                if len(w) < 30:
                    continue
                print(f"  {yr} {nm} 涨停={lu}: n={len(w):5d} "
                      f"T+1 {w.ret_oc.mean()-COST:+.2%} "
                      f"胜率{(w.ret_oc > COST).mean():.0%} "
                      f"T+3 {w.ret_o3.mean()-COST:+.2%} T+5 {w.ret_o5.mean()-COST:+.2%}")

    daily_portfolio(m, +1, 5)
    daily_portfolio(m, +1, 10)
    daily_portfolio(m, -1, 5)

    print("\n[反向用法：当日买入池剔除机构净卖]")
    print("  说明：若净卖组 T+1 显著为负，则可用作 avoid 名单；A股不能做空个股。")


if __name__ == "__main__":
    main()
