#!/usr/bin/env python3
"""Phase C (memory-safe) — screen factors year by year.

Why this version exists
-----------------------
The first attempt loaded all 11M rows x 93 columns at once and was killed by the
host's memory guard. Here each year is processed on its own (~1.2M rows), the
per-day IC values are accumulated, and everything is aggregated at the end.

Transform: cross-sectional rank only (`rk`). Rolling z-scores are recomputed
later, only for the factors that survive — no point paying that cost 85 times.
"""
from __future__ import annotations

import argparse
import glob
import gc
import os
import time

import numpy as np
import pandas as pd

LAB = "/data/l2_study/factor_lab"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"


def nw_t(x: np.ndarray, lag: int) -> float:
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


def day_ic(f: np.ndarray, r: np.ndarray, d: np.ndarray):
    s = pd.DataFrame({"d": d, "f": f, "r": r}).dropna()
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
    df = pd.DataFrame({"d": s.d.to_numpy()[ok], "p": (fc * rc)[ok],
                       "n": n[ok], "sf": sf[ok], "sr": sr[ok]})
    q = df.groupby("d").agg(p=("p", "sum"), n=("n", "first"),
                            sf=("sf", "first"), sr=("sr", "first"))
    return (q.p / (q.n * q.sf * q.sr)).dropna()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--horizons", default="1,3,5,10,20,60")
    ap.add_argument("--out", default=f"{LAB}/screen_rk.csv")
    args = ap.parse_args()
    hs = [int(x) for x in args.horizons.split(",")]
    t0 = time.time()

    acc: dict[tuple[str, int], list[pd.Series]] = {}
    factors = None
    for f in sorted(glob.glob(f"{LAB}/factors_*.parquet")):
        yr = os.path.basename(f)[8:12]
        F = pd.read_parquet(f)
        cl = []
        for p in sorted(glob.glob(f"{DAILY}/dt={yr}*")):
            d = os.path.basename(p).split("=")[1]
            x = pd.read_parquet(p, columns=["symbol", "close"])
            x["day"] = d
            cl.append(x)
        C = pd.concat(cl, ignore_index=True).rename(columns={"close": "_close"})
        F = F.merge(C, on=["day", "symbol"], how="left")
        del C, cl
        days = np.sort(F.day.unique())
        dc = F.day.map(pd.Series(days).reset_index().set_index(0)["index"]).to_numpy(np.int32)
        if factors is None:
            factors = [c for c in F.columns
                       if c not in ("day", "symbol", "_close")
                       and not c.startswith("fwd")]
            print(f"[factors] {len(factors)}", flush=True)
        lab = {h: F[f"fwd{h}"].to_numpy(float) for h in hs}
        price = F["_close"].to_numpy(float)
        for col in factors:
            b = F[col].to_numpy(float)
            if np.isfinite(b).mean() < 0.5:
                continue
            rk = pd.Series(b).groupby(dc).rank(pct=True).to_numpy()
            acc.setdefault((col, -1), []).append(day_ic(rk, price, dc))
            for h in hs:
                acc.setdefault((col, h), []).append(day_ic(rk, lab[h], dc))
        print(f"  [{yr}] done rows={len(F)} ({time.time()-t0:.0f}s)", flush=True)
        del F, lab, price, dc
        gc.collect()

    # dates: index values are day codes; rebuild the calendar
    all_days = sorted({os.path.basename(p).split("=")[1]
                       for p in glob.glob(f"{DAILY}/dt=*")})
    cal = {i: d for i, d in enumerate(all_days)}
    res = []
    rho_map = {}
    for (col, h), parts in acc.items():
        if h != -1:
            continue
        ic = pd.concat(parts).sort_index()
        ic = ic[~ic.index.duplicated(keep="first")]
        rho_map[col] = float(ic.mean())
    for (col, h), parts in acc.items():
        if h == -1:
            continue
        ic = pd.concat(parts).sort_index()
        ic = ic[~ic.index.duplicated(keep="first")]
        if len(ic) < 300:
            continue
        dt = pd.to_datetime([cal[i] for i in ic.index], format="%Y%m%d")
        y = dt.year.to_numpy()
        dev = ic[y <= 2023].to_numpy()
        val = ic[(y >= 2024) & (y <= 2025)].to_numpy()
        tst = ic[y == 2026].to_numpy()
        if len(dev) < 300 or len(val) < 100:
            continue
        mo = dt[(y >= 2024) & (y <= 2025)].strftime("%Y-%m").to_numpy()
        mv = pd.Series(val).groupby(mo).mean()
        dv = pd.Series(dev).groupby(dt[y <= 2023].year.to_numpy()).mean()
        res.append({
            "factor": col, "h": h,
            "ic_dev": dev.mean(), "ic_val": val.mean(),
            "ic_test": tst.mean() if len(tst) else np.nan,
            "icir_val": val.mean() / val.std() if val.std() > 0 else np.nan,
            "t_val": nw_t(val, h),
            "pos_years": int((dv > 0).sum()), "n_years": int(len(dv)),
            "mono_val": float((np.sign(mv) == np.sign(val.mean())).mean()),
            "rho_price": rho_map.get(col, np.nan), "n_val": len(val),
        })
    df = pd.DataFrame(res)
    df["pass_gate"] = ((df.rho_price.abs() < 0.7) & (df.ic_val.abs() >= 0.010)
                       & (np.sign(df.ic_dev) == np.sign(df.ic_val))
                       & (df.mono_val >= 0.6))
    df.to_csv(args.out, index=False)
    print(f"\n[out] {args.out} rows={len(df)} pass={int(df.pass_gate.sum())}")
    top = df.reindex(df.ic_val.abs().sort_values(ascending=False).index).head(40)
    print(top[["factor", "h", "ic_dev", "ic_val", "ic_test", "t_val", "pos_years",
               "mono_val", "rho_price", "pass_gate"]].round(4).to_string(index=False))
    print(f"[done] {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
