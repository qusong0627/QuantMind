#!/usr/bin/env python3
"""Event study for the three-part intraday signal:
price strength + persistent active buying + order-book absorption.

Signal (at 3s bucket b, features from b-1):
- price strength: 5-min return > 0, 5-min return - cross-sectional median > 0.2%,
  mid > intraday VWAP, mid within 0.3% of the prior 30-min high;
- active buying: trade OFI (buy-sell amount)/amount > 0.1 on a 5-bucket mean,
  positive in >=3 of last 5 buckets, large-trade share < 70%;
- absorption: 5-bucket buy volume / 5-level ask depth > 0.3, bid depth5 >= 0.8x
  its 20-bucket mean, order cancel rate < 70%.
- skip if at limit-up / no ask.

Forward metrics: 5/15/30-min mid returns, MFE/MAE (mark-to-market, NOT
realizable under T+1), and the realizable T+1 open/close net return after
commission/stamp/transfer/slippage. Also buy-fail rate and capacity.

Split: tune/observe 2022-2023, validate 2024 untouched. This script uses fixed
thresholds, so 2024 is a true holdout.

Requires /media/zbox (L2 warehouse) and /data (daily OHLC) mounted.
"""
from __future__ import annotations

import glob
import os
import random
import time

import numpy as np
import pandas as pd

SEED = 21
N_DAYS = 8
N_SYMBOLS = 80
HORIZONS_MIN = (5, 15, 30)
FEE = 0.003  # round-trip commission+stamp+transfer+slippage
BASE = "/media/zbox/nas-toshiba/l2-warehouse/parquet"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"


