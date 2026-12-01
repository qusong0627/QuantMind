#!/usr/bin/env python3
"""Round-1 part 2: do the top-ranked stocks actually do better afterwards?

Three candidate scores (signs fixed on the development window):
  auc    : auction fields only            (gap, drift_early, drift_late, auc_amt_ratio)
  intra  : intraday factors only          (-x_ret5, net15s, imb1, -impact5)
  joint  : intraday + half weight auction

For every sampled minute we take Top5 / Top20 and compare with:
  - the qualified pool mean;
  - a size-matched random draw (same amt20-decile composition as the selected set).

Outputs: market-relative 30-min return, P(up), MFE, MAE. Watch list is not an
account portfolio -- no costs are applied here.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
import time
from multiprocessing import Pool

import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", category=RuntimeWarning)

MINUTE_STEP = 5
MIN_STOCKS = 100
SCORES = {
    "auc": [("gap", +1), ("drift_early", +1), ("drift_late", +1), ("auc_amt_ratio", -1)],
    "intra": [("x_ret5", -1), ("net15s", +1), ("imb1", +1), ("impact5", -1)],
}
LABELS = ["x_fwd30", "up30", "mfe30", "mae30"]


def ranks(df, col):
    p = df.pivot(index="tmin", columns="symbol", values=col)
    return p.rank(axis=1)


def day_stats(args):
    path, date_lo, date_hi = args
    day = os.path.basename(path)[5:13]
    if not (date_lo <= day <= date_hi):
        return day, []
    cols = sorted({f for v in SCORES.values() for f, _ in v}
                  | set(LABELS) | {"tmin", "symbol", "qualified", "amt20"})
    df = pd.read_parquet(path, columns=cols)
    df = df[(df.qualified == 1) & (df.tmin % MINUTE_STEP == 0)]
    if len(df) < MIN_STOCKS * 5:
        return day, []
    R = {}
    for c in sorted({f for v in SCORES.values() for f, _ in v} | {"amt20"}):
        A = ranks(df, c).to_numpy(dtype=float)
        med = np.nanmedian(A, axis=1, keepdims=True)
        R[c] = np.where(np.isfinite(A), A, med)
    L = {c: df.pivot(index="tmin", columns="symbol", values=c) for c in LABELS}
    n_per_row = np.maximum(np.isfinite(R["amt20"]).sum(axis=1, keepdims=True), 1)
    size_dec = np.where(np.isfinite(R["amt20"]),
                        9.999 * R["amt20"] / n_per_row, -1).astype(int)
    Smap = {name: sum(sgn * R[f] for f, sgn in spec) for name, spec in SCORES.items()}
    Smap["joint"] = Smap["intra"] + Smap["auc"]
    out = []
    for name, S in Smap.items():
        for k in (5, 20):
            for lab in LABELS:
                lv = L[lab].to_numpy(dtype=float)
                sv = np.asarray(S, dtype=float)
                ok = np.isfinite(sv) & np.isfinite(lv)
                if ok.sum(axis=1).mean() < MIN_STOCKS:
                    continue
                sv2 = np.where(ok, sv, -np.inf)
                idx = np.argpartition(-sv2, min(k, sv2.shape[1] - 1), axis=1)[:, :k]
                rows = np.arange(sv2.shape[0])[:, None]
                sel = np.isfinite(lv[rows, idx]) & np.isfinite(sv2[rows, idx])
                lab_top = np.where(sel, lv[rows, idx], np.nan)
                top_mean = np.nanmean(lab_top, axis=1)
                pool_mean = np.array([np.nanmean(np.where(ok[r], lv[r], np.nan), axis=0)
                                      for r in range(lv.shape[0])])
                # size-matched random: weight decile means by the selected set's mix
                sd = size_dec
                match = np.full(lv.shape[0], np.nan)
                for r in range(lv.shape[0]):
                    sel_dec = sd[r, idx[r]][sel[r]]
                    if not len(sel_dec):
                        continue
                    vals = []
                    for d in np.unique(sel_dec):
                        m = ok[r] & (sd[r] == d)
                        if m.sum() >= 5:
                            vals.append((np.sum(sel_dec == d), np.nanmean(lv[r][m])))
                    if vals:
                        w = np.array([v[0] for v in vals], float)
                        match[r] = float(np.sum(w * np.array([v[1] for v in vals])) / w.sum())
                out.append({"day": day, "score": name, "k": k, "label": lab,
                            "top": np.nanmean(top_mean), "pool": np.nanmean(pool_mean),
                            "match": np.nanmean(match), "n_min": len(top_mean)})
    return day, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="/out/panel_v2")
    ap.add_argument("--dev", default="20240901,20241231")
    ap.add_argument("--oos", default="20250901,20251231")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default="/out/panel_v2/round1_topn.parquet")
    args = ap.parse_args()
    dev = tuple(args.dev.split(",")); oos = tuple(args.oos.split(","))
    files = []
    for f in sorted(glob.glob(f"{args.panel}/date=*.parquet")):
        d = os.path.basename(f)[5:13]
        if (dev[0] <= d <= dev[1]) or (oos[0] <= d <= oos[1]):
            files.append(f)
    print(f"[plan] files={len(files)} dev={dev} oos={oos}", flush=True)
    jobs = [(f, min(dev[0], oos[0]), max(dev[1], oos[1])) for f in files]
    rows = []
    t0 = time.time(); done = 0
    with Pool(args.workers) as pool:
        for day, out in pool.imap_unordered(day_stats, jobs, chunksize=2):
            rows.extend(out); done += 1
            if done % 20 == 0:
                print(f"[{day}] {done}/{len(files)} elapsed={time.time()-t0:.0f}s", flush=True)
    df = pd.DataFrame(rows)
    df["period"] = np.where(df.day.between(dev[0], dev[1]), "dev", "oos")
    df.to_parquet(args.out, index=False)

    print("\n[top-N vs pool vs size-matched random]  label = x_fwd30")
    for name in ("auc", "intra", "joint"):
        for per in ("dev", "oos"):
            g = df[(df.score == name) & (df.period == per) & (df.label == "x_fwd30")]
            for k in (5, 20):
                x = g[g.k == k]
                if not len(x):
                    continue
                dd = (x.top - x.pool).dropna()
                tt = dd.mean() / (dd.std(ddof=1) / np.sqrt(len(dd))) if len(dd) > 2 else np.nan
                dm = (x.top - x.match).dropna()
                tm = dm.mean() / (dm.std(ddof=1) / np.sqrt(len(dm))) if len(dm) > 2 else np.nan
                print(f"  {name:6s} {per} Top{k:<2d} days={len(x):3d} "
                      f"top={x.top.mean():+.3%} pool={x.pool.mean():+.3%} "
                      f"top-pool={dd.mean():+.3%}(t={tt:+.1f}) "
                      f"top-match={dm.mean():+.3%}(t={tm:+.1f})")
    print("\n[up30 rate and MAE]  dev / oos")
    for name in ("auc", "intra", "joint"):
        for k in (5, 20):
            cells = []
            for per in ("dev", "oos"):
                u = df[(df.score == name) & (df.period == per) & (df.k == k) & (df.label == "up30")]
                m = df[(df.score == name) & (df.period == per) & (df.k == k) & (df.label == "mae30")]
                cells.append(f"{per}: up={u.top.mean():.3f}/{u.pool.mean():.3f} "
                             f"mae={m.top.mean():+.3%}/{m.pool.mean():+.3%}")
            print(f"  {name:6s} Top{k:<2d} " + " | ".join(cells))


if __name__ == "__main__":
    main()
