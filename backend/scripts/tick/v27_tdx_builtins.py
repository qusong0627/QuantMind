#!/usr/bin/env python3
"""Sweep the classic TDX built-in indicators under one evaluation protocol.

For every indicator we implement the textbook buy rule and the textbook sell
rule, then measure the forward excess return (stock minus the equal-weight
market on the same day) at 1/3/5/10 sessions, year by year 2018-2026.

The question is not "does it look good on a chart" but "does the signal carry
information about the next few days, consistently, after 2018".

Output: a ranked table, plus the per-year detail for anything that survives.

Not covered: SAR (parabolic stop-and-reverse) — its recursive state machine
needs its own gold-value check before it belongs in a sweep.
"""
from __future__ import annotations

import glob
import os
import time

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
YEARS = [str(y) for y in range(2018, 2027)]
H = (1, 3, 5, 10)


# ---------------------------------------------------------------- helpers
def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=2 / (n + 1), adjust=False).mean()


def sma_tdx(s: pd.Series, n: int, m: int) -> pd.Series:
    return s.ewm(alpha=m / n, adjust=False).mean()


def roll(s: pd.Series, n: int, how: str) -> pd.Series:
    r = s.rolling(n, min_periods=n)
    return getattr(r, how)()


# ---------------------------------------------------------------- registry
def build_signals(p: pd.DataFrame) -> dict[str, tuple[pd.Series, pd.Series]]:
    """Return {name: (buy_series, sell_series)} of booleans."""
    G = p.groupby("symbol", sort=False)
    c, h, l, o, v = p.close, p.high, p.low, p.open, p.volume
    C = lambda n: G["close"].transform(lambda s: roll(s, n, "mean"))
    sig: dict[str, tuple[pd.Series, pd.Series]] = {}

    def cross_up(a, b):
        return (a > b) & (a.groupby(p.symbol).shift(1) <= b.groupby(p.symbol).shift(1))

    def cross_dn(a, b):
        return (a < b) & (a.groupby(p.symbol).shift(1) >= b.groupby(p.symbol).shift(1))

    # --- trend
    ma5, ma10, ma20 = C(5), C(10), C(20)
    sig["MA5/20 金叉"] = (cross_up(ma5, ma20), cross_dn(ma5, ma20))
    e12, e26 = G["close"].transform(lambda s: ema(s, 12)), G["close"].transform(lambda s: ema(s, 26))
    sig["EMA12/26 金叉"] = (cross_up(e12, e26), cross_dn(e12, e26))
    dif = e12 - e26
    dea = dif.groupby(p.symbol).transform(lambda s: ema(s, 9))
    sig["MACD 金叉"] = (cross_up(dif, dea), cross_dn(dif, dea))
    sig["MACD 零上金叉"] = (cross_up(dif, dea) & (dif > 0), cross_dn(dif, dea) & (dif < 0))
    bbi = (C(3) + C(6) + C(12) + C(24)) / 4
    sig["BBI 上穿"] = (cross_up(c, bbi), cross_dn(c, bbi))
    dma_dif = C(10) - C(50)
    dma_ama = dma_dif.groupby(p.symbol).transform(lambda s: roll(s, 10, "mean"))
    sig["DMA 金叉"] = (cross_up(dma_dif, dma_ama), cross_dn(dma_dif, dma_ama))
    boll_mid = C(20)
    boll_std = G["close"].transform(lambda s: roll(s, 20, "std"))
    up, lo = boll_mid + 2 * boll_std, boll_mid - 2 * boll_std
    prev_c = G["close"].shift(1)
    sig["BOLL 下轨反弹"] = ((prev_c < lo.shift(1)) & (c > lo), (prev_c > up.shift(1)) & (c < up))
    sig["BOLL 上破"] = ((prev_c <= up.shift(1)) & (c > up), (prev_c >= lo.shift(1)) & (c < lo))

    # --- oscillator
    rsv_n = 9
    hh = G["high"].transform(lambda s: roll(s, rsv_n, "max"))
    ll = G["low"].transform(lambda s: roll(s, rsv_n, "min"))
    rsv = (c - ll) / (hh - ll).replace(0, np.nan) * 100
    k = rsv.groupby(p.symbol).transform(lambda s: sma_tdx(s, 3, 1))
    d = k.groupby(p.symbol).transform(lambda s: sma_tdx(s, 3, 1))
    sig["KDJ 超卖金叉"] = (cross_up(k, d) & (k < 20), cross_dn(k, d) & (k > 80))
    sig["KDJ 低位(<20)"] = (k < 20, k > 80)
    chg = G["close"].pct_change()
    up_s = chg.where(chg > 0, 0.0)
    dn_s = (-chg).where(chg < 0, 0.0)
    rsi6 = 100 * up_s.groupby(p.symbol).transform(lambda s: ema(s, 6)) / (
        up_s.groupby(p.symbol).transform(lambda s: ema(s, 6))
        + dn_s.groupby(p.symbol).transform(lambda s: ema(s, 6))).replace(0, np.nan)
    sig["RSI6 超卖(<20)"] = (rsi6 < 20, rsi6 > 80)
    sig["RSI6 上穿20"] = ((rsi6 > 20) & (rsi6.groupby(p.symbol).shift(1) <= 20),
                          (rsi6 < 80) & (rsi6.groupby(p.symbol).shift(1) >= 80))
    wr = (hh - c) / (hh - ll).replace(0, np.nan) * 100
    sig["WR 超卖(>80)"] = (wr > 80, wr < 20)
    tp = (h + l + c) / 3
    tp_ma = tp.groupby(p.symbol).transform(lambda s: roll(s, 14, "mean"))
    # AVEDEV approximated as the rolling mean of |tp - rolling mean| (the exact
    # window-internal deviation needs a per-window apply, which is far too slow
    # on 9.6M rows and differs only marginally)
    mad = (tp - tp_ma).abs().groupby(p.symbol).transform(lambda s: roll(s, 14, "mean"))
    cci = (tp - tp_ma) / (0.015 * mad).replace(0, np.nan)
    sig["CCI 上穿-100"] = ((cci > -100) & (cci.groupby(p.symbol).shift(1) <= -100),
                           (cci < 100) & (cci.groupby(p.symbol).shift(1) >= 100))
    bias6 = (c - C(6)) / C(6).replace(0, np.nan) * 100
    sig["BIAS6 超跌(<-5)"] = (bias6 < -5, bias6 > 5)
    psy = (chg > 0).astype(float).groupby(p.symbol).transform(lambda s: roll(s, 12, "mean")) * 100
    sig["PSY 超卖(<20)"] = (psy < 20, psy > 80)
    vr_up = v.where(chg > 0, 0.0).groupby(p.symbol).transform(lambda s: roll(s, 26, "sum"))
    vr_dn = v.where(chg < 0, 0.0).groupby(p.symbol).transform(lambda s: roll(s, 26, "sum"))
    vr = 100 * vr_up / vr_dn.replace(0, np.nan)
    sig["VR 超卖(<40)"] = (vr < 40, vr > 350)
    ar = 100 * (h - o).groupby(p.symbol).transform(lambda s: roll(s, 26, "sum")) / (
        (o - l).groupby(p.symbol).transform(lambda s: roll(s, 26, "sum"))).replace(0, np.nan)
    br_up = np.maximum(h - prev_c, 0)
    br_dn = np.maximum(prev_c - l, 0)
    br = 100 * br_up.groupby(p.symbol).transform(lambda s: roll(s, 26, "sum")) / (
        br_dn.groupby(p.symbol).transform(lambda s: roll(s, 26, "sum"))).replace(0, np.nan)
    sig["AR 低迷(<50)"] = (ar < 50, ar > 200)
    sig["BR 过热(>400)"] = (br > 400, br < 50)
    roc = G["close"].transform(lambda s: s.pct_change(12)) * 100
    sig["ROC 上穿0"] = (cross_up(roc, pd.Series(0.0, index=roc.index)),
                        cross_dn(roc, pd.Series(0.0, index=roc.index)))
    # DMI
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    up_move = h - G["high"].shift(1)
    dn_move = G["low"].shift(1) - l
    plus_dm = np.where((up_move > dn_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((dn_move > up_move) & (dn_move > 0), dn_move, 0.0)
    atr = tr.groupby(p.symbol).transform(lambda s: ema(s, 14))
    pdi = 100 * pd.Series(plus_dm, index=p.index).groupby(p.symbol).transform(lambda s: ema(s, 14)) / atr.replace(0, np.nan)
    mdi = 100 * pd.Series(minus_dm, index=p.index).groupby(p.symbol).transform(lambda s: ema(s, 14)) / atr.replace(0, np.nan)
    adx = (100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)).groupby(p.symbol).transform(lambda s: ema(s, 14))
    sig["DMI +DI上穿-DI"] = (cross_up(pdi, mdi), cross_dn(pdi, mdi))
    sig["ADX 强趋势(>25)"] = (adx > 25, adx < 20)
    osc = C(10) - C(20)
    sig["OSC 上穿0"] = (cross_up(osc, pd.Series(0.0, index=osc.index)),
                        cross_dn(osc, pd.Series(0.0, index=osc.index)))

    # --- volume
    obv = (np.sign(chg.fillna(0)) * v).groupby(p.symbol).cumsum()
    obv_hi = obv.groupby(p.symbol).transform(lambda s: roll(s, 20, "max"))
    obv_lo = obv.groupby(p.symbol).transform(lambda s: roll(s, 20, "min"))
    sig["OBV 20日新高"] = (obv >= obv_hi, obv <= obv_lo)
    mf = tp * v
    pos_mf = mf.where(tp > tp.groupby(p.symbol).shift(1), 0.0)
    neg_mf = mf.where(tp < tp.groupby(p.symbol).shift(1), 0.0)
    mfi = 100 - 100 / (1 + pos_mf.groupby(p.symbol).transform(lambda s: roll(s, 14, "sum")) /
                       neg_mf.groupby(p.symbol).transform(lambda s: roll(s, 14, "sum")).replace(0, np.nan))
    sig["MFI 超卖(<20)"] = (mfi < 20, mfi > 80)
    vma = v.groupby(p.symbol).transform(lambda s: roll(s, 20, "mean"))
    sig["放量(>2倍均量)"] = (v > 2 * vma, v < 0.5 * vma)
    vwap = (tp * v).groupby(p.symbol).cumsum() / v.groupby(p.symbol).cumsum().replace(0, np.nan)
    sig["C 上穿 VWAP"] = (cross_up(c, vwap), cross_dn(c, vwap))

    # --- price pattern
    c_hi20 = G["close"].transform(lambda s: roll(s, 20, "max"))
    c_lo20 = G["close"].transform(lambda s: roll(s, 20, "min"))
    sig["收盘创20日新高"] = (c >= c_hi20, c <= c_lo20)
    sig["均线多头排列"] = ((ma5 > ma10) & (ma10 > ma20), (ma5 < ma10) & (ma10 < ma20))
    sig["连涨3日"] = ((chg > 0) & (chg.groupby(p.symbol).shift(1) > 0) & (chg.groupby(p.symbol).shift(2) > 0),
                      (chg < 0) & (chg.groupby(p.symbol).shift(1) < 0) & (chg.groupby(p.symbol).shift(2) < 0))
    return sig


def main():
    t0 = time.time()
    frames = []
    for pth in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(pth).split("=")[1]
        if not ("20170101" <= d <= "20261110"):
            continue
        x = pd.read_parquet(pth, columns=["symbol", "open", "high", "low", "close",
                                          "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    del frames
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p[p.amount > 0].sort_values(["symbol", "day"], kind="mergesort").reset_index(drop=True)
    for col in ("open", "high", "low", "close", "volume", "amount"):
        p[col] = p[col].astype("float32")
    print(f"[data] rows={len(p)} days={p.day.nunique()} ({time.time()-t0:.0f}s)", flush=True)

    G = p.groupby("symbol", sort=False)
    for hzn in H:
        p[f"f{hzn}"] = G["close"].shift(-hzn) / p.close - 1
        p[f"m{hzn}"] = p.groupby("day")[f"f{hzn}"].transform("mean")
    p["yr"] = p.day.str[:4]
    print(f"[fwd] done ({time.time()-t0:.0f}s)", flush=True)

    sig = build_signals(p)
    print(f"[signals] {len(sig)} built ({time.time()-t0:.0f}s)", flush=True)

    detail = {}
    rows = []
    for name, (buy, sell) in sig.items():
        for side, s in (("buy", buy), ("sell", sell)):
            s = s.fillna(False).to_numpy(bool)
            rec = {"signal": f"{name} [{side}]", "n": int(s.sum())}
            if rec["n"] < 200:
                rec["note"] = "样本不足"
                rows.append(rec)
                continue
            sub = p.loc[s]
            per_year = {}
            for hzn in H:
                ex = (sub[f"f{hzn}"] - sub[f"m{hzn}"]).dropna()
                rec[f"ex{hzn}"] = float(ex.mean()) if len(ex) else np.nan
            ey = {}
            for yr in YEARS:
                z = sub[sub.yr == yr]
                if len(z) < 100:
                    continue
                per_year[yr] = float((z["f5"] - z["m5"]).dropna().mean())
            rec["years"] = len(per_year)
            rec["neg_years"] = sum(1 for x in per_year.values() if x < 0)
            rec["same_sign"] = max(rec["neg_years"], rec["years"] - rec["neg_years"])
            rec["win5"] = float(((sub["f5"] - sub["m5"]).dropna() > 0).mean())
            rows.append(rec)
            detail[f"{name} [{side}]"] = per_year
            print(f"  {name} [{side}] n={rec['n']:7d} "
                  f"ex5={rec['ex5']*100:+.3f}% 一致{rec['same_sign']}/{rec['years']} "
                  f"({time.time()-t0:.0f}s)", flush=True)

    df = pd.DataFrame(rows)
    df["abs_ex5"] = df.ex5.abs()
    df = df.sort_values("abs_ex5", ascending=False)
    df.to_csv("/data/l2_study/tdx_builtin_sweep.csv", index=False)
    print("\n===== 汇总（按 |5日超额| 排序，只列样本充足者）=====")
    cols = ["signal", "n", "ex1", "ex3", "ex5", "ex10", "same_sign", "years", "win5"]
    show = df[df.n >= 200][cols].copy()
    for c in ("ex1", "ex3", "ex5", "ex10", "win5"):
        show[c] = (show[c] * 100).round(3)
    print(show.to_string(index=False))
    print("\n===== 逐年明细（|5日超额| 前 12）=====")
    for nm in df[df.n >= 200].head(12).signal:
        d = detail.get(nm, {})
        print(f"  {nm:28s} " + " ".join(f"{y}:{x*100:+.2f}" for y, x in sorted(d.items())))
    print(f"\n[done] {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