def sec_of_day(ms):
    h = ms // 10_000_000
    m = (ms // 100_000) % 100
    s = (ms // 1000) % 100
    return h * 3600 + m * 60 + s + (ms % 1000) / 1000.0


def limit_pct(sym: str) -> float:
    s = sym.split(".")[0]
    if s.startswith(("300", "301", "688", "689")):
        return 0.20
    if s.startswith(("4", "8", "92")):
        return 0.30
    return 0.10


def pick_days():
    rng = random.Random(SEED)
    out = []
    for years in (("2022", "2023"), ("2024",)):
        ds = sorted(os.path.basename(p).split("=")[1]
                    for p in glob.glob(BASE + "/snapshot/date=*")
                    if p.split("=")[1][:4] in years)
        rng.shuffle(ds)
        out += ds[:N_DAYS // 2]
    return out


def load_day(day):
    rng = random.Random(f"{SEED}-{day}")
    shard = rng.randrange(16)
    sf = f"{BASE}/snapshot/date={day}/shard_{shard:03d}.parquet"
    tf = f"{BASE}/trades/date={day}/shard_{shard:03d}.parquet"
    of = f"{BASE}/orders/date={day}/shard_{shard:03d}.parquet"
    if not all(os.path.exists(x) for x in (sf, tf, of)):
        return None
    cols = (["wd_code", "time_ms", "成交价", "当日累计成交量", "当日成交额",
             "前收盘"] + [f"申买价{i}" for i in range(1, 6)] +
            [f"申卖价{i}" for i in range(1, 6)] +
            [f"申买量{i}" for i in range(1, 6)] +
            [f"申卖量{i}" for i in range(1, 6)])
    s = pd.read_parquet(sf, columns=cols)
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
    s["prev_close"] = s["前收盘"] / 10000.0
    s = s[(s["申买价1"] > 0) & (s["申卖价1"] > 0) & (s["申卖价1"] >= s["申买价1"])]
    s["bucket"] = (s.sec // 3).astype(int)
    s = s.sort_values(["wd_code", "bucket"], kind="mergesort").drop_duplicates(
        ["wd_code", "bucket"], keep="last")
    s["mid"] = (s["申买价1"] + s["申卖价1"]) / 2
    g = s.groupby("wd_code", sort=False)
    s["ask1_next"] = g["申卖价1"].shift(-1)
    s["mid_next"] = g["mid"].shift(-1)
    s["vwap"] = s["当日成交额"] / (s["当日累计成交量"] + 1e-9)
    # amount unit may be 10k yuan; correct if far above price
    bad = s.vwap > s.mid * 50
    s.loc[bad, "vwap"] = s.loc[bad, "当日成交额"] * 10000 / (s.loc[bad, "当日累计成交量"] + 1e-9)
    s["ret5m"] = s.groupby("wd_code", sort=False)["mid"].pct_change(100)
    mkt = s.groupby("bucket")["ret5m"].median().rename("mkt_ret5m").reset_index()
    s = s.merge(mkt, on="bucket", how="left")
    s["rs5m"] = s.ret5m - s.mkt_ret5m
    s["rmax30"] = s.groupby("wd_code", sort=False)["mid"].transform(
        lambda x: x.rolling(600, min_periods=100).max().shift(1))
    s["above_vwap"] = s.mid > s.vwap

    t = pd.read_parquet(tf, columns=["wd_code", "time_ms", "price_yuan",
                                     "qty", "dir", "is_valid"])
    t = t[t.wd_code.isin(keep) & t.is_valid & t.dir.isin(["B", "S"])].copy()
    t["sec"] = t.time_ms.map(sec_of_day)
    t = t[((t.sec >= 9.5 * 3600) & (t.sec <= 11.5 * 3600)) |
          ((t.sec >= 13 * 3600) & (t.sec <= 15 * 3600))]
    t["bucket"] = (t.sec // 3).astype(int)
    t["amt"] = t.price_yuan * t.qty
    t["buy"] = t.dir.eq("B")
    t["large"] = t.amt >= 500_000
    t["buy_qty"] = t.qty.where(t.buy, 0.0)
    t["sell_qty"] = t.qty.where(~t.buy, 0.0)
    t["buy_amt"] = t.amt.where(t.buy, 0.0)
    t["sell_amt"] = t.amt.where(~t.buy, 0.0)
    t["large_amt"] = t.amt.where(t.large, 0.0)
    ta = t.groupby(["wd_code", "bucket"], sort=False).agg(
        trd_n=("qty", "size"), trd_buy_vol=("buy_qty", "sum"),
        trd_sell_vol=("sell_qty", "sum"), trd_buy_amt=("buy_amt", "sum"),
        trd_sell_amt=("sell_amt", "sum"), trd_amt=("amt", "sum"),
        trd_large_amt=("large_amt", "sum"),
    ).reset_index()

    o = pd.read_parquet(of, columns=["wd_code", "time_ms", "qty", "dir", "is_cancel"])
    o = o[o.wd_code.isin(keep) & o.dir.isin(["B", "S"])].copy()
    o["sec"] = o.time_ms.map(sec_of_day)
    o = o[((o.sec >= 9.5 * 3600) & (o.sec <= 11.5 * 3600)) |
          ((o.sec >= 13 * 3600) & (o.sec <= 15 * 3600))]
    o["bucket"] = (o.sec // 3).astype(int)
    oa = o.groupby(["wd_code", "bucket"], sort=False).agg(
        ord_n=("qty", "size"), ord_cancel=("is_cancel", "sum"),
        ord_qty=("qty", "sum")).reset_index()

    s["lag"] = s.bucket - 1
    s = s.merge(ta, left_on=["wd_code", "lag"], right_on=["wd_code", "bucket"],
                how="left", suffixes=("", "_t"))
    s = s.merge(oa, left_on=["wd_code", "lag"], right_on=["wd_code", "bucket"],
                how="left", suffixes=("", "_o"))
    g = s.groupby("wd_code", sort=False)
    s["ofi"] = (s.trd_buy_amt - s.trd_sell_amt) / (s.trd_amt + 1e-9)
    s["ofi_ma5"] = g["ofi"].transform(lambda x: x.rolling(5, min_periods=3).mean())
    s["ofi_pos5"] = g["ofi"].transform(
        lambda x: (x > 0).astype(int).rolling(5, min_periods=3).sum())
    s["large_share"] = s.trd_large_amt / (s.trd_amt + 1e-9)
    s["buy_qty5"] = g["trd_buy_vol"].transform(
        lambda x: x.rolling(5, min_periods=3).sum())
    s["bid5"] = s[[f"申买量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)
    s["ask5"] = s[[f"申卖量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)
    s["bid5_ma20"] = g["bid5"].transform(
        lambda x: x.rolling(20, min_periods=10).mean())
    s["ask_absorb"] = s.buy_qty5 / (s.ask5 + 1e-9)
    s["bid_rep"] = s.bid5 / (s.bid5_ma20 + 1e-9)
    s["cancel_rate"] = s.ord_cancel / (s.ord_n + 1e-9)
    for h in HORIZONS_MIN:
        s[f"fwd{h}"] = g["mid"].shift(-h * 20) / s.mid - 1
        gap = g["sec"].shift(-h * 20) - s.sec
        s.loc[gap > h * 60 + 6, f"fwd{h}"] = np.nan
    s["fwd60"] = s.groupby("wd_code", sort=False)["mid"].shift(-20) / s.mid - 1
    return s


def daily_next(day):
    cal = pd.read_parquet("/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    if day not in cal:
        return None
    i = cal.index(day)
    if i + 1 >= len(cal):
        return None
    nd = cal[i + 1]
    p = f"{DAILY}/dt={nd}/data.parquet"
    if not os.path.exists(p):
        return None
    df = pd.read_parquet(p, columns=["symbol", "open", "close"])
    return df.set_index("symbol")


def main():
    days = pick_days()
    print("[days]", days, flush=True)
    rows = []
    placebos = []
    for day in days:
        t0 = time.time()
        s = load_day(day)
        if s is None or s.empty:
            print(day, "empty", flush=True); continue
        nd = daily_next(day)
        lim = s.wd_code.map(limit_pct)
        s["limit_px"] = (s.prev_close * (1 + lim)).round(2)
        s["buy_fail"] = s["ask1_next"].isna() | (s["ask1_next"] >= s.limit_px - 0.005)
        sig = ((s.ret5m > 0) & (s.rs5m > 0.002) & s.above_vwap &
               (s.mid >= s.rmax30 * 0.997) &
               (s.ofi_ma5 > 0.10) & (s.ofi > 0) & (s.ofi_pos5 >= 3) &
               (s.large_share < 0.70) &
               (s.ask_absorb > 0.30) & (s.bid_rep > 0.80) &
               (s.cancel_rate < 0.70))
        cand = s[sig & ~s.buy_fail].sort_values(["wd_code", "bucket"])
        # dedupe per symbol with 30-min cooldown
        picked = []
        last = {}
        for _, r in cand.iterrows():
            b = int(r.bucket)
            if r.wd_code in last and b - last[r.wd_code] < 600:
                continue
            last[r.wd_code] = b
            picked.append(r)
        print(f"[{day}] rows={len(s):,} sig={len(cand):,} picks={len(picked)} "
              f"{time.time()-t0:.1f}s", flush=True)
        for r in picked:
            rec = {"day": day, "symbol": r.wd_code, "bucket": int(r.bucket),
                   "ret5m": r.ret5m, "rs5m": r.rs5m, "ofi": r.ofi,
                   "ask_absorb": r.ask_absorb, "bid_rep": r.bid_rep}
            for h in HORIZONS_MIN:
                rec[f"fwd{h}"] = r[f"fwd{h}"]
            rec["fwd60"] = r.fwd60
            if nd is not None and r.wd_code in nd.index:
                row = nd.loc[r.wd_code]
                rec["t1_open"] = float(row.open) / r.ask1_next - 1 - FEE
                rec["t1_close"] = float(row.close) / r.ask1_next - 1 - FEE
            rows.append(rec)
        # placebo: random 5% of eligible buckets, same dedupe
        rng = random.Random(f"{SEED}-{day}-pl")
        idx = rng.sample(range(len(s)), min(len(s), 5000))
        p = s.iloc[idx].copy()
        p = p[~p.buy_fail].sort_values(["wd_code", "bucket"])
        plast = {}
        npick = 0
        for _, r in p.iterrows():
            b = int(r.bucket)
            if r.wd_code in plast and b - plast[r.wd_code] < 600:
                continue
            plast[r.wd_code] = b
            rec = {"day": day, "symbol": r.wd_code}
            for h in HORIZONS_MIN:
                rec[f"fwd{h}"] = r[f"fwd{h}"]
            rec["fwd60"] = r.fwd60
            if nd is not None and r.wd_code in nd.index:
                row = nd.loc[r.wd_code]
                rec["t1_open"] = float(row.open) / r.ask1_next - 1 - FEE
                rec["t1_close"] = float(row.close) / r.ask1_next - 1 - FEE
            placebos.append(rec)
            npick += 1
            if npick >= len(picked):
                break

    df = pd.DataFrame(rows)
    pl = pd.DataFrame(placebos)
    print(f"\n[signals] n={len(df)} days={df.day.nunique()} "
          f"symbols={df.symbol.nunique()}", flush=True)
    if len(df):
        for c in ("fwd5", "fwd15", "fwd30", "fwd60", "t1_open", "t1_close"):
            if c in df:
                print(f"{c:9s} mean={df[c].mean():+.4%} median={df[c].median():+.4%} "
                      f"hit={np.mean(df[c] > 0):.0%} n={df[c].notna().sum()}")
        print(f"T+1 open>0 vs placebo: {np.mean(df.t1_open>0):.0%} vs "
              f"{np.mean(pl.t1_open>0):.0%}")
        print(f"T+1 close>0 vs placebo: {np.mean(df.t1_close>0):.0%} vs "
              f"{np.mean(pl.t1_close>0):.0%}")
        print(f"T+1 open mean: {df.t1_open.mean():+.2%} vs placebo "
              f"{pl.t1_open.mean():+.2%}")
        print(f"T+1 close mean: {df.t1_close.mean():+.2%} vs placebo "
              f"{pl.t1_close.mean():+.2%}")
        # by year / period
        df["year"] = df.day.str[:4]
        for y, g in df.groupby("year"):
            print(f"{y}: n={len(g)} fwd5={g.fwd5.mean():+.3%} "
                  f"fwd15={g.fwd15.mean():+.3%} fwd30={g.fwd30.mean():+.3%} "
                  f"T+1open={g.t1_open.mean():+.2%} T+1close={g.t1_close.mean():+.2%}")
    df.to_csv("/tmp/l2_signal_events.csv", index=False)
    pl.to_csv("/tmp/l2_signal_placebo.csv", index=False)
    print("[saved] /tmp/l2_signal_events.csv")


if __name__ == "__main__":
    main()
