#!/usr/bin/env python3
"""V1 replay ENGINE MECHANICS PILOT (not a strict V1 P&L run).

Purpose: validate the event-time clock, 3s snapshot + trades feature update,
delayed depth-limited fills and the cash/inventory ledger on one NAS day/shard.
It intentionally does NOT output a strategy return: fee table, PIT sector
members, index-minute data, Route-A base positions and a final untouched L2
sample are still missing.

Rules implemented in this pilot (simplified, frozen):
- one random shard/day, up to 80 symbols;
- candidate B: daily uptrend (close>MA60, MA20 rising), last 5-min return <0,
  mid above the rolling 30-min low, last-5-min amount <=0.8x prior 5-min;
- confirmation: F15>=0.20 for 2 frames, F60>0, imb1>=0.10 for 2 frames,
  mid>prior 30s high, activity>=1, spread<=75th pct, visible ask depth>0;
- Route B: buy at t+3s next valid snapshot, consume 50% of visible ask1-5,
  partial fill allowed, no same-day sell.
"""
from __future__ import annotations

import glob
import os
import random

import numpy as np
import pandas as pd

SEED = 31
DAY = "20241021"
SHARD = 0
N_SYMBOLS = 80
DELAY_BUCKETS = 1  # 3 seconds
FEE_COMMISSION = 0.00025
FEE_MIN = 5.0
FEE_TRANSFER = 0.00001
INIT = 1_000_000.0
POS_PCT = 0.025
BASE = "/media/zbox/nas-toshiba/l2-warehouse/parquet"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"


