#!/usr/bin/env python3
"""Round-2 group ablation.

Five intraday groups. Each is a mean of signed cross-sectional rank
percentiles (signs fixed by the full-sample IC table of 2023-2025):

  G1 relative strength   x_ret1, x_ret5, x_ret15, accel5        (all -)
  G2 active flow         net1m, net15s, net60s, pos_frac5       (all +)
  G3 price response      impact5, hold_vs_sell                  (all -)
  G4 recovery            rec30, dd30                            (all -)
  G5 book                imb1, fresh                            (+/-)

Variants: each group alone, the full blend, and leave-one-out. A group earns
its place only if removing it makes Top5/Top20 materially worse out of sample.
"""
from __future__ import annotations

import argparse
import glob
import os
import time
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", category=RuntimeWarning)

EXTRA = {"G0_day": [("day_ret", -1)]}
GROUPS = {
    "G1_rel": [("x_ret1", -1), ("x_ret5", -1), ("x_ret15", -1), ("accel5", -1)],
    "G2_flow": [("net1m", 1), ("net15s", 1), ("net60s", 1), ("pos_frac5", 1)],
    "G3_resp": [("impact5", -1), ("hold_vs_sell", -1)],
    "G4_rec": [("rec30", -1), ("dd30", -1)],
    "G5_book": [("imb1", 1), ("fresh", -1)],
}
LABELS = ["x_fwd30", "up30", "mae30"]
MINUTE_STEP = 5
MIN_STOCKS = 100
_PC = {}


_PC = {}


def day_worker(args):
    path, lo, hi = args
    day = os.path.basename(path)[5:13]
    if not (lo <= day <= hi):
        return day, []
    derived = {"day_ret"}
    cols = sorted(({f for v in GROUPS.values() for f, _ in v} - derived) | set(LABELS)
                  | {"tmin", "symbol", "qualified", "mid"})
    df = pd.read_parquet(path, columns=cols)
    df = df[(df.qualified == 1) & (df.tmin % MINUTE_STEP == 0)]
    if len(df) < MIN_STOCKS * 5:
        return day, []
    pc = _PC.get(day)
    if pc is not None:
        df = df.join(pc, on="symbol")
    df["day_ret"] = df["mid"] / df["prev_close"] - 1
    rk = {}
    for c in sorted({f for v in {**GROUPS, **EXTRA}.values() for f, _ in v}):
        A = df.pivot(index="tmin", columns="symbol", values=c).rank(axis=1, pct=True).to_numpy(float)
        med = np.nanmedian(A, axis=1, keepdims=True)
        rk[c] = np.where(np.isfinite(A), A, med)
    gscore_all = {g: sum(s * rk[f] for f, s in spec) / len(spec)
                  for g, spec in {**GROUPS, **EXTRA}.items()}
    gscore = {g: gscore_all[g] for g in GROUPS}
    names = list(GROUPS)
    variants = {g: gscore[g] for g in names}
    variants["FULL"] = sum(gscore.values()) / len(names)
    for g in names:
        variants[f"DROP_{g}"] = (sum(gscore.values()) - gscore[g]) / (len(names) - 1)
    variants["FULL_noG3"] = (gscore["G1_rel"] + gscore["G2_flow"] + gscore["G4_rec"]
                             + gscore["G5_book"]) / 4
    variants["MIN_G1G2G4"] = (gscore["G1_rel"] + gscore["G2_flow"]
                              + gscore["G4_rec"]) / 3
    base4 = gscore["G1_rel"] + gscore["G2_flow"] + gscore["G4_rec"] + gscore["G5_book"]
    variants["FULL_plus_day"] = (base4 + gscore_all["G0_day"]) / 5
    variants["FULL_minus_day"] = base4 / 4
    lab = {c: df.pivot(index="tmin", columns="symbol", values=c).to_numpy(float)
           for c in LABELS}
    pool = {c: np.nanmean(lab[c], axis=1) for c in LABELS}
    out = []
    for name, S in variants.items():
        sv = np.where(np.isfinite(S), S, -np.inf)
        ncol = sv.shape[1]
        for k in (5, 20):
            idx = np.argpartition(-sv, min(k, ncol - 1), axis=1)[:, :k]
            rows = np.arange(sv.shape[0])[:, None]
            for c in LABELS:
                lv = lab[c][rows, idx]
                good = np.isfinite(lv) & np.isfinite(sv[rows, idx])
                top = np.where(good, lv, np.nan)
                out.append({"day": day, "variant": name, "k": k, "label": c,
                            "top": np.nanmean(top), "pool": np.nanmean(pool[c])})
    return day, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="/out/panel_v2")
    ap.add_argument("--dev", default="20240901,20241231")
    ap.add_argument("--oos", default="20250901,20251231")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default="/out/panel_v2/round2_ablation.parquet")
    args = ap.parse_args()
    from multiprocessing import Pool
    global _PC
    dev = tuple(args.dev.split(",")); oos = tuple(args.oos.split(","))
    pcf = f"{args.panel}/prevclose.parquet"
    if os.path.exists(pcf):
        pcd = pd.read_parquet(pcf)
        _PC = {d: g.set_index("symbol")["prev_close"] for d, g in pcd.groupby("day", sort=False)}
        print(f"[prevclose] days={len(_PC)}", flush=True)
    files = [f for f in sorted(glob.glob(f"{args.panel}/date=*.parquet"))
             if dev[0] <= os.path.basename(f)[5:13] <= dev[1]
             or oos[0] <= os.path.basename(f)[5:13] <= oos[1]]
    print(f"[plan] files={len(files)}", flush=True)
    jobs = [(f, min(dev[0], oos[0]), max(dev[1], oos[1])) for f in files]
    rows = []
    t0 = time.time(); done = 0
    with Pool(args.workers) as pool:
        for day, out in pool.imap_unordered(day_worker, jobs, chunksize=2):
            rows.extend(out); done += 1
            if done % 40 == 0:
                print(f"[{day}] {done}/{len(files)} elapsed={time.time()-t0:.0f}s", flush=True)
    df = pd.DataFrame(rows)
    df["period"] = np.where(df.day.between(dev[0], dev[1]), "dev", "oos")
    df.to_parquet(args.out, index=False)

    print("\n[ablation] Top20 x_fwd30 vs pool; t across days")
    print(f"  {'variant':12s} {'dev':>20s} {'oos':>20s}")
    order = (list(GROUPS) + ["FULL", "FULL_noG3", "MIN_G1G2G4",
                             "FULL_plus_day", "FULL_minus_day"]
             + [f"DROP_{g}" for g in GROUPS])
    for v in order:
        cells = []
        for per in ("dev", "oos"):
            x = df[(df.period == per) & (df.variant == v) & (df.k == 20) & (df.label == "x_fwd30")]
            d = (x.top - x.pool).dropna()
            t = d.mean() / (d.std(ddof=1) / np.sqrt(len(d))) if len(d) > 2 else np.nan
            cells.append(f"{d.mean():+.3%} (t={t:+.1f})")
        print(f"  {v:12s} {cells[0]:>20s} {cells[1]:>20s}")

    print("\n[risk] Top20 MAE and P(up), FULL vs DROP variants (oos)")
    for v in order + ["G0_day"]:
        m = df[(df.period == "oos") & (df.variant == v) & (df.k == 20) & (df.label == "mae30")]
        u = df[(df.period == "oos") & (df.variant == v) & (df.k == 20) & (df.label == "up30")]
        print(f"  {v:12s} mae={m.top.mean():+.3%} up={u.top.mean():.4f}")


if __name__ == "__main__":
    main()
