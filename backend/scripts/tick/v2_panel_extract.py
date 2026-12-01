#!/usr/bin/env python3
"""Round-1 per-minute observation panel.

One row per (day, symbol, trading minute) with:
  - intraday factor groups 1-5 (group 6 sector is disabled: no PIT membership)
  - 500-day / 20-day background from daily bars up to the previous session
  - auction fields known by 09:25
  - forward labels 1/5/15/30/60 minutes, MFE/MAE over 30 minutes,
    market-relative versions (market = equal-weight mean of the same universe)

No decision rule is applied here: this script only measures.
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

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
VAL = "/data/quantdb/5_technical_derived/valuation"
AUCTION = "/out/auction_v1"
OUT = "/out/panel_v2"
_DAY_ROOT = {}
_PREV = {}
_SHARDS = (0,)
_UNIVERSE = None


def load_daily_ctx(need_days):
    """Background per (prev-day, symbol): 500d range, 20d stats, ma, amt20."""
    end = max(need_days)
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not ("20160101" <= d <= end):
            continue
        f = p + "/data.parquet"
        if not os.path.exists(f):
            continue
        x = pd.read_parquet(f, columns=["symbol", "close", "high", "low", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True).sort_values(
        ["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["ma20"] = g["close"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p["ma60"] = g["close"].transform(lambda x: x.rolling(60, min_periods=60).mean())
    p["hi500"] = g["high"].transform(lambda x: x.rolling(500, min_periods=250).max())
    p["lo500"] = g["low"].transform(lambda x: x.rolling(500, min_periods=250).min())
    p["hi20"] = g["high"].transform(lambda x: x.rolling(20, min_periods=20).max())
    p["lo20"] = g["low"].transform(lambda x: x.rolling(20, min_periods=20).min())
    p["ret1"] = g["close"].pct_change()
    p["std20"] = g["ret1"].transform(lambda x: x.rolling(20, min_periods=20).std())
    p["amt20"] = g["amount"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p = p[p.day.isin(set(need_days))]
    out = p.set_index(["day", "symbol"])[
        ["close", "ma20", "ma60", "hi500", "lo500", "hi20", "lo20", "std20", "amt20"]]
    return out


def load_valuation(need_days):
    frames = []
    for d in need_days:
        f = f"{VAL}/dt={d}/data.parquet"
        if os.path.exists(f):
            x = pd.read_parquet(f, columns=["symbol", "total_mv"])
            x["day"] = d
            frames.append(x)
    if not frames:
        return pd.DataFrame(columns=["day", "symbol", "total_mv"])
    return pd.concat(frames, ignore_index=True)


def minute_panel(s, day):
    s = s.copy()
    # true (unshifted) trade amounts: load_day shifted bamt/samt by one bucket
    g = s.groupby("wd_code", sort=False)
    s["bamt_raw"] = g["bamt"].shift(-1).fillna(0.0)
    s["samt_raw"] = g["samt"].shift(-1).fillna(0.0)
    s["net"] = s.bamt_raw - s.samt_raw
    s["tot"] = s.bamt_raw + s.samt_raw
    s["net15s"] = g["net"].transform(lambda x: x.rolling(5, min_periods=3).sum()) / \
                  (g["tot"].transform(lambda x: x.rolling(5, min_periods=3).sum()) + 1e-9)
    s["net60s"] = g["net"].transform(lambda x: x.rolling(20, min_periods=10).sum()) / \
                  (g["tot"].transform(lambda x: x.rolling(20, min_periods=10).sum()) + 1e-9)
    s["tmin"] = np.where(s.sec < 12 * 3600,
                         ((s.sec - 9.5 * 3600) // 60).astype(int),
                         120 + ((s.sec - 13 * 3600) // 60).astype(int))
    s = s[(s.tmin >= 0) & (s.tmin < 240)]
    s["session"] = (s.tmin >= 120).astype(int)

    gm = s.groupby(["wd_code", "tmin"], sort=False)
    m = gm.agg(
        mid=("mid", "last"), hi=("mid", "max"), lo=("mid", "min"),
        spread=("spread", "last"), imb1=("imb1", "last"),
        ask5=("ask5", "last"), bid5=("bid5", "last"),
        bamt=("bamt_raw", "sum"), samt=("samt_raw", "sum"),
        net15s=("net15s", "last"), net60s=("net60s", "last"),
        n3s=("mid", "size"),
    ).reset_index()
    m["day"] = day
    m["session"] = (m.tmin >= 120).astype(int)
    m = m.sort_values(["wd_code", "tmin"], kind="mergesort").reset_index(drop=True)
    gs = m.groupby("wd_code", sort=False)

    # ---- group 1: relative strength and acceleration -------------------
    m["ret1"] = gs["mid"].pct_change(1)
    m["ret5"] = gs["mid"].pct_change(5)
    m["ret15"] = gs["mid"].pct_change(15)
    m["ret5_prev"] = gs["ret5"].shift(5)
    m["accel5"] = m["ret5"] - m["ret5_prev"]
    # do not cross the lunch break
    for k, col in ((1, "ret1"), (5, "ret5"), (15, "ret15")):
        bad = (m.tmin - k) < (m.session * 120)
        m.loc[bad, col] = np.nan
    m.loc[(m.tmin - 10) < (m.session * 120), "accel5"] = np.nan
    for col in ("ret1", "ret5", "ret15"):
        m[f"mkt_{col}"] = m.groupby("tmin")[col].transform("mean")
        m[f"x_{col}"] = m[col] - m[f"mkt_{col}"]

    # ---- group 2: persistence of active buying -------------------------
    m["net1m"] = (m.bamt - m.samt) / (m.bamt + m.samt + 1e-9)
    m["pos_frac5"] = gs["net1m"].transform(
        lambda x: x.rolling(5, min_periods=3).apply(lambda y: float((y > 0).mean()), raw=True))
    m["net_amt5"] = gs["bamt"].transform(lambda x: x.rolling(5, min_periods=3).sum()) - \
                    gs["samt"].transform(lambda x: x.rolling(5, min_periods=3).sum())
    m["amt5"] = gs["bamt"].transform(lambda x: x.rolling(5, min_periods=3).sum()) + \
                gs["samt"].transform(lambda x: x.rolling(5, min_periods=3).sum())

    # ---- group 3: price response to flow -------------------------------
    # return per unit of normalised net flow; undefined in quiet windows
    m["impact5"] = np.where(m.amt5 > 0, m.ret5 / (np.abs(m.net_amt5) / (m.amt5 + 1e-9) + 1e-3),
                            np.nan)
    # price does not fall despite selling: ret5 when net_amt5<0
    m["hold_vs_sell"] = np.where(m.net_amt5 < 0, m.ret5, np.nan)

    # ---- group 4: drawdown and recovery --------------------------------
    m["hi30"] = gs["hi"].transform(lambda x: x.rolling(30, min_periods=5).max())
    m["lo30"] = gs["lo"].transform(lambda x: x.rolling(30, min_periods=5).min())
    m["dd30"] = m.mid / m.hi30 - 1
    m["rec30"] = m.mid / m.lo30 - 1

    # ---- group 5: book and trading conditions --------------------------
    m["depth"] = m.ask5 + m.bid5
    m["fresh"] = m.n3s  # 3s snapshots inside the minute (20 = complete)

    # ---- labels --------------------------------------------------------
    for k in (1, 5, 15, 30, 60):
        m[f"fwd{k}"] = gs["mid"].shift(-k) / m["mid"] - 1
        bad = (m.tmin + k) > (m.session * 120 + 119)
        m.loc[bad, f"fwd{k}"] = np.nan
    fmax = pd.concat([gs["hi"].shift(-k) for k in range(1, 31)], axis=1).max(axis=1)
    fmin = pd.concat([gs["lo"].shift(-k) for k in range(1, 31)], axis=1).min(axis=1)
    m["mfe30"] = fmax / m.mid - 1
    m["mae30"] = fmin / m.mid - 1
    m.loc[(m.tmin + 30) > (m.session * 120 + 119), ["mfe30", "mae30"]] = np.nan
    for k in (5, 15, 30, 60):
        mk = m.groupby("tmin")[f"fwd{k}"].transform("mean")
        m[f"x_fwd{k}"] = m[f"fwd{k}"] - mk
    m["up30"] = (m.fwd30 > 0).astype(float)
    m.loc[m.fwd30.isna(), "up30"] = np.nan
    return m


def extract_day(day):
    t0 = time.time()
    root = _DAY_ROOT[day]
    s = C.load_day(day, root, _SHARDS)
    if s is None:
        return day, 0, time.time() - t0
    if _UNIVERSE:
        s = s[s.wd_code.isin(_UNIVERSE)]
        if s.empty:
            return day, 0, time.time() - t0
    m = minute_panel(s, day)
    prev = _PREV[day]
    ctx = _CTX_DICT[prev]
    m = m.merge(ctx, left_on="wd_code", right_index=True, how="left")
    v = _VAL_DICT.get(prev)
    if v is not None:
        m = m.merge(v, left_on="wd_code", right_index=True, how="left")
    else:
        m["total_mv"] = np.nan
    if os.path.exists(f"{AUCTION}/date={day}.parquet"):
        a = pd.read_parquet(f"{AUCTION}/date={day}.parquet")
        a = a.rename(columns={"symbol": "wd_code"})[[
            "wd_code", "auc_p_0925", "auc_v_0925", "auc_amt_0925",
            "auc_p_0915", "auc_p_0920", "auc_v_0920"]]
        m = m.merge(a, on="wd_code", how="left")
        m["gap"] = m.auc_p_0925 / m.close - 1
        m["drift_early"] = m.auc_p_0920 / m.auc_p_0915 - 1
        m["drift_late"] = m.auc_p_0925 / m.auc_p_0920 - 1
        m["auc_amt_ratio"] = m.auc_amt_0925 / (m.amt20 * 10000.0)
    else:
        for c in ("gap", "drift_early", "drift_late", "auc_amt_ratio"):
            m[c] = np.nan
    # 500-day structure
    m["pos500"] = (m.mid - m.lo500) / (m.hi500 - m.lo500).replace(0, np.nan)
    m["dist_ma20"] = m.mid / m.ma20 - 1
    m["dist_ma60"] = m.mid / m.ma60 - 1
    m["dist_hi20"] = m.mid / m.hi20 - 1
    m["dist_lo20"] = m.mid / m.lo20 - 1
    # data-quality flag: liquid enough, quoted, sane spread
    m["qualified"] = ((m.amt20 >= 3000) & (m.mid > 0) & (m.n3s > 0)
                      & (m.spread < 0.02) & m.pos500.notna()).astype(int)
    keep = ["day", "wd_code", "tmin", "session", "mid", "hi", "lo", "spread", "imb1",
            "ask5", "bid5", "depth", "fresh", "ret1", "ret5", "ret15", "accel5",
            "x_ret1", "x_ret5", "x_ret15", "net1m", "net15s", "net60s", "pos_frac5",
            "net_amt5", "amt5", "impact5", "hold_vs_sell", "dd30", "rec30",
            "gap", "drift_early", "drift_late", "auc_amt_ratio",
            "pos500", "dist_ma20", "dist_ma60", "dist_hi20", "dist_lo20",
            "std20", "amt20", "total_mv", "qualified",
            "fwd1", "fwd5", "fwd15", "fwd30", "fwd60",
            "x_fwd5", "x_fwd15", "x_fwd30", "x_fwd60", "mfe30", "mae30", "up30"]
    m = m[keep].rename(columns={"wd_code": "symbol"})
    m.to_parquet(f"{OUT}/date={day}.parquet", index=False)
    return day, len(m), time.time() - t0


_CTX_DICT = {}
_VAL_DICT = {}


def main():
    global OUT, AUCTION, _DAY_ROOT, _PREV, _SHARDS, _UNIVERSE, _CTX_DICT, _VAL_DICT
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", default="")
    ap.add_argument("--shards", default="0")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--auction", default=AUCTION)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    OUT, _SHARDS = args.out, tuple(int(x) for x in args.shards.split(","))
    AUCTION = args.auction
    os.makedirs(OUT, exist_ok=True)
    idx = C.day_index()
    days = sorted(idx)
    if args.days:
        days = [d.strip() for d in args.days.split(",") if d.strip()]
    if not args.force:
        days = [d for d in days if not os.path.exists(f"{OUT}/date={d}.parquet")]
    print(f"[plan] days={len(days)} shards={_SHARDS} workers={args.workers}", flush=True)
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    prev = {}
    for d in days:
        try:
            prev[d] = cal[cal.index(d) - 1]
        except ValueError:
            pass
    days = [d for d in days if d in prev]
    need = sorted(set(prev[d] for d in days))
    t0 = time.time()
    ctx_all = load_daily_ctx(need)
    val_all = load_valuation(need)
    global _CTX_DICT, _VAL_DICT
    _CTX_DICT = {d: g.droplevel(0) for d, g in ctx_all.groupby(level=0)}
    _VAL_DICT = {d: g.drop(columns=["day"]).set_index("symbol")["total_mv"]
                 for d, g in val_all.groupby("day")}
    print(f"[ctx] days={len(need)} rows={len(ctx_all)} val={len(val_all)} "
          f"t={time.time()-t0:.0f}s", flush=True)
    _DAY_ROOT, _PREV = idx, prev
    done = 0
    t1 = time.time()
    with Pool(args.workers) as pool:
        for day, n, dt in pool.imap_unordered(extract_day, days, chunksize=1):
            done += 1
            if done % 10 == 0 or done == len(days):
                print(f"[{day}] rows={n} t={dt:.0f}s ({done}/{len(days)} "
                      f"elapsed={time.time()-t1:.0f}s)", flush=True)
    print(f"[done] {done} days in {time.time()-t1:.0f}s", flush=True)


if __name__ == "__main__":
    main()
