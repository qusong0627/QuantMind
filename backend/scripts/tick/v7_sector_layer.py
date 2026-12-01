#!/usr/bin/env python3
"""Layer 2: sector — does sector heat predict the sector's own next move?

Universe : 行业板块(一级), 48 sectors, static current membership (caveat below).
Caveat   : membership is a current snapshot, not point-in-time. Industry level-1
           is stable enough for a directional study; concept sectors are NOT
           (many did not exist before 2024) and are excluded from the backtest.
Signal   : sector return over the prior 5/20/60 sessions, minus the market's
           same-horizon return (relative strength, so beta is removed).
Target   : the sector's next 1 / 5 sessions, equal weight within the sector.
Read     : cross-sectional rank IC per year, and the top-vs-bottom quintile
           spread.
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
MEMBERS = "/data/quantdb/2_base_sector/sector_concept/sector_members.parquet"


def load_prices(start="20150101", end="20261110"):
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close", "amount"])
        x["day"] = d
        rows.append(x)
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    return p


def main():
    mem = pd.read_parquet(MEMBERS)
    mem = mem[mem.SectorType == "行业板块(一级)"][["SectorCode", "SectorName", "Symbol"]]
    mem = mem.drop_duplicates()
    print(f"[members] sectors={mem.SectorCode.nunique()} rows={len(mem)}")

    p = load_prices()
    p["Symbol"] = p.symbol.str.upper()
    p = p.merge(mem, on="Symbol", how="inner")
    p = p[p.amount > 0]
    # equal-weight sector close index (geometric mean of returns)
    p = p.sort_values(["symbol", "day"], kind="mergesort")
    p["ret"] = p.groupby("symbol", sort=False)["close"].pct_change()
    sec = p.groupby(["day", "SectorCode"]).ret.mean().unstack()
    sec.index = pd.to_datetime(sec.index)
    sec = sec.sort_index()
    print(f"[sector panel] {sec.shape} {sec.index.min().date()} ~ {sec.index.max().date()}")
    mkt = sec.mean(axis=1)

    feats = {}
    for n in (5, 20, 60):
        m = sec.rolling(n, min_periods=n).apply(lambda x: np.prod(1 + x) - 1, raw=True)
        mm = mkt.rolling(n, min_periods=n).apply(lambda x: np.prod(1 + x) - 1, raw=True)
        feats[f"mom{n}"] = m.sub(mm, axis=0)
    feats["updays20"] = sec.gt(0).rolling(20, min_periods=20).mean()
    feats["vol20"] = sec.rolling(20, min_periods=20).std()

    fwd1 = sec.shift(-1)
    fwd5 = (1 + sec).rolling(5).apply(np.prod, raw=True).shift(-5) - 1

    print("\n[rank IC] 板块相对强度(T) vs 该板块未来收益，逐年")
    for col, f in feats.items():
        line = []
        for yr in range(2016, 2027):
            mask = f.index.year == yr
            x = f[mask].stack().rename("s")
            y = fwd1[mask].stack().rename("y")
            j = pd.concat([x, y], axis=1).dropna()
            if len(j) < 200:
                continue
            byd = j.groupby(level=0)
            ic = byd.apply(lambda z: z.s.rank().corr(z.y.rank()), include_groups=False)
            line.append(f"{yr}:{ic.mean():+.3f}")
        print(f"  {col:10s} " + " ".join(line))

    print("\n[组合] 每日按相对强度取前5/后5板块，等权，看次日")
    for col in ("mom5", "mom20", "mom60"):
        f = feats[col]
        print(f"\n  --- {col} ---")
        for yr in range(2016, 2027):
            mask = f.index.year == yr
            x = f[mask]
            y = fwd1[mask]
            rk = x.rank(axis=1, ascending=False)
            top = y.where(rk <= 5).mean(axis=1)
            bot = y.where(rk >= x.shape[1] - 4).mean(axis=1)
            if top.notna().sum() < 60:
                continue
            print(f"    {yr}: 前5{top.mean():+.4%} 后5{bot.mean():+.4%} "
                  f"差{top.mean()-bot.mean():+.4%} 胜率(前5>后5){(top > bot).mean():.0%}")

    print("\n[板块广度] 当日上涨板块占比 -> 次日全市场")
    br = (sec > 0).mean(axis=1)
    nxt = mkt.shift(-1)
    j = pd.concat([br.rename("br"), nxt.rename("nxt")], axis=1).dropna()
    for yr in range(2016, 2027):
        s = j[j.index.year == yr]
        if len(s) < 60:
            continue
        s = s.assign(q=pd.qcut(s.br.rank(method="first"), 5, labels=False))
        g = s.groupby("q").nxt.mean()
        print(f"  {yr}: " + " ".join(f"q{int(k)}{v:+.3%}" for k, v in g.items()))


if __name__ == "__main__":
    main()
