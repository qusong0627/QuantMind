#!/usr/bin/env python3
"""Phase C (memory-safe, crash-safe, fast) — screen factors year by year.

Fixes over the previous version
-------------------------------
1. Day codes are GLOBAL across years (the old per-year codes collided on
   concat and silently dropped 10 of 11 years).
2. Label ranks are computed once per year and reused for every factor
   (previously each factor re-ranked the label 7 times → ~7x wasted work).
3. Each year's IC matrix is written to disk immediately, so a crash costs one
   year, not the whole run.

Output: ic_{year}.parquet with one column per "<factor>|h", plus screen_rk.csv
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


def prep(mat: np.ndarray, dc: np.ndarray):
    """Rank within day; return centered ranks + per-row n and sd (for reuse)."""
    s = pd.Series(mat)
    r = s.groupby(dc).rank()
    g = r.groupby(dc)
    n = g.transform("size").to_numpy(float)
    c = r.to_numpy() - (n + 1) / 2
    sd = g.transform(lambda z: z.std(ddof=0)).to_numpy(float)
    return c, n, sd


def ic_series(fc, sdf, n, dc, lc, lsdr):
    ok = (np.isfinite(fc) & np.isfinite(sdf) & np.isfinite(lc)
          & np.isfinite(lsdr) & (n >= 50))
    if not ok.any():
        return pd.Series(dtype=float)
    df = pd.DataFrame({"d": dc[ok], "p": (fc * lc)[ok], "n": n[ok],
                       "sf": sdf[ok], "sr": lsdr[ok]})
    q = df.groupby("d").agg(p=("p", "sum"), n=("n", "first"),
                            sf=("sf", "first"), sr=("sr", "first"))
    return (q.p / (q.n * q.sf * q.sr)).dropna()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--horizons", default="1,3,5,10,20,60")
    ap.add_argument("--out", default=f"{LAB}/screen_rk.csv")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    hs = [int(x) for x in args.horizons.split(",")]
    t0 = time.time()

    files = sorted(glob.glob(f"{LAB}/factors_*.parquet"))
    # global calendar from the factor files themselves
    all_days = []
    for f in files:
        all_days += pd.read_parquet(f, columns=["day"])["day"].unique().tolist()
    all_days = sorted(set(all_days))
    DAYMAP = {d: i for i, d in enumerate(all_days)}
    print(f"[calendar] {len(all_days)} days", flush=True)

    for f in files:
        yr = os.path.basename(f)[8:12]
        outp = f"{LAB}/ic_{yr}.parquet"
        if os.path.exists(outp) and not args.force:
            print(f"  [{yr}] cached, skip", flush=True)
            continue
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
        dc = F.day.map(DAYMAP).to_numpy(np.int32)

        lprep = {}
        for h in hs:
            c, n, sd = prep(F[f"fwd{h}"].to_numpy(float), dc)
            lprep[h] = (c, sd)
        pc, pn, psd = prep(F["_close"].to_numpy(float), dc)
        del pn

        cols = [c for c in F.columns
                if c not in ("day", "symbol", "_close") and not c.startswith("fwd")]
        out = {}
        for col in cols:
            b = F[col].to_numpy(float)
            if np.isfinite(b).mean() < 0.5:
                continue
            rk = pd.Series(b).groupby(dc).rank(pct=True).to_numpy()
            fc, n, sdf = prep(rk, dc)
            out[f"{col}|-1"] = ic_series(fc, sdf, n, dc, pc, psd)
            for h in hs:
                lc, lsd = lprep[h]
                out[f"{col}|{h}"] = ic_series(fc, sdf, n, dc, lc, lsd)
        D = pd.DataFrame(out)
        D.index.name = "d"
        D.reset_index().to_parquet(outp, index=False)
        print(f"  [{yr}] done rows={len(F)} cols={D.shape[1]} "
              f"({time.time()-t0:.0f}s)", flush=True)
        del F, lprep, pc, psd, out, D
        gc.collect()

    # ---- aggregate
    mats = [pd.read_parquet(f"{LAB}/ic_{os.path.basename(f)[8:12]}.parquet")
            for f in files]
    M = pd.concat(mats, ignore_index=True).sort_values("d")
    dt = pd.to_datetime([all_days[i] for i in M.d.to_numpy()], format="%Y%m%d")
    y = dt.year.to_numpy()
    res = []
    for c in M.columns:
        if c == "d":
            continue
        col, h = c.rsplit("|", 1)
        ic = M[c]
        if h == "-1":
            continue
        h = int(h)
        ok = ic.notna().to_numpy()
        dv = ic[(y <= 2023) & ok].to_numpy()
        va = ic[(y >= 2024) & (y <= 2025) & ok].to_numpy()
        ts = ic[(y == 2026) & ok].to_numpy()
        if len(dv) < 300 or len(va) < 100:
            continue
        mo = pd.Series(va).groupby(dt[(y >= 2024) & (y <= 2025) & ok]
                                   .strftime("%Y-%m")).mean()
        yv = pd.Series(dv).groupby(y[(y <= 2023) & ok]).mean()
        rho = M[f"{col}|-1"].mean()
        res.append({"factor": col, "h": h,
                    "ic_dev": dv.mean(), "ic_val": va.mean(),
                    "ic_test": ts.mean() if len(ts) else np.nan,
                    "icir_val": va.mean() / va.std() if va.std() > 0 else np.nan,
                    "t_val": nw_t(va, h),
                    "pos_years": int((yv > 0).sum()), "n_years": int(len(yv)),
                    "mono_val": float((np.sign(mo) == np.sign(va.mean())).mean()),
                    "rho_price": rho, "n_val": len(va)})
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
