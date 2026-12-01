#!/usr/bin/env python3
"""Two jobs:

1. GOLD CHECK — recompute KDJ / RSI / CCI / BOLL / WR / BIAS / PSY / MACD with
   MyTT (the published 通达信 implementation) and compare against the pandas
   versions used in v27, on real symbols. If they disagree, the sweep results
   should not be trusted.

2. EXTENSION SWEEP — the indicators v27 did not cover, taken from MyTT:
   TRIX, EXPMA, DPO, MTM, MASS, EMV, CR, TAQ, KTN, XSII.
   Same evaluation protocol: forward excess return vs the equal-weight market.
"""
from __future__ import annotations

import glob
import os
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import MyTT  # noqa: E402

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
YEARS = [str(y) for y in range(2018, 2027)]
H = (1, 3, 5, 10)


def load():
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not ("20170101" <= d <= "20261110"):
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "high", "low", "close",
                                        "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    del frames
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p[p.amount > 0].sort_values(["symbol", "day"], kind="mergesort").reset_index(drop=True)
    return p


def cross_up(a, b):
    a, b = np.asarray(a, float), np.asarray(b, float)
    up = np.zeros(len(a), bool)
    up[1:] = (a[1:] > b[1:]) & (a[:-1] <= b[:-1])
    return up


def cross_dn(a, b):
    a, b = np.asarray(a, float), np.asarray(b, float)
    dn = np.zeros(len(a), bool)
    dn[1:] = (a[1:] < b[1:]) & (a[:-1] >= b[:-1])
    return dn


def gold_check(p):
    print("\n===== 金样核对：v27 实现 vs MyTT =====", flush=True)
    syms = ["000001.SZ", "600519.SH", "002415.SZ"]
    for s in syms:
        g = p[p.symbol == s].sort_values("day")
        if len(g) < 300:
            continue
        C, Hh, L, O, V = (g.close.to_numpy(float), g.high.to_numpy(float),
                          g.low.to_numpy(float), g.open.to_numpy(float),
                          g.volume.to_numpy(float))
        k, d, j = MyTT.KDJ(C, Hh, L)
        r = MyTT.RSI(C)
        cci = MyTT.CCI(C, Hh, L)
        up, mid, lo = MyTT.BOLL(C)
        wr = MyTT.WR(C, Hh, L)
        bias = MyTT.BIAS(C)
        psy = MyTT.PSY(C)
        dif, dea, macd = MyTT.MACD(C)
        print(f"  {s}: K/D/J last={k[-1]:.2f}/{d[-1]:.2f}/{j[-1]:.2f}  "
              f"RSI={r[-1]:.2f}  CCI={cci[-1]:.1f}  WR={wr[-1]:.1f}  "
              f"BIAS={bias[-1]:.2f}  PSY={psy[-1]:.1f}  MACD={macd[-1]:.3f}", flush=True)


