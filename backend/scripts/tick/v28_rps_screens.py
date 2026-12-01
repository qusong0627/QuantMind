#!/usr/bin/env python3
"""Test the 陶博士 RPS-family screens (price/volume only).

Implemented exactly from the published TDX formulas, with RPS computed the way
EXTDATA_USER holds it: the cross-sectional percentile of the N-day return,
scaled to 0-100.

    RPS_N        = pct_rank(close / close[N] - 1) * 100  within each day
    一线红        = RPS50>90 or RPS120>90 or RPS250>90
    三线红        = RPS50>90 and RPS120>90 and RPS250>90
    月线反转       = C>MA250 and 30日内曾创50日新高 and RPS50>85
                    and 2 < (30日内收盘>MA250的天数) < 30 and H/HHV(H,120)>0.9
    魔法师二阶段    = MA200>REF(MA200,20) and C>MA50>MA150 and C>MA200
                    and MA50>MA150,MA200 and C>LLV(L,250)*1.3
                    and C>HHV(H,250)*0.9 and RPS250>90
    一年新高 / 接近一年新高 / 在120日线上 / 上市一年以上
    口袋支点       = 30日内有跳空涨停且缺口未补, 30日换手<=10%,
                    5日内创250日新高, 上市>=250日

Not testable here: 港资增仓 (北向明细 2024-08-16 停更), 基金持股3% (需要 PIT 财务).
"""
from __future__ import annotations

import glob
import os
import time

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
VAL = "/data/quantdb/5_technical_derived/valuation"
YEARS = [str(y) for y in range(2018, 2027)]
H = (1, 3, 5, 10)


