#!/usr/bin/env python3
"""Round-1 calibration + auction-veto branch.

1) Calibration: bin the intraday score into deciles per minute, then check
   whether a higher score really means a higher P(up30), separately on the
   development window and the held-out window.
2) Veto: take the intraday Top20 each minute and remove names flagged by the
   auction risk marker (rule fixed on dev). Both the kept and the removed
   groups keep being tracked.
"""
from __future__ import annotations

import argparse
import glob
import os
import time
from multiprocessing import Pool

import numpy as np
import pandas as pd

INTRA = [("x_ret5", -1), ("net15s", +1), ("imb1", +1), ("impact5", -1)]
AUCRISK = [("auc_amt_ratio", +1), ("gap", +1)]
COLS = sorted({f for f, _ in INTRA + AUCRISK} | {"up30", "x_fwd30", "mae30",
                                                "tmin", "symbol", "qualified"})
MINUTE_STEP = 5
BINS = 10


def day_worker(args):
    path, lo, hi = args
    day = os.path.basename(path)[5:13]
    if not (lo <= day <= hi):
        return day, None
    df = pd.read_parquet(path, columns=COLS)
    df = df[(df.qualified == 1) & (df.tmin % MINUTE_STEP == 0)]
    if len(df) < 500:
        return day, None
    rk = {}
    for c in {f for f, _ in INTRA + AUCRISK}:
        rk[c] = df.pivot(index="tmin", columns="symbol", values=c).rank(axis=1, pct=True)
    score = sum(s * rk[f] for f, s in INTRA)
    risk = sum(s * rk[f] for f, s in AUCRISK)
    lab = {c: df.pivot(index="tmin", columns="symbol", values=c) for c in
           ("up30", "x_fwd30", "mae30")}
    n = score.shape[1]
    q = np.clip(np.floor(score.rank(axis=1, pct=True) * BINS), 0, BINS - 1)
    rec = []
    qn = q.fillna(-1).astype(int).to_numpy(); sv = score.to_numpy(float); rv = risk.to_numpy(float)
    for c in ("up30", "x_fwd30", "mae30"):
        lv = lab[c].to_numpy(float)
        for b in range(BINS):
            m = (qn == b) & np.isfinite(lv) & np.isfinite(sv)
            if m.sum() == 0:
                continue
            rec.append({"day": day, "label": c, "bin": b, "n": int(m.sum()),
                        "sum": float(np.nansum(lv[m]))})
    # veto branch: intraday Top20, split by auction risk
    sv2 = np.where(np.isfinite(sv), sv, -np.inf)
    k = min(20, n - 1)
    idx = np.argpartition(-sv2, k, axis=1)[:, :k]
    rows = np.arange(sv2.shape[0])[:, None]
    selok = np.isfinite(sv2[rows, idx])
    rv_sel = np.where(selok, rv[rows, idx], np.nan)
    # veto rule: auction risk (mean of the two auction rank percentiles) >= 0.8
    veto = selok & (rv_sel >= 0.8)
    keep = selok & ~veto
    for c in ("up30", "x_fwd30", "mae30"):
        lv = lab[c].to_numpy(float)
        v = np.where(veto, lv[rows, idx], np.nan)
        kp = np.where(keep, lv[rows, idx], np.nan)
        rec.append({"day": day, "label": c, "bin": -1, "n": int(np.isfinite(v).sum()),
                    "sum": float(np.nansum(v))})
        rec.append({"day": day, "label": c, "bin": -2, "n": int(np.isfinite(kp).sum()),
                    "sum": float(np.nansum(kp))})
    return day, rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="/out/panel_v2")
    ap.add_argument("--dev", default="20240901,20241231")
    ap.add_argument("--oos", default="20250901,20251231")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default="/out/panel_v2/round1_calib.parquet")
    args = ap.parse_args()
    dev = tuple(args.dev.split(",")); oos = tuple(args.oos.split(","))
    files = [f for f in sorted(glob.glob(f"{args.panel}/date=*.parquet"))
             if dev[0] <= os.path.basename(f)[5:13] <= dev[1]
             or oos[0] <= os.path.basename(f)[5:13] <= oos[1]]
    print(f"[plan] files={len(files)}", flush=True)
    jobs = [(f, min(dev[0], oos[0]), max(dev[1], oos[1])) for f in files]
    rows = []
    t0 = time.time(); done = 0
    with Pool(args.workers) as pool:
        for day, rec in pool.imap_unordered(day_worker, jobs, chunksize=2):
            if rec:
                rows.extend(rec)
            done += 1
            if done % 30 == 0:
                print(f"[{day}] {done}/{len(files)} elapsed={time.time()-t0:.0f}s", flush=True)
    df = pd.DataFrame(rows)
    df["period"] = np.where(df.day.between(dev[0], dev[1]), "dev", "oos")
    df.to_parquet(args.out, index=False)

    print("\n[calibration] intraday score decile -> P(up30) / mean x_fwd30")
    print("  bin   dev_up   oos_up   dev_x     oos_x")
    for b in range(BINS):
        cells = []
        for per in ("dev", "oos"):
            up = df[(df.period == per) & (df.label == "up30") & (df.bin == b)]
            xr = df[(df.period == per) & (df.label == "x_fwd30") & (df.bin == b)]
            cells.append((up["sum"].sum() / up.n.sum(), xr["sum"].sum() / xr.n.sum()))
        print(f"  {b:>3d}  {cells[0][0]:.4f}   {cells[1][0]:.4f}  "
              f"{cells[0][1]:+.3%}  {cells[1][1]:+.3%}")

    print("\n[auction veto] intraday Top20, drop top-30% auction risk")
    for per in ("dev", "oos"):
        for lab, name in (("x_fwd30", "mean x_fwd30"), ("up30", "P(up)"),
                          ("mae30", "mean MAE")):
            v = df[(df.period == per) & (df.label == lab) & (df.bin == -1)]
            k = df[(df.period == per) & (df.label == lab) & (df.bin == -2)]
            print(f"  {per} {name:12s} vetoed={v['sum'].sum()/max(v.n.sum(),1):+.4f} "
                  f"kept={k['sum'].sum()/max(k.n.sum(),1):+.4f} "
                  f"veto_n={int(v.n.sum())} keep_n={int(k.n.sum())}")


if __name__ == "__main__":
    main()