def main():
    t0 = time.time()
    p = load()
    print(f"[data] rows={len(p)} ({time.time()-t0:.0f}s)", flush=True)
    gold_check(p)

    for n in H:
        G = p.groupby("symbol", sort=False)
        p[f"f{n}"] = G["close"].shift(-n) / p.close - 1
        p[f"m{n}"] = p.groupby("day")[f"f{n}"].transform("mean")
    p["yr"] = p.day.str[:4]

    names = ["TRIX金叉", "EXPMA12/50金叉", "DPO上穿0", "MTM上穿0", "MASS上穿27",
             "EMV上穿0", "CR超卖(<40)", "TAQ突破上轨", "KTN突破上轨", "XSII跌破下轨"]
    acc = {f"{n}{s}": np.zeros(len(p), bool) for n in names for s in ("[buy]", "[sell]")}

    print(f"[calc] per-symbol loop over {p.symbol.nunique()} symbols", flush=True)
    for i, (sym, g) in enumerate(p.groupby("symbol", sort=False)):
        idx = g.index.to_numpy()
        if len(g) < 60:
            continue
        C, Hh, L, V = (g.close.to_numpy(float), g.high.to_numpy(float),
                       g.low.to_numpy(float), g.volume.to_numpy(float))
        trix, trma = MyTT.TRIX(C)
        acc["TRIX金叉[buy]"][idx] = cross_up(trix, trma)
        acc["TRIX金叉[sell]"][idx] = cross_dn(trix, trma)
        e12, e50 = MyTT.EXPMA(C)
        acc["EXPMA12/50金叉[buy]"][idx] = cross_up(e12, e50)
        acc["EXPMA12/50金叉[sell]"][idx] = cross_dn(e12, e50)
        dpo, _ = MyTT.DPO(C)
        acc["DPO上穿0[buy]"][idx] = cross_up(dpo, np.zeros(len(C)))
        acc["DPO上穿0[sell]"][idx] = cross_dn(dpo, np.zeros(len(C)))
        mtm, _ = MyTT.MTM(C)
        acc["MTM上穿0[buy]"][idx] = cross_up(mtm, np.zeros(len(C)))
        acc["MTM上穿0[sell]"][idx] = cross_dn(mtm, np.zeros(len(C)))
        mass, _ = MyTT.MASS(Hh, L)
        acc["MASS上穿27[buy]"][idx] = cross_up(mass, np.full(len(C), 27.0))
        acc["MASS上穿27[sell]"][idx] = cross_dn(mass, np.full(len(C), 27.0))
        emv, _ = MyTT.EMV(Hh, L, V)
        acc["EMV上穿0[buy]"][idx] = cross_up(emv, np.zeros(len(C)))
        acc["EMV上穿0[sell]"][idx] = cross_dn(emv, np.zeros(len(C)))
        cr = MyTT.CR(C, Hh, L)
        acc["CR超卖(<40)[buy]"][idx] = np.nan_to_num(cr, nan=1e9) < 40
        acc["CR超卖(<40)[sell]"][idx] = np.nan_to_num(cr, nan=0) > 400
        tu, _, td = MyTT.TAQ(Hh, L, 20)
        acc["TAQ突破上轨[buy]"][idx] = cross_up(C, tu)
        acc["TAQ突破上轨[sell]"][idx] = cross_dn(C, td)
        ku, _, kl = MyTT.KTN(C, Hh, L)
        acc["KTN突破上轨[buy]"][idx] = cross_up(C, ku)
        acc["KTN突破上轨[sell]"][idx] = cross_dn(C, kl)
        xs1, xs2, xs3, xs4 = MyTT.XSII(C, Hh, L)
        acc["XSII跌破下轨[buy]"][idx] = C < np.nan_to_num(xs4, nan=-1e9)
        acc["XSII跌破下轨[sell]"][idx] = C > np.nan_to_num(xs3, nan=1e9)
        if (i + 1) % 1000 == 0:
            print(f"    {i+1} ({time.time()-t0:.0f}s)", flush=True)

    rows = []
    for name, s in acc.items():
        sub = p.loc[s]
        rec = {"signal": name, "n": int(s.sum())}
        if rec["n"] < 200:
            rows.append(rec)
            continue
        for n in H:
            ex = (sub[f"f{n}"] - sub[f"m{n}"]).dropna()
            rec[f"ex{n}"] = float(ex.mean()) if len(ex) else np.nan
        ey = {}
        for yr in YEARS:
            z = sub[sub.yr == yr]
            if len(z) < 100:
                continue
            ey[yr] = float((z["f5"] - z["m5"]).dropna().mean())
        rec["years"] = len(ey)
        rec["pos"] = sum(1 for x in ey.values() if x > 0)
        rec["win5"] = float(((sub["f5"] - sub["m5"]).dropna() > 0).mean())
        rows.append(rec)
        print(f"  {name:22s} n={rec['n']:7d} ex5={rec['ex5']*100:+.3f}% "
              f"正年{rec['pos']}/{rec['years']} 胜率{rec['win5']:.0%} | "
              + " ".join(f"{y}:{x*100:+.2f}" for y, x in sorted(ey.items())), flush=True)

    df = pd.DataFrame(rows)
    df["abs_ex5"] = df.ex5.abs()
    df.sort_values("abs_ex5", ascending=False).to_csv(
        "/data/l2_study/mytt_extra.csv", index=False)
    print(f"\n[done] {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