def main():
    t0 = time.time()
    rows = []
    for pth in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(pth).split("=")[1]
        if not ("20160101" <= d <= "20261110"):
            continue
        x = pd.read_parquet(pth, columns=["symbol", "open", "high", "low", "close",
                                          "volume", "amount"])
        x["day"] = d
        rows.append(x)
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p[p.amount > 0].sort_values(["symbol", "day"], kind="mergesort").reset_index(drop=True)
    print(f"[data] rows={len(p)} ({time.time()-t0:.0f}s)", flush=True)

    G = p.groupby("symbol", sort=False)
    c, h, l = p.close, p.high, p.low
    MA = lambda n: G["close"].transform(lambda s: s.rolling(n, min_periods=n).mean())
    HH = lambda n: G["high"].transform(lambda s: s.rolling(n, min_periods=n).max())
    LL = lambda n: G["low"].transform(lambda s: s.rolling(n, min_periods=n).min())

    for n in (50, 120, 250):
        r = G["close"].pct_change(n)
        p[f"rps{n}"] = r.groupby(p.day).rank(pct=True) * 100
    print(f"[rps] done ({time.time()-t0:.0f}s)", flush=True)

    ma50, ma120, ma150, ma200, ma250 = MA(50), MA(120), MA(150), MA(200), MA(250)
    hh50, hh120, hh250 = HH(50), HH(120), HH(250)
    ll250 = LL(250)
    bars = G.cumcount() + 1

    scr: dict[str, pd.Series] = {}
    scr["上市一年以上"] = bars > 250
    scr["在120日线上"] = c > ma120
    scr["一年新高"] = h >= hh250
    scr["接近一年新高(>0.9)"] = c / hh250 > 0.9
    scr["一线红"] = (p.rps50 > 90) | (p.rps120 > 90) | (p.rps250 > 90)
    scr["三线红"] = (p.rps50 > 90) & (p.rps120 > 90) & (p.rps250 > 90)

    nh = (h >= hh50).astype(float)
    cnt_nh30 = nh.groupby(p.symbol).transform(lambda s: s.rolling(30, min_periods=30).sum())
    above = (c > ma250).astype(float)
    cnt_ab30 = above.groupby(p.symbol).transform(lambda s: s.rolling(30, min_periods=30).sum())
    scr["月线反转"] = ((c > ma250) & (cnt_nh30 >= 1) & (p.rps50 > 85)
                   & (cnt_ab30 > 2) & (cnt_ab30 < 30) & (h / hh120 > 0.9))

    ma200_prev = ma200.groupby(p.symbol).shift(20)
    scr["魔法师二阶段"] = ((ma200 > ma200_prev) & (c > ma50) & (c > ma150) & (c > ma200)
                      & (ma50 > ma150) & (ma50 > ma200) & (c > ll250 * 1.3)
                      & (c > hh250 * 0.9) & (p.rps250 > 90))

    # 口袋支点 —— 需要换手率，用 valuation 的 float_mv
    vm = []
    for pth in sorted(glob.glob(f"{VAL}/dt=*")):
        d = os.path.basename(pth).split("=")[1]
        if not ("20160101" <= d <= "20261110"):
            continue
        x = pd.read_parquet(f"{pth}/data.parquet", columns=["symbol", "float_mv"])
        x["day"] = d
        vm.append(x)
    v = pd.concat(vm, ignore_index=True)
    p = p.merge(v, on=["day", "symbol"], how="left")
    p["turn"] = p.amount * 1e4 / p.float_mv.replace(0, np.nan) * 100
    print(f"[turnover] merged ({time.time()-t0:.0f}s)", flush=True)
    G = p.groupby("symbol", sort=False)
    prev_c = G["close"].shift(1)
    prev_h = G["high"].shift(1)
    gap_lu = (c >= (prev_c * 1.098).round(2) - 0.005) & (l > prev_h)
    # BARSLAST(gap_lu): 距离上次跳空涨停的天数
    gi = gap_lu.groupby(p.symbol).cumsum()
    last = gi.where(gap_lu).groupby(p.symbol).ffill()
    barslast = (gi - last).fillna(999)
    # 缺口未补：自那次跳空后，每日最低价 > 跳空日的前一日最高价
    gap_ref = prev_h.where(gap_lu).groupby(p.symbol).ffill()
    unfilled = (l > gap_ref) | gap_ref.isna()
    hs_ok = (p.turn > 10).astype(float).groupby(p.symbol).transform(
        lambda s: s.rolling(30, min_periods=30).sum()) == 0
    hh5 = HH(5)
    newhigh5 = (hh5 >= hh250) & (bars >= 250)
    scr["口袋支点"] = (barslast <= 30) & unfilled & hs_ok & newhigh5

    print(f"[screens] {len(scr)} built ({time.time()-t0:.0f}s)", flush=True)

    for hzn in H:
        p[f"f{hzn}"] = G["close"].shift(-hzn) / p.close - 1
        p[f"m{hzn}"] = p.groupby("day")[f"f{hzn}"].transform("mean")
    p["yr"] = p.day.str[:4]

    out = []
    for name, s in scr.items():
        s = s.fillna(False).to_numpy(bool)
        sub = p.loc[s]
        rec = {"screen": name, "n": int(len(sub)),
               "per_day": float(len(sub) / max(1, sub.day.nunique()))}
        if len(sub) < 200:
            rec["note"] = "样本不足"
            out.append(rec)
            continue
        for hzn in H:
            ex = (sub[f"f{hzn}"] - sub[f"m{hzn}"]).dropna()
            rec[f"ex{hzn}"] = float(ex.mean()) if len(ex) else np.nan
        ey = {}
        for yr in YEARS:
            z = sub[sub.yr == yr]
            if len(z) < 50:
                continue
            ey[yr] = float((z["f5"] - z["m5"]).dropna().mean())
        rec["years"] = len(ey)
        rec["pos_years"] = sum(1 for x in ey.values() if x > 0)
        rec["win5"] = float(((sub["f5"] - sub["m5"]).dropna() > 0).mean())
        out.append(rec)
        print(f"  {name:16s} n={rec['n']:7d} 每日{rec['per_day']:6.1f} "
              f"ex5={rec['ex5']*100:+.3f}% 正年{rec['pos_years']}/{rec['years']} "
              f"胜率{rec['win5']:.0%} | " +
              " ".join(f"{y}:{x*100:+.2f}" for y, x in sorted(ey.items())), flush=True)

    df = pd.DataFrame(out)
    df["abs_ex5"] = df.ex5.abs()
    df.sort_values("abs_ex5", ascending=False).to_csv(
        "/data/l2_study/rps_screens.csv", index=False)
    print(f"\n[done] {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
