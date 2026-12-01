#!/usr/bin/env python3
"""Phase C — screen every factor series under the pre-registered protocol.

Optimised: label ranks are computed once per horizon (and once for price), then
each factor transform needs only one rank pass plus seven cheap groupby-sums.

    Spearman within day = sum(fc*rc) / (n * sd_f * sd_r)

where fc/rc are rank deviations from (n+1)/2 and sd_* are the population
standard deviations of the ranks inside that day.

Outputs screen.csv with, per (factor, transform, horizon):
    ic_dev / ic_val / ic_test, icir_val, Newey-West t, monthly sign consistency,
    rho_price (co-linearity gate), pass flag.
"""
from __future__ import annotations

import argparse
import glob
import os
import time

import numpy as np
import pandas as pd

LAB = "/data/l2_study/factor_lab"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
HORIZONS = (1, 3, 5, 10, 20, 60)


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


def rank_parts(s: pd.Series, d: np.ndarray):
    """Centered ranks and per-day n / sd, returned as row-aligned arrays."""
    r = s.groupby(d).rank()
    g = r.groupby(d)
    n = g.transform("size").to_numpy(float)
    c = r.to_numpy() - (n + 1) / 2
    sd = g.transform(lambda z: z.std(ddof=0)).to_numpy(float)
    return c, n, sd


def ic_from_parts(fc, sdf, rc, sdr, n, d):
    df = pd.DataFrame({"d": d, "p": fc * rc})
    q = pd.DataFrame({"d": d, "n": n, "sf": sdf, "sr": sdr}).groupby("d").first()
    num = df.groupby("d")["p"].sum()
    den = q["n"] * q["sf"] * q["sr"]
    ic = (num / den.replace(0, np.nan)).dropna()
    return ic


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--transforms", default="z20,rk")
    ap.add_argument("--horizons", default="1,3,5,10,20,60")
    ap.add_argument("--out", default=f"{LAB}/screen.csv")
    args = ap.parse_args()
    tf_list = args.transforms.split(",")
    hs = [int(x) for x in args.horizons.split(",")]
    t0 = time.time()

    files = sorted(glob.glob(f"{LAB}/factors_*.parquet"))
    F = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
    print(f"[load] rows={len(F)} ({time.time()-t0:.0f}s)", flush=True)

    cl = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if d < F.day.min() or d > F.day.max():
            continue
        x = pd.read_parquet(p, columns=["symbol", "close"])
        x["day"] = d
        cl.append(x)
    C = pd.concat(cl, ignore_index=True).rename(columns={"close": "_close"})
    del cl
    F = F.merge(C, on=["day", "symbol"], how="left")
    del C

    days = np.sort(F.day.unique())
    dc = F.day.map(pd.Series(days).reset_index().set_index(0)["index"]).to_numpy(np.int32)
    yrs = F.day.str[:4].to_numpy()
    print(f"[prep] days={len(days)} ({time.time()-t0:.0f}s)", flush=True)

    # precompute label rank parts once
    lab_parts = {}
    for h in hs:
        fc, n, sd = rank_parts(F[f"fwd{h}"], dc)
        lab_parts[h] = (fc, n, sd)
        print(f"  [label] h={h} ({time.time()-t0:.0f}s)", flush=True)
    pc, pn, psd = rank_parts(F["_close"], dc)

    factors = [c for c in F.columns
               if c not in ("day", "symbol", "_close")
               and not c.startswith("fwd")]
    print(f"[screen] {len(factors)} factors × {len(tf_list)} transforms × {len(hs)} horizons",
          flush=True)

    rows = []
    for fi, col in enumerate(factors):
        base = F[col]
        if base.notna().mean() < 0.5:
            continue
        tf = {}
        g = base.groupby(F.symbol.to_numpy())
        if "z20" in tf_list:
            m = g.transform(lambda x: x.rolling(20, min_periods=20).mean())
            s = g.transform(lambda x: x.rolling(20, min_periods=20).std())
            tf["z20"] = (base - m) / s.replace(0, np.nan)
        if "z60" in tf_list:
            m = g.transform(lambda x: x.rolling(60, min_periods=60).mean())
            s = g.transform(lambda x: x.rolling(60, min_periods=60).std())
            tf["z60"] = (base - m) / s.replace(0, np.nan)
        if "rk" in tf_list:
            tf["rk"] = base.groupby(dc).rank(pct=True)
        for tname, tv in tf.items():
            if tv.notna().mean() < 0.3:
                continue
            fc, n, sdf = rank_parts(tv, dc)
            ok = np.isfinite(fc) & np.isfinite(sdf)
            if ok.mean() < 0.3:
                continue
            fco, no, sdfo = fc[ok], n[ok], sdf[ok]
            do = dc[ok]
            yo = yrs[ok]
            icp = ic_from_parts(fco, sdfo, pc[ok], psd[ok], no, do)
            rho = float(icp.mean()) if len(icp) else np.nan
            for h in hs:
                lc, ln, lsd = lab_parts[h]
                ic = ic_from_parts(fco, sdfo, lc[ok], lsd[ok], no, do)
                if len(ic) < 300:
                    continue
                dts = ic.index.to_numpy()
                dd = pd.Series(days[dts])
                yy = dd.str[:4].to_numpy()
                dev = ic[(yy >= "2016") & (yy <= "2023")].to_numpy()
                val = ic[(yy >= "2024") & (yy <= "2025")].to_numpy()
                tst = ic[yy == "2026"].to_numpy()
                if len(dev) < 300 or len(val) < 100:
                    continue
                mv = pd.Series(val).groupby(dd[(yy >= "2024") & (yy <= "2025")]
                                            .str[:7].to_numpy()).mean()
                dir_val = np.sign(val.mean())
                rows.append({
                    "factor": col, "transform": tname, "h": h,
                    "ic_dev": dev.mean(), "ic_val": val.mean(),
                    "ic_test": tst.mean() if len(tst) else np.nan,
                    "icir_val": val.mean() / val.std() if val.std() > 0 else np.nan,
                    "t_val": nw_t(val, h),
                    "pos_years": int((pd.Series(dev).groupby(
                        yy[(yy >= '2016') & (yy <= '2023')]).mean() > 0).sum()),
                    "n_years": int(pd.Series(dev).groupby(
                        yy[(yy >= '2016') & (yy <= '2023')]).ngroups),
                    "mono_val": float((np.sign(mv) == dir_val).mean()),
                    "rho_price": rho, "n_val": len(val),
                })
        if (fi + 1) % 10 == 0:
            print(f"  {fi+1}/{len(factors)} {col} rows={len(rows)} "
                  f"({time.time()-t0:.0f}s)", flush=True)

    df = pd.DataFrame(rows)
    df["pass_gate"] = ((df.rho_price.abs() < 0.7) & (df.ic_val.abs() >= 0.010)
                       & (np.sign(df.ic_dev) == np.sign(df.ic_val))
                       & (df.mono_val >= 0.6))
    df.to_csv(args.out, index=False)
    print(f"\n[out] {args.out} rows={len(df)} pass={int(df.pass_gate.sum())}")
    top = df.reindex(df.ic_val.abs().sort_values(ascending=False).index).head(40)
    print(top[["factor", "transform", "h", "ic_dev", "ic_val", "ic_test", "t_val",
               "mono_val", "rho_price", "pass_gate"]].round(4).to_string(index=False))
    print(f"[done] {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
