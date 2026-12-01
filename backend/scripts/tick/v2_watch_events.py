#!/usr/bin/env python3
"""Watch-event ledger.

First entry of a stock into the Top5 of the Round-2 score on a given day is
one observation event. The event stores what was known at that minute (why it
was picked, auction risk, 500-day background, quotes) and everything that
happened afterwards (5/15/30/60-min returns, MFE/MAE, next-day sellable).

Stocks that leave the list, or are vetoed by the auction risk marker, keep
being tracked -- nothing is dropped.
"""
from __future__ import annotations

import argparse
import glob
import os
from multiprocessing import Pool

import numpy as np
import pandas as pd

GROUPS = {
    "G1_rel": [("x_ret1", -1), ("x_ret5", -1), ("x_ret15", -1), ("accel5", -1)],
    "G2_flow": [("net1m", 1), ("net15s", 1), ("net60s", 1), ("pos_frac5", 1)],
    "G4_rec": [("rec30", -1), ("dd30", -1)],
    "G5_book": [("imb1", 1), ("fresh", -1)],
}
FACTORS = sorted({f for v in GROUPS.values() for f, _ in v})
KEEP = ["day", "symbol", "tmin", "mid", "spread", "depth", "gap", "drift_early",
        "drift_late", "auc_amt_ratio", "pos500", "dist_ma20", "dist_ma60",
        "std20", "amt20", "total_mv", "qualified",
        "fwd5", "fwd15", "fwd30", "fwd60", "x_fwd30", "mfe30", "mae30", "up30"]
TOP = 5
RISK_THR = 0.8


def day_worker(args):
    path, lo, hi, price_dir, cal = args
    day = os.path.basename(path)[5:13]
    if not (lo <= day <= hi):
        return day, None
    cols = sorted(set(FACTORS) | set(KEEP))
    df = pd.read_parquet(path, columns=cols)
    df = df[df.qualified == 1]
    if len(df) < 2000:
        return day, None
    rk = {}
    for c in FACTORS:
        A = df.pivot(index="tmin", columns="symbol", values=c).rank(axis=1, pct=True).to_numpy(float)
        med = np.nanmedian(A, axis=1, keepdims=True)
        rk[c] = np.where(np.isfinite(A), A, med)
    gs = {g: sum(s * rk[f] for f, s in spec) / len(spec) for g, spec in GROUPS.items()}
    S = sum(gs.values()) / len(gs)
    sv = np.where(np.isfinite(S), S, -np.inf)
    syms = df.pivot(index="tmin", columns="symbol", values="mid").columns.to_numpy()
    tmins = df.pivot(index="tmin", columns="symbol", values="mid").index.to_numpy()
    k = min(TOP, sv.shape[1] - 1)
    idx = np.argpartition(-sv, k, axis=1)[:, :k]
    rows = np.arange(sv.shape[0])[:, None]
    ok = np.isfinite(sv[rows, idx])
    # risk marker per selected cell
    rk_risk = {}
    for c in ("auc_amt_ratio", "gap"):
        A = df.pivot(index="tmin", columns="symbol", values=c).rank(axis=1, pct=True).to_numpy(float)
        rk_risk[c] = A
    risk = (rk_risk["auc_amt_ratio"] + rk_risk["gap"]) / 2

    # episode starts: selected this minute, not selected in the previous minute
    tpos = {int(t): r for r, t in enumerate(tmins)}
    spos = {str(s): j for j, s in enumerate(syms)}
    sel = {}
    for r in range(sv.shape[0]):
        for j in range(idx.shape[1]):
            if ok[r, j]:
                sel.setdefault(syms[idx[r, j]], []).append((tmins[r], risk[r, idx[r, j]]))
    out = []
    md = df.set_index(["tmin", "symbol"])
    for sym, entries in sel.items():
        entries.sort()
        t, rsv = entries[0]
        if (t, sym) not in md.index:
            continue
        row = md.loc[(t, sym)]
        if isinstance(row, pd.DataFrame):
            row = row.iloc[-1]
        r_i = int(np.where(tmins == t)[0][0])
        c_j = int(np.where(syms == sym)[0][0])
        out.append({
            "day": day, "symbol": sym, "tmin": int(t),
            "score": float(sv[r_i, c_j]),
            "auction_risk": float(rsv) if np.isfinite(rsv) else np.nan,
            "vetoed": bool(np.isfinite(rsv) and rsv >= RISK_THR),
            "reason": "G1+G2+G4+G5 blend",
            "removed_tmin": int(entries[-1][0]),
            "first_sel_count": len(entries),
            **{c: row.get(c) for c in KEEP if c not in ("day", "symbol", "tmin")},
        })
    ev = pd.DataFrame(out)
    if ev.empty:
        return day, ev
    # next-day sellable price
    try:
        i = cal.index(day)
        d1 = cal[i + 1]
    except (ValueError, IndexError):
        d1 = None
    if d1:
        pf = f"{price_dir}/prices/date={d1}.parquet"
        if os.path.exists(pf):
            px = pd.read_parquet(pf, columns=["symbol", "0945_mid"])
            px = px.set_index("symbol")["0945_mid"]
            ev["next_sell_px"] = ev.symbol.map(px)
            ev["next_sell_ret"] = ev.next_sell_px / ev.mid - 1
            ev["next_sell_ret_net"] = ev.next_sell_ret - 0.001
    return day, ev


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="/out/panel_v2")
    ap.add_argument("--prices", default="/out/routeb_v1")
    ap.add_argument("--start", default="20240101")
    ap.add_argument("--end", default="20251231")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default="/out/panel_v2/watch_events.parquet")
    args = ap.parse_args()
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    files = [f for f in sorted(glob.glob(f"{args.panel}/date=*.parquet"))
             if args.start <= os.path.basename(f)[5:13] <= args.end]
    print(f"[plan] files={len(files)}", flush=True)
    jobs = [(f, args.start, args.end, args.prices, cal) for f in files]
    frames = []
    with Pool(args.workers) as pool:
        for day, ev in pool.imap_unordered(day_worker, jobs, chunksize=4):
            if ev is not None and len(ev):
                frames.append(ev)
    if not frames:
        print("[empty]")
        return
    df = pd.concat(frames, ignore_index=True)
    df.to_parquet(args.out, index=False)
    df["y"] = df.day.str[:4]
    print(f"[events] {len(df)} rows, {df.symbol.nunique()} stocks, "
          f"{df.day.nunique()} days -> {args.out}")
    print(f"[dedup] events/day mean={len(df)/df.day.nunique():.1f} "
          f"range={df.groupby('day').size().min()}~{df.groupby('day').size().max()}")
    print("\n[outcome by year] event-level (deduplicated)")
    print(df.groupby("y").agg(events=("symbol", "size"), fwd30=("fwd30", "mean"),
                              x30=("x_fwd30", "mean"), up=("up30", "mean"),
                              mae=("mae30", "mean"), nd=("next_sell_ret_net", "mean")
                              ).round(4).to_string())
    print("\n[vetoed vs kept]")
    print(df.groupby(["y", "vetoed"]).agg(n=("symbol", "size"), x30=("x_fwd30", "mean"),
                                          up=("up30", "mean"), mae=("mae30", "mean")
                                          ).round(4).to_string())


if __name__ == "__main__":
    main()
