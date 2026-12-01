#!/usr/bin/env python3
"""Phase C2 — parameter sensitivity for the surviving families.

A factor that only works at one setting is noise. For each family we sweep the
parameter grid and report IC at every point: the test is whether the IC surface
is smooth and keeps its sign across neighbouring parameters.

Only close and amount are loaded (two columns), so the whole 2016-2026 panel
fits comfortably in memory.
"""
from __future__ import annotations

import argparse
import glob
import os
import time

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
OUT = "/data/l2_study/factor_lab/param_sweep.csv"


def nw_t(x, lag):
    x = np.asarray(x, float)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 30:
        return np.nan
    mu, e = x.mean(), x - x.mean()
    var = (e @ e) / n
    for l in range(1, min(lag, n - 1) + 1):
        var += 2 * (1 - l / (lag + 1)) * (e[l:] @ e[:-l]) / n
    return mu / np.sqrt(var / n) if var > 0 else np.nan


def day_ic(f, r, dc):
    s = pd.DataFrame({"d": dc, "f": f, "r": r}).dropna()
    if s.empty:
        return pd.Series(dtype=float)
    g = s.groupby("d", sort=True)
    fr, rr = g["f"].rank(), g["r"].rank()
    n = g["f"].transform("size").to_numpy(float)
    fc = fr.to_numpy() - (n + 1) / 2
    rc = rr.to_numpy() - (n + 1) / 2
    sf = fr.groupby(s.d).transform(lambda z: z.std(ddof=0)).to_numpy()
    sr = rr.groupby(s.d).transform(lambda z: z.std(ddof=0)).to_numpy()
    ok = (sf > 0) & (sr > 0) & (n >= 50)
    if not ok.any():
        return pd.Series(dtype=float)
    df = pd.DataFrame({"d": s.d.to_numpy()[ok], "p": (fc * rc)[ok], "n": n[ok],
                       "sf": sf[ok], "sr": sr[ok]})
    q = df.groupby("d").agg(p=("p", "sum"), n=("n", "first"),
                            sf=("sf", "first"), sr=("sr", "first"))
    return (q.p / (q.n * q.sf * q.sr)).dropna()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--horizons", default="5,10,20,60")
    args = ap.parse_args()
    hs = [int(x) for x in args.horizons.split(",")]
    t0 = time.time()

    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not ("20150101" <= d <= "20261110"):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    del frames
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p[p.amount > 0].sort_values(["symbol", "day"], kind="mergesort").reset_index(drop=True)
    print(f"[data] rows={len(p)} ({time.time()-t0:.0f}s)", flush=True)

    days = np.sort(p.day.unique())
    daymap = {d: i for i, d in enumerate(days)}
    sym = pd.factorize(p.symbol)[0].astype("int32")
    dcode = p.day.map(daymap).to_numpy(np.int32)
    order = np.lexsort((p.day.to_numpy(), sym))
    p = p.iloc[order].reset_index(drop=True)
    sym, dcode = sym[order], dcode[order]
    close = p.close.to_numpy(float)
    amount = p.amount.to_numpy(float)
    del p

    # forward returns from the close series (symbol-major, sorted by day inside)
    def shift_by(n):
        s = pd.Series(close)
        return (s.groupby(sym).shift(-n) / s - 1).to_numpy()

    fwd = {h: shift_by(h) for h in hs}
    print(f"[fwd] ready ({time.time()-t0:.0f}s)", flush=True)

    def roll(x, n, how):
        return pd.Series(x).groupby(sym).transform(
            lambda s: s.rolling(n, min_periods=n).agg(how)).to_numpy()

    families = {
        "ma_gap": (lambda n: close / roll(close, n, "mean") - 1,
                   [2, 3, 5, 8, 10, 13, 15, 20, 21, 30, 34, 45, 55, 60,
                    89, 120, 144, 200, 250]),
        "bias": (lambda n: (close - roll(close, n, "mean"))
                 / roll(close, n, "mean") * 100,
                 [3, 6, 10, 12, 20, 24, 60]),
        "roc": (lambda n: pd.Series(close).groupby(sym).pct_change(n).to_numpy(),
                [5, 10, 12, 20, 60]),
        "vol_ratio": (lambda n: pd.Series(amount).groupby(sym).transform(
            lambda s: s / s.rolling(n, min_periods=n).mean()).to_numpy() - 1,
            [5, 10, 20, 60]),
        "amihud": (lambda n: (pd.Series(np.abs(pd.Series(close).groupby(sym)
                                                .pct_change().to_numpy()))
                              / pd.Series(amount)).groupby(sym).transform(
            lambda s: s.rolling(n, min_periods=n).mean()).to_numpy(),
            [1, 5, 20, 60]),
        "rsi": (lambda n: (lambda up, dn: 100 * up / (up + dn).replace(0, np.nan))(
            pd.Series(np.maximum(pd.Series(close).groupby(sym).diff().to_numpy(), 0))
            .groupby(sym).transform(lambda s: s.ewm(alpha=2 / (n + 1), adjust=False).mean()),
            pd.Series(np.maximum(-pd.Series(close).groupby(sym).diff().to_numpy(), 0))
            .groupby(sym).transform(lambda s: s.ewm(alpha=2 / (n + 1), adjust=False).mean())
        ).to_numpy(), [6, 9, 12, 14, 21, 24]),
    }

    rows = []
    for fam, (fn, grid) in families.items():
        for param in grid:
            try:
                s = fn(param)
            except Exception as e:  # noqa: BLE001
                print(f"  [skip] {fam}({param}): {e}", flush=True)
                continue
            if not np.isfinite(s).all() and np.isfinite(s).mean() < 0.3:
                continue
            for h in hs:
                ic = day_ic(s, fwd[h], dcode)
                if len(ic) < 300:
                    continue
                dt = pd.to_datetime([days[i] for i in ic.index], format="%Y%m%d")
                y = dt.year.to_numpy()
                dv = ic[(y <= 2023)].to_numpy()
                va = ic[(y >= 2024) & (y <= 2025)].to_numpy()
                ts = ic[y == 2026].to_numpy()
                if len(dv) < 300 or len(va) < 100:
                    continue
                rows.append({"family": fam, "param": param, "h": h,
                             "ic_dev": dv.mean(), "ic_val": va.mean(),
                             "ic_test": ts.mean() if len(ts) else np.nan,
                             "t_val": nw_t(va, h)})
            print(f"  {fam}({param}) done ({time.time()-t0:.0f}s)", flush=True)

    df = pd.DataFrame(rows)
    df.to_csv(OUT, index=False)
    print(f"\n[out] {OUT} rows={len(df)}")
    for fam in families:
        s = df[(df.family == fam) & (df.h == 20)]
        if s.empty:
            continue
        print(f"\n=== {fam} (h=20) 参数敏感性 ===")
        print(s[["param", "ic_dev", "ic_val", "ic_test", "t_val"]]
              .round(4).to_string(index=False))
        print(f"  符号一致率: {float((np.sign(s.ic_val) == np.sign(s.ic_dev)).mean()):.0%}")
    print(f"[done] {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
