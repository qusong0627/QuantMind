#!/usr/bin/env python3
"""Shared loader for the L2 Route-B studies.

Extracted verbatim from v1_route_b_replay.py, parameterised by warehouse
root / shard list so the same day can be read from any NAS disk.

Semantics are unchanged on purpose: any edit here invalidates the gold
check against the 2024-10 replay (signals 50/83/64/0/62 with shards 0+1).
"""
from __future__ import annotations

import os

import numpy as np
import pandas as pd

# 16-shard disks only (shard layout differs on the 8-shard disks)
DISKS = [
    "/media/zbox/nas-toshiba",
    "/media/zbox/nas-wd",
    "/media/zbox/sata",
    # 2026 sample lives on the 8-shard disks; their shard_000 is a different
    # (larger) slice of the market, which is fine for a standalone run but not
    # comparable with the 16-shard 2023-2025 panel.
    "/media/zbox/nas-seagate",
    "/media/zbox/nas-NSF2026",
]
L2_SUB = "l2-warehouse/parquet"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"


def sec_of_day(ms):
    h = ms // 10_000_000
    m = (ms // 100_000) % 100
    s = (ms // 1000) % 100
    return h * 3600 + m * 60 + s + (ms % 1000) / 1000.0


def limit_pct(sym):
    s = sym.split(".")[0]
    if s.startswith(("300", "301", "688", "689")):
        return 0.20
    if s.startswith(("4", "8", "92")):
        return 0.30
    return 0.10


def day_index():
    """day -> warehouse root, for 16-shard disks."""
    out = {}
    for root in DISKS:
        p = f"{root}/{L2_SUB}/snapshot"
        if not os.path.isdir(p):
            continue
        for d in os.listdir(p):
            if d.startswith("date="):
                out[d[5:]] = root
    return out


def load_day(day, root, shards, base_sub=L2_SUB):
    base = f"{root}/{base_sub}"
    frames = []
    for sh in shards:
        sf = f"{base}/snapshot/date={day}/shard_{sh:03d}.parquet"
        tf = f"{base}/trades/date={day}/shard_{sh:03d}.parquet"
        if not (os.path.exists(sf) and os.path.exists(tf)):
            continue
        s = pd.read_parquet(sf, columns=(
            ["wd_code", "time_ms", "成交价", "当日累计成交量", "当日成交额"]
            + [f"申买价{i}" for i in range(1, 6)]
            + [f"申卖价{i}" for i in range(1, 6)]
            + [f"申买量{i}" for i in range(1, 6)]
            + [f"申卖量{i}" for i in range(1, 6)]))
        keep = set(s.wd_code.dropna().unique())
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
        s["bid5"] = s[[f"申买量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)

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
        s["bamt"] = g["bamt"].shift(1).fillna(0.0)
        s["samt"] = g["samt"].shift(1).fillna(0.0)
        g = s.groupby("wd_code", sort=False)
        for n, name in ((5, "F15"), (20, "F60")):
            b = g["bamt"].transform(lambda x, n=n: x.rolling(n, min_periods=1).sum())
            a = g["samt"].transform(lambda x, n=n: x.rolling(n, min_periods=1).sum())
            s[name] = (b - a) / (b + a + 1e-9)
        s["ret5m"] = g["mid"].pct_change(100)
        s["low30"] = g["mid"].transform(lambda x: x.rolling(600, min_periods=100).min())
        s["high30s"] = g["mid"].transform(
            lambda x: x.rolling(10, min_periods=5).max().shift(1))
        s["amt5m"] = g["bamt"].transform(lambda x: x.rolling(100, min_periods=1).sum()) + \
                     g["samt"].transform(lambda x: x.rolling(100, min_periods=1).sum())
        s["amt5m_prev"] = g["amt5m"].shift(100)
        s["spread_pct"] = g["spread"].transform(
            lambda x: x.rolling(400, min_periods=50).rank(pct=True))
        s["activity"] = s.amt5m / (g["amt5m"].transform(
            lambda x: x.rolling(1200, min_periods=200).mean()) + 1e-9)
        s["day"] = day
        frames.append(s)
    if not frames:
        return None
    return pd.concat(frames, ignore_index=True)


def load_daily_history_for(need_days, start="20180101"):
    """[symbol, day, ma20, ma60, ma20_prev5, close] for the requested days.

    Rolling means are computed on the full history since `start`, so the
    values are identical to recomputing per call.
    """
    import glob

    end = max(need_days)
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        f = p + "/data.parquet"
        if not os.path.exists(f):
            continue
        x = pd.read_parquet(f, columns=["symbol", "close", "high", "low"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True).sort_values(
        ["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["ma20"] = g["close"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p["ma60"] = g["close"].transform(lambda x: x.rolling(60, min_periods=60).mean())
    p["ma20_prev5"] = g["ma20"].shift(5)
    return p[p.day.isin(set(need_days))]


def add_market_context(s, ctx_day):
    """Merge previous-session daily context (ma20/ma60/prev_close) and breadth."""
    s = s.merge(ctx_day[["ma20", "ma60", "ma20_prev5", "close"]],
                left_on="wd_code", right_index=True, how="left")
    s = s.rename(columns={"close": "prev_close"})
    br = s.groupby("bucket").apply(
        lambda x: float((x.mid > x.prev_close).mean())).rename("up_ratio").reset_index()
    return s.merge(br, on="bucket", how="left")


def candidate_mask(s):
    """Candidate B + confirmation. Breadth gate left to the caller."""
    up_ok = s.up_ratio >= 0.55
    b_ok = ((s.mid > s.ma60) & (s.ma20 > s.ma20_prev5) &
            (s.ret5m < 0) & (s.mid > s.low30) &
            (s.amt5m <= 0.8 * s.amt5m_prev) & up_ok)
    f15_prev = s.groupby("wd_code", sort=False)["F15"].shift(1)
    imb_prev = s.groupby("wd_code", sort=False)["imb1"].shift(1)
    # rolling(2, min_periods=2).apply(all) == current & previous
    f15_2 = ((s.F15 >= 0.2) & (f15_prev >= 0.2)).astype(float)
    imb_2 = ((s.imb1 >= 0.1) & (imb_prev >= 0.1)).astype(float)
    return (b_ok & (f15_2 > 0) & (s.F60 > 0) &
            (imb_2 > 0) & (s.mid > s.high30s) &
            (s.activity >= 1) & (s.spread_pct <= 0.75) &
            (s.ask5 > 0))


def ladder(s, side, budget=None, qty_cap=None):
    """Cumulative 50%-depth ladder. side: 'ask' (buy) or 'bid' (sell)."""
    px_cols = [f"申{'卖' if side == 'ask' else '买'}价{i}" for i in range(1, 6)]
    vol_cols = [f"申{'卖' if side == 'ask' else '买'}量{i}" for i in range(1, 6)]
    px = s[px_cols].to_numpy(dtype=float)
    vol = s[vol_cols].to_numpy(dtype=float) * 0.5
    bad = ~np.isfinite(px) | (px <= 0) | ~np.isfinite(vol) | (vol <= 0)
    px = np.where(bad, 0.0, px)
    vol = np.where(bad, 0.0, vol)
    if qty_cap is None:
        qty_cap = np.full(len(s), np.inf)
    if budget is None:
        budget = np.full(len(s), np.inf)
    out_qty = np.zeros(len(s))
    out_np = np.zeros(len(s))
    for k in range(5):
        take = np.minimum(vol[:, k], qty_cap - out_qty)
        take = np.minimum(take, (budget - out_np) / np.where(px[:, k] > 0, px[:, k], 1))
        take = np.where(take > 0, take, 0.0)
        out_qty += take
        out_np += take * px[:, k]
    return out_qty, out_np