def sec_of_day(ms):
    h = ms // 10_000_000
    m = (ms // 100_000) % 100
    s = (ms // 1000) % 100
    return h * 3600 + m * 60 + s + (ms % 1000) / 1000.0


def load():
    rng = random.Random(SEED)
    sf = f"{BASE}/snapshot/date={DAY}/shard_{SHARD:03d}.parquet"
    tf = f"{BASE}/trades/date={DAY}/shard_{SHARD:03d}.parquet"
    s = pd.read_parquet(sf, columns=(
        ["wd_code", "time_ms", "成交价", "当日累计成交量", "当日成交额"]
        + [f"申买价{i}" for i in range(1, 6)]
        + [f"申卖价{i}" for i in range(1, 6)]
        + [f"申买量{i}" for i in range(1, 6)]
        + [f"申卖量{i}" for i in range(1, 6)]))
    syms = sorted(s.wd_code.dropna().unique())
    if len(syms) > N_SYMBOLS:
        syms = rng.sample(syms, N_SYMBOLS)
    keep = set(syms)
    s = s[s.wd_code.isin(keep)].copy()
    s["sec"] = s.time_ms.map(sec_of_day)
    s = s[((s.sec >= 9.5 * 3600) & (s.sec <= 11.5 * 3600)) |
          ((s.sec >= 13 * 3600) & (s.sec <= 15 * 3600))]
    for c in [f"申买价{i}" for i in range(1, 6)] + [f"申卖价{i}" for i in range(1, 6)]:
        s[c] = s[c] / 10000.0
    s = s[(s["申买价1"] > 0) & (s["申卖价1"] > 0)]
    s["bucket"] = (s.sec // 3).astype(int)
    s = s.sort_values(["wd_code", "bucket"], kind="mergesort").drop_duplicates(
        ["wd_code", "bucket"], keep="last")
    s["mid"] = (s["申买价1"] + s["申卖价1"]) / 2
    s["spread"] = (s["申卖价1"] - s["申买价1"]) / s.mid
    s["imb1"] = ((s["申买量1"].fillna(0) - s["申卖量1"].fillna(0)) /
                 (s["申买量1"].fillna(0) + s["申卖量1"].fillna(0) + 1e-9))
    s["ask5"] = s[[f"申卖量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)

    t = pd.read_parquet(tf, columns=["wd_code", "time_ms", "price_yuan",
                                     "qty", "dir", "is_valid"])
    t = t[t.wd_code.isin(keep) & t.is_valid & t.dir.isin(["B", "S"])].copy()
    t["sec"] = t.time_ms.map(sec_of_day)
    t = t[((t.sec >= 9.5 * 3600) & (t.sec <= 11.5 * 3600)) |
          ((t.sec >= 13 * 3600) & (t.sec <= 15 * 3600))]
    t["bucket"] = (t.sec // 3).astype(int)
    t["amt"] = t.price_yuan * t.qty
    t["buy"] = t.dir.eq("B")
    t["bamt"] = t.amt.where(t.buy, 0.0)
    t["samt"] = t.amt.where(~t.buy, 0.0)
    ta = t.groupby(["wd_code", "bucket"], sort=False).agg(
        bamt=("bamt", "sum"), samt=("samt", "sum")).reset_index()
    s = s.merge(ta, on=["wd_code", "bucket"], how="left")
    s["bamt"] = s.bamt.fillna(0.0); s["samt"] = s.samt.fillna(0.0)
    g = s.groupby("wd_code", sort=False)
    # trades in bucket b are not complete at snapshot b -> use b-1
    s["bamt"] = g["bamt"].shift(1).fillna(0.0)
    s["samt"] = g["samt"].shift(1).fillna(0.0)
    g = s.groupby("wd_code", sort=False)
    for n, name in ((5, "F15"), (20, "F60")):
        s[name] = (g["bamt"].transform(lambda x, n=n: x.rolling(n, min_periods=1).sum())
                   - g["samt"].transform(lambda x, n=n: x.rolling(n, min_periods=1).sum())) / (
            g["bamt"].transform(lambda x, n=n: x.rolling(n, min_periods=1).sum())
            + g["samt"].transform(lambda x, n=n: x.rolling(n, min_periods=1).sum()) + 1e-9)
    s["ret5m"] = g["mid"].pct_change(100)
    s["low30"] = g["mid"].transform(lambda x: x.rolling(600, min_periods=100).min())
    s["high30s"] = g["mid"].transform(
        lambda x: x.rolling(10, min_periods=5).max().shift(1))
    s["amt5m"] = g["bamt"].transform(lambda x: (x + 0).rolling(100, min_periods=1).sum()) + \
                 g["samt"].transform(lambda x: (x + 0).rolling(100, min_periods=1).sum())
    s["amt5m_prev"] = g["amt5m"].shift(100)
    s["spread_pct"] = g["spread"].transform(
        lambda x: x.rolling(400, min_periods=50).rank(pct=True))
    s["activity"] = s.amt5m / (g["amt5m"].transform(
        lambda x: x.rolling(1200, min_periods=200).mean()) + 1e-9)
    return s, syms


def daily_context(syms):
    rows = []
    for d in sorted(glob.glob(f"{DAILY}/dt=*")):
        day = os.path.basename(d).split("=")[1]
        if not ("20180101" <= day <= DAY):
            continue
        p = d + "/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "close", "high", "low"])
        df = df[df.symbol.isin(syms)]
        if len(df):
            df["day"] = day
            rows.append(df)
    p = pd.concat(rows, ignore_index=True).sort_values(
        ["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["h500"] = g["high"].transform(lambda x: x.rolling(500, min_periods=500).max())
    p["l500"] = g["low"].transform(lambda x: x.rolling(500, min_periods=500).min())
    p["ma20"] = g["close"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p["ma60"] = g["close"].transform(lambda x: x.rolling(60, min_periods=60).mean())
    p["ma20_prev5"] = g["ma20"].shift(5)
    last = p[p.day == DAY].set_index("symbol")
    return last


def main():
    s, syms = load()
    dc = daily_context(syms)
    print(f"[data] rows={len(s):,} symbols={s.wd_code.nunique()}")
    # simple candidate B, no market/sector module in this mechanics pilot
    s = s.merge(dc[["ma20", "ma60", "ma20_prev5", "h500", "l500"]],
                left_on="wd_code", right_index=True, how="left")
    s["b_ok"] = ((s.mid > s.ma60) & (s.ma20 > s.ma20_prev5) &
                 (s.ret5m < 0) & (s.mid > s.low30) &
                 (s.amt5m <= 0.8 * s.amt5m_prev))
    s["f15_ok"] = s.F15 >= 0.20
    s["f15_2"] = s.groupby("wd_code", sort=False)["f15_ok"].transform(
        lambda x: x.rolling(2, min_periods=2).sum() == 2)
    s["imb_ok"] = s.imb1 >= 0.10
    s["imb_2"] = s.groupby("wd_code", sort=False)["imb_ok"].transform(
        lambda x: x.rolling(2, min_periods=2).sum() == 2)
    s["confirm"] = (s.b_ok & s.f15_2 & (s.F60 > 0) & s.imb_2 &
                    (s.mid > s.high30s) & (s.activity >= 1) &
                    (s.spread_pct <= 0.75) & (s.ask5 > 0))
    # candidate validity 3 minutes (60 buckets): keep first signal per symbol/3min
    s["sig"] = s.confirm
    s["sig_bucket"] = s.bucket
    signals = s[s.sig].copy()
    # fill at t+1 bucket using 50% visible ask1..5
    snap = s[["wd_code", "bucket", "申卖价1", "申卖价2", "申卖价3",
              "申卖价4", "申卖价5", "申卖量1", "申卖量2", "申卖量3",
              "申卖量4", "申卖量5"]].copy()
    snap = snap.set_index(["wd_code", "bucket"])
    cash = INIT
    pos = {}
    fills = []
    unfilled = 0
    for _, r in signals.sort_values("bucket").iterrows():
        tb = int(r.bucket) + DELAY_BUCKETS
        key = (r.wd_code, tb)
        if key not in snap.index:
            unfilled += 1; continue
        q = snap.loc[key]
        if isinstance(q, pd.DataFrame):
            q = q.iloc[-1]
        px_levels = [q[f"申卖价{i}"] for i in range(1, 6)]
        vol_levels = [q[f"申卖量{i}"] * 0.5 for i in range(1, 6)]
        if not any(v > 0 for v in vol_levels):
            unfilled += 1; continue
        budget = min(cash, INIT * POS_PCT)
        qty = 0.0; cost = 0.0
        for px, v in zip(px_levels, vol_levels):
            if not np.isfinite(px) or px <= 0 or v <= 0:
                continue
            take = min(v, (budget - cost) / px)
            if take <= 0:
                break
            qty += take; cost += take * px
            if cost >= budget:
                break
        if qty <= 0:
            unfilled += 1; continue
        fee = max(cost * FEE_COMMISSION, FEE_MIN) + cost * FEE_TRANSFER
        if cost + fee > cash:
            unfilled += 1; continue
        cash -= cost + fee
        pos[r.wd_code] = pos.get(r.wd_code, 0) + qty
        fills.append({"symbol": r.wd_code, "bucket": tb, "qty": qty,
                      "avg_px": cost / qty, "cost": cost, "fee": fee})
    print(f"[signals] {len(signals):,}  [fills] {len(fills):,}  "
          f"[unfilled] {unfilled:,}")
    if fills:
        f = pd.DataFrame(fills)
        print(f"[fills] avg notional={f.cost.mean():,.0f} "
              f"avg fee={f.fee.mean():,.2f} symbols={f.symbol.nunique()}")
    print(f"[ledger] cash={cash:,.0f} positions={len(pos)} "
          f"gross={sum(pos.values()):,.0f} shares")
    print("[note] engine mechanics only; no exit/P&L, no market/sector gate, "
          "no PIT fees; not a V1 result.")


if __name__ == "__main__":
    main()
