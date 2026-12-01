#!/usr/bin/env python3
"""Per-day L2 signal + price-path extractor (Route B research).

One expensive pass per trading day produces two small tables so that every
entry/exit variant can be evaluated later by joining them:

  signals/date=YYYYMMDD.parquet  one row per confirmation frame
  prices/date=YYYYMMDD.parquet   one row per symbol, ladder at fixed times

Nothing here decides a strategy; it only measures what was executable.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
import time
from multiprocessing import Pool

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import v1_core as C  # noqa: E402

DELAYS = [1, 2, 3, 10, 20]          # buckets after the signal frame (3s each)
BUDGET = 25_000.0                   # 2.5% of 1M
TIMES = {
    "0931": 9 * 3600 + 31 * 60,
    "0945": 9 * 3600 + 45 * 60,
    "1000": 10 * 3600,
    "1030": 10 * 3600 + 30 * 60,
    "1100": 11 * 3600,
    "1130": 11 * 3600 + 30 * 60,
    "1330": 13 * 3600 + 30 * 60,
    "1400": 14 * 3600,
    "1450": 14 * 3600 + 50 * 60,
    "1500": 15 * 3600,
}

_CTX = {}
_DAY_ROOT = {}
_PREV = {}
_SHARDS = (0,)


def _init(ctx, day_root, prev, shards):
    global _CTX, _DAY_ROOT, _PREV, _SHARDS
    _CTX, _DAY_ROOT, _PREV, _SHARDS = ctx, day_root, prev, shards


def _ladder_cols(df, side):
    qty, npv = C.ladder(df, side)
    return qty, npv


def extract_day(day):
    t0 = time.time()
    root = _DAY_ROOT[day]
    s = C.load_day(day, root, _SHARDS)
    if s is None:
        return day, 0, 0, 0.0
    prev = _PREV[day]
    s = C.add_market_context(s, _CTX[prev])
    s = s.sort_values(["wd_code", "bucket"], kind="mergesort")
    s["pct"] = s.wd_code.map(C.limit_pct)
    s["limit_up"] = (s.prev_close * (1 + s.pct)).round(2)
    s["limit_dn"] = (s.prev_close * (1 - s.pct)).round(2)

    # ---- signals -------------------------------------------------------
    mask = C.candidate_mask(s)
    sig = s.loc[mask, ["day", "wd_code", "bucket", "sec", "mid", "spread",
                       "imb1", "F15", "F60", "ret5m", "amt5m", "activity",
                       "spread_pct", "ask5", "bid5", "ma20", "ma60",
                       "ma20_prev5", "prev_close", "up_ratio", "limit_up"]].copy()
    sig = sig.rename(columns={"wd_code": "symbol"})
    if len(sig):
        snap = s.set_index(["wd_code", "bucket"])
        for d in DELAYS:
            keys = list(zip(sig.symbol, (sig.bucket + d).astype(int)))
            hit = snap.reindex(keys)
            ok = hit["mid"].notna().to_numpy()
            qty = np.zeros(len(sig)); npv = np.zeros(len(sig))
            px1 = np.full(len(sig), np.nan)
            if ok.any():
                q, n = C.ladder(hit[ok], "ask", budget=np.full(int(ok.sum()), BUDGET))
                qty[ok] = q
                npv[ok] = n
                px1[ok] = hit.loc[ok, "申卖价1"].to_numpy()
            sig[f"buy{d}_ok"] = ok
            sig[f"buy{d}_qty"] = qty
            sig[f"buy{d}_np"] = npv
            sig[f"buy{d}_px"] = np.where(qty > 0, npv / np.maximum(qty, 1e-12), np.nan)
            sig[f"buy{d}_px1"] = px1
            # limit-up lock: best ask sitting at the limit price means no lift
            sig[f"buy{d}_at_limit"] = (
                np.isfinite(px1) & (px1 >= hit["limit_up"].to_numpy() - 0.005))
        sig.to_parquet(f"{OUT}/signals/date={day}.parquet", index=False)

    # ---- price path ----------------------------------------------------
    rows = {}
    for key, sec in TIMES.items():
        tb = int(sec // 3)
        sub = s[s.bucket >= tb]
        if sub.empty:
            continue
        idx = sub.groupby("wd_code", sort=False)["bucket"].idxmin()
        rows[key] = s.loc[idx]
    base = None
    frames = []
    for key, df in rows.items():
        d = df.set_index("wd_code")
        d = d[~d.index.duplicated(keep="last")]
        if base is None:
            base = d[["prev_close", "pct", "limit_up", "limit_dn"]].copy()
        extra = {}
        bid_sh = np.zeros(len(d))
        bid_np = np.zeros(len(d))
        for i in range(1, 6):
            p = d[f"申买价{i}"].to_numpy(dtype=float)
            v = d[f"申买量{i}"].to_numpy(dtype=float) * 0.5
            ok = np.isfinite(p) & (p > 0) & np.isfinite(v) & (v > 0)
            bid_sh += np.where(ok, v, 0.0)
            bid_np += np.where(ok, p * v, 0.0)
            extra[f"{key}_bp{i}"] = p
            extra[f"{key}_bv{i}"] = v
        f = pd.DataFrame({
            "symbol": d.index,
            f"{key}_mid": d["mid"].to_numpy(dtype=float),
            f"{key}_asp": d["spread"].to_numpy(dtype=float),
            f"{key}_bid_sh": bid_sh,
            f"{key}_bid_np": bid_np,
            **extra,
        }).set_index("symbol")
        frames.append(f)
    if base is not None:
        px = pd.concat(frames, axis=1).join(base, how="left")
        px.insert(0, "day", day)
        px = px.reset_index()
        px.to_parquet(f"{OUT}/prices/date={day}.parquet", index=False)

    return day, len(sig), 0 if base is None else len(px), time.time() - t0


OUT = "/data/l2_study/routeb_v1"


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", default="", help="comma days, or 'sample:N:seed'")
    ap.add_argument("--shards", default="0")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    OUT = args.out
    shards = tuple(int(x) for x in args.shards.split(","))
    os.makedirs(f"{OUT}/signals", exist_ok=True)
    os.makedirs(f"{OUT}/prices", exist_ok=True)

    idx = C.day_index()
    all_days = sorted(idx)
    calendar = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in calendar[calendar.IsTradingDay == 1].TradingDate.tolist())
    prev = {}
    for d in all_days:
        try:
            prev[d] = cal[cal.index(d) - 1]
        except ValueError:
            print(f"[warn] {d} not in trading calendar, skipped", flush=True)
    all_days = [d for d in all_days if d in prev]

    if args.days.startswith("sample:"):
        _, n, seed = args.days.split(":")
        days = sorted(np.random.default_rng(int(seed)).choice(all_days, int(n), replace=False))
    elif args.days:
        days = [d.strip() for d in args.days.split(",") if d.strip()]
    else:
        days = all_days
    if not args.force:
        days = [d for d in days if not (os.path.exists(f"{OUT}/signals/date={d}.parquet")
                                        and os.path.exists(f"{OUT}/prices/date={d}.parquet"))]
    print(f"[plan] days={len(days)} shards={shards} workers={args.workers} out={OUT}",
          flush=True)

    # daily context for the session before each day
    t0 = time.time()
    need_days = sorted({prev[d] for d in days})
    hist = C.load_daily_history_for(need_days)
    ctx = {d: g.set_index("symbol")[["ma20", "ma60", "ma20_prev5", "close"]]
           for d, g in hist.groupby("day", sort=False)}
    print(f"[ctx] days={len(ctx)} rows={len(hist)} t={time.time()-t0:.0f}s", flush=True)

    done = 0
    t1 = time.time()
    global _CTX, _DAY_ROOT, _PREV, _SHARDS
    _CTX, _DAY_ROOT, _PREV, _SHARDS = ctx, idx, prev, shards
    with Pool(args.workers) as pool:
        for day, nsig, npx, dt in pool.imap_unordered(extract_day, days, chunksize=1):
            done += 1
            print(f"[{day}] sig={nsig} px={npx} t={dt:.0f}s "
                  f"({done}/{len(days)} elapsed={time.time()-t1:.0f}s)", flush=True)
    print(f"[done] {done} days in {time.time()-t1:.0f}s", flush=True)


if __name__ == "__main__":
    main()
