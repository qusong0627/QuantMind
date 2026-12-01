#!/usr/bin/env python3
"""Tick feature mining on the NAS L2 warehouse.

Goal: find trade/order-flow features that add to the 3-second snapshot book
model for 15s/60s mid-price returns. Causal alignment:
- snapshot at bucket b (3s grid);
- trade/order aggregates from bucket b-1 (the previous 3 seconds, already known);
- label = future mid return from b to b+h.

Sample: 12 random days from 2023-2024, one random shard/day, 80 symbols/day.
Output: univariate IC ranking, then LightGBM book-only vs book+trade/order,
with train/test split by day and net long-short after 10bp.

Run:
  docker run --rm -i -v /media/zbox:/media/zbox:ro \
    -v /home/zbox/projects/quantmind:/app -w /app quantmind-oss:latest \
    python backend/scripts/tick/l2_tick_feature_mining.py
"""
from __future__ import annotations

import glob
import os
import random
import time

import numpy as np
import pandas as pd
from lightgbm import LGBMRegressor
from scipy.stats import spearmanr

SEED = 11
N_DAYS = 12
N_SYMBOLS = 80
SHARDS = 16
HORIZONS = (5, 20)
FEE = 0.0010
BASE = "/media/zbox/nas-toshiba/l2-warehouse/parquet"
SNAP_COLS = (["wd_code", "time_ms", "成交价", "当日累计成交量", "当日成交额", "成交笔数"]
             + [f"申买价{i}" for i in range(1, 11)]
             + [f"申卖价{i}" for i in range(1, 11)]
             + [f"申买量{i}" for i in range(1, 11)]
             + [f"申卖量{i}" for i in range(1, 11)])


def sec_of_day(ms):
    h = ms // 10_000_000
    m = (ms // 100_000) % 100
    s = (ms // 1000) % 100
    return h * 3600 + m * 60 + s + (ms % 1000) / 1000.0


def pick():
    rng = random.Random(SEED)
    days = sorted(os.path.basename(p).split("=")[1]
                  for p in glob.glob(BASE + "/snapshot/date=*")
                  if p.split("=")[1][:4] in ("2023", "2024"))
    rng.shuffle(days)
    return days[:N_DAYS]


def load_day(day):
    rng = random.Random(f"{SEED}-{day}")
    shard = rng.randrange(SHARDS)
    sf = f"{BASE}/snapshot/date={day}/shard_{shard:03d}.parquet"
    tf = f"{BASE}/trades/date={day}/shard_{shard:03d}.parquet"
    of = f"{BASE}/orders/date={day}/shard_{shard:03d}.parquet"
    if not all(os.path.exists(x) for x in (sf, tf, of)):
        return None, None
    s = pd.read_parquet(sf, columns=SNAP_COLS)
    syms = sorted(s.wd_code.dropna().unique())
    if len(syms) > N_SYMBOLS:
        syms = rng.sample(syms, N_SYMBOLS)
    keep = set(syms)
    s = s[s.wd_code.isin(keep)].copy()
    s["sec"] = s.time_ms.map(sec_of_day)
    s = s[((s.sec >= 9.5 * 3600) & (s.sec <= 11.5 * 3600)) |
          ((s.sec >= 13 * 3600) & (s.sec <= 15 * 3600))]
    for c in [f"申买价{i}" for i in range(1, 11)] + [f"申卖价{i}" for i in range(1, 11)]:
        s[c] = s[c] / 10000.0
    s = s[(s["申买价1"] > 0) & (s["申卖价1"] > 0) & (s["申卖价1"] >= s["申买价1"])]
    s["bucket"] = (s.sec // 3).astype(int)
    s = s.sort_values(["wd_code", "bucket"], kind="mergesort").drop_duplicates(
        ["wd_code", "bucket"], keep="last")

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
    t["large_buy_qty"] = t.qty.where(t.buy & t.large, 0.0)
    t["large_sell_qty"] = t.qty.where(~t.buy & t.large, 0.0)
    ta = t.groupby(["wd_code", "bucket"], sort=False).agg(
        trd_n=("qty", "size"),
        trd_buy_vol=("buy_qty", "sum"),
        trd_sell_vol=("sell_qty", "sum"),
        trd_buy_amt=("buy_amt", "sum"),
        trd_sell_amt=("sell_amt", "sum"),
        trd_amt_sum=("amt", "sum"),
        trd_qty_sum=("qty", "sum"),
        trd_max_qty=("qty", "max"),
        trd_large_buy=("large_buy_qty", "sum"),
        trd_large_sell=("large_sell_qty", "sum"),
    ).reset_index()
    ta["trd_vwap"] = ta.trd_amt_sum / (ta.trd_qty_sum + 1e-9)

    o = pd.read_parquet(of, columns=["wd_code", "time_ms", "price_yuan",
                                     "qty", "dir", "is_cancel"])
    o = o[o.wd_code.isin(keep) & o.dir.isin(["B", "S"])].copy()
    o["sec"] = o.time_ms.map(sec_of_day)
    o = o[((o.sec >= 9.5 * 3600) & (o.sec <= 11.5 * 3600)) |
          ((o.sec >= 13 * 3600) & (o.sec <= 15 * 3600))]
    o["bucket"] = (o.sec // 3).astype(int)
    o["buy"] = o.dir.eq("B")
    o["buy_vol"] = o.qty.where(o.buy, 0.0)
    o["sell_vol"] = o.qty.where(~o.buy, 0.0)
    o["buy_cancel"] = o.qty.where(o.buy & o.is_cancel, 0.0)
    o["sell_cancel"] = o.qty.where(~o.buy & o.is_cancel, 0.0)
    oa = o.groupby(["wd_code", "bucket"], sort=False).agg(
        ord_n=("qty", "size"),
        ord_buy_vol=("buy_vol", "sum"),
        ord_sell_vol=("sell_vol", "sum"),
        ord_cancel_n=("is_cancel", "sum"),
        ord_buy_cancel=("buy_cancel", "sum"),
        ord_sell_cancel=("sell_cancel", "sum"),
    ).reset_index()

    s["lag"] = s.bucket - 1
    s = s.merge(ta, left_on=["wd_code", "lag"], right_on=["wd_code", "bucket"],
                how="left", suffixes=("", "_t"))
    s = s.merge(oa, left_on=["wd_code", "lag"], right_on=["wd_code", "bucket"],
                how="left", suffixes=("", "_o"))
    return s, (day, shard)


def features(s):
    bid1, ask1 = s["申买价1"], s["申卖价1"]
    bidv1, askv1 = s["申买量1"].fillna(0), s["申卖量1"].fillna(0)
    mid = (bid1 + ask1) / 2
    s["mid"] = mid
    s["spread"] = (ask1 - bid1) / mid
    s["imb1"] = (bidv1 - askv1) / (bidv1 + askv1 + 1e-9)
    b5 = s[[f"申买量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)
    a5 = s[[f"申卖量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)
    b10 = s[[f"申买量{i}" for i in range(1, 11)]].fillna(0).sum(axis=1)
    a10 = s[[f"申卖量{i}" for i in range(1, 11)]].fillna(0).sum(axis=1)
    s["imb5"] = (b5 - a5) / (b5 + a5 + 1e-9)
    s["imb10"] = (b10 - a10) / (b10 + a10 + 1e-9)
    s["depth_ratio5"] = np.log1p(b5 / (a5 + 1e-9))
    s["micro_prem"] = ((bid1 * askv1 + ask1 * bidv1) /
                       (bidv1 + askv1 + 1e-9)) / mid - 1
    s["trade_vs_mid"] = s["成交价"] / 10000.0 / mid - 1
    g = s.groupby("wd_code", sort=False)
    s["ret1"] = g["mid"].pct_change(1)
    s["ret5"] = g["mid"].pct_change(5)
    s["ret20"] = g["mid"].pct_change(20)
    s["vol5"] = g["ret1"].transform(lambda x: x.rolling(5, min_periods=3).std())
    for c in ("当日累计成交量", "当日成交额", "成交笔数"):
        s[c + "_d1"] = g[c].diff(1)
        s[c + "_d5"] = g[c].diff(5)
    s["tod"] = s.sec - 9.5 * 3600
    s["is_pm"] = (s.sec >= 13 * 3600).astype(int)

    eps = 1e-9
    s["trd_ofi_amt"] = (s.trd_buy_amt - s.trd_sell_amt) / (s.trd_buy_amt + s.trd_sell_amt + eps)
    s["trd_ofi_vol"] = (s.trd_buy_vol - s.trd_sell_vol) / (s.trd_buy_vol + s.trd_sell_vol + eps)
    s["trd_ofi_n"] = (s.trd_n.fillna(0) - 0)  # intensity proxy
    s["trd_large_ofi"] = (s.trd_large_buy - s.trd_large_sell) / (s.trd_large_buy + s.trd_large_sell + eps)
    s["trd_amt"] = s.trd_buy_amt + s.trd_sell_amt
    s["trd_avg_size"] = s.trd_qty_sum / (s.trd_n + eps)
    s["trd_max_share"] = s.trd_max_qty / (s.trd_qty_sum + eps)
    s["trd_vwap_dev"] = s.trd_vwap / mid - 1
    s["ord_ofi_vol"] = (s.ord_buy_vol - s.ord_sell_vol) / (s.ord_buy_vol + s.ord_sell_vol + eps)
    s["ord_ofi_n"] = (s.ord_n.fillna(0) - 0)
    s["ord_cancel_rate"] = s.ord_cancel_n / (s.ord_n + eps)
    s["ord_cancel_imb"] = (s.ord_buy_cancel - s.ord_sell_cancel) / (
        s.ord_buy_cancel + s.ord_sell_cancel + eps)
    s["ord_to_trd"] = s.ord_n / (s.trd_n + eps)
    s["ord_avg_size"] = (s.ord_buy_vol + s.ord_sell_vol) / (s.ord_n + eps)
    s["trd_x_imb"] = s.trd_ofi_amt * s.imb10
    s["ord_x_spread"] = s.ord_ofi_vol / (s.spread + eps)
    s["large_x_depth"] = s.trd_large_ofi * s.depth_ratio5
    # rolling intensity/acceleration (causal)
    g = s.groupby("wd_code", sort=False)
    for c in ("trd_amt", "trd_ofi_amt", "ord_ofi_vol", "ord_cancel_rate"):
        s[c + "_ma5"] = g[c].transform(lambda x: x.rolling(5, min_periods=3).mean())
        s[c + "_chg5"] = s[c] - s[c + "_ma5"]

    book = ["spread", "imb1", "imb5", "imb10", "depth_ratio5", "micro_prem",
            "trade_vs_mid", "ret1", "ret5", "ret20", "vol5",
            "当日累计成交量_d1", "当日成交额_d1", "成交笔数_d1",
            "当日累计成交量_d5", "当日成交额_d5", "成交笔数_d5", "tod", "is_pm"]
    flow = ["trd_ofi_amt", "trd_ofi_vol", "trd_large_ofi", "trd_amt",
            "trd_avg_size", "trd_max_share", "trd_vwap_dev",
            "ord_ofi_vol", "ord_cancel_rate", "ord_cancel_imb",
            "ord_to_trd", "ord_avg_size", "trd_x_imb", "ord_x_spread",
            "large_x_depth", "trd_amt_ma5", "trd_amt_chg5",
            "trd_ofi_amt_ma5", "trd_ofi_amt_chg5",
            "ord_ofi_vol_ma5", "ord_ofi_vol_chg5",
            "ord_cancel_rate_ma5", "ord_cancel_rate_chg5"]
    for h in HORIZONS:
        s[f"fwd{h}"] = g["mid"].shift(-h) / mid - 1
        gap = g["sec"].shift(-h) - s.sec
        s.loc[gap > h * 3 + 6, f"fwd{h}"] = np.nan
    return s, book, flow


def univariate(df, feats):
    out = []
    for h in HORIZONS:
        sub = df[df[f"fwd{h}"].notna()]
        for c in feats:
            x = sub[c].replace([np.inf, -np.inf], np.nan)
            m = x.notna()
            if m.sum() < 1000:
                continue
            ic = spearmanr(x[m], sub.loc[m, f"fwd{h}"]).correlation
            out.append({"h": h, "feature": c, "ic": float(ic), "n": int(m.sum())})
    return pd.DataFrame(out)


def main():
    random.seed(SEED)
    days = pick()
    print("[days]", days, flush=True)
    frames = []
    for day in days:
        t0 = time.time()
        s, info = load_day(day)
        if s is None or s.empty:
            print(day, "empty", flush=True); continue
        s, book, flow = features(s)
        s["day"] = day
        frames.append(s[["day", "wd_code", "bucket", "sec"] + book + flow +
                        [f"fwd{h}" for h in HORIZONS]])
        print(f"[{day}] shard={info[1]} rows={len(s):,} syms={s.wd_code.nunique()} "
              f"{time.time()-t0:.1f}s", flush=True)
    data = pd.concat(frames, ignore_index=True)
    print(f"[data] rows={len(data):,} days={data.day.nunique()} "
          f"symbols={data.wd_code.nunique()}", flush=True)

    n_days = data.day.nunique()
    n_test = max(1, min(n_days - 1, max(2, n_days // 3)))
    test_days = set(random.Random(SEED + 1).sample(
        sorted(data.day.unique()), n_test))
    tr = data[~data.day.isin(test_days)].copy()
    te = data[data.day.isin(test_days)].copy()
    print(f"[split] train={tr.day.nunique()} test={te.day.nunique()}", flush=True)

    uni = univariate(te, book + flow)
    print("\n=== top univariate IC (test) ===")
    for h in HORIZONS:
        u = uni[uni.h == h].sort_values("ic", key=lambda x: x.abs(), ascending=False)
        print(f"\nh={h} ({h*3}s)")
        print(u.head(15).to_string(index=False))

    for h in HORIZONS:
        trh = tr[tr[f"fwd{h}"].notna()].copy()
        teh = te[te[f"fwd{h}"].notna()].copy()
        res = {}
        for name, fs in (("book", book), ("book+flow", book + flow)):
            X = trh[fs].replace([np.inf, -np.inf], np.nan).fillna(0.0)
            y = trh[f"fwd{h}"].to_numpy()
            m = LGBMRegressor(n_estimators=200, learning_rate=0.05,
                              num_leaves=31, min_child_samples=500,
                              subsample=0.8, colsample_bytree=0.8,
                              random_state=SEED, n_jobs=8)
            m.fit(X, y)
            teh["pred"] = m.predict(
                teh[fs].replace([np.inf, -np.inf], np.nan).fillna(0.0))
            ic = spearmanr(teh.pred, teh[f"fwd{h}"]).correlation
            top, bot, ls = [], [], []
            for _, g in teh.groupby("bucket"):
                if len(g) < 20:
                    continue
                n = max(1, len(g) // 10)
                gg = g.sort_values("pred")
                top.append(gg.tail(n)[f"fwd{h}"].mean())
                bot.append(gg.head(n)[f"fwd{h}"].mean())
                ls.append(top[-1] - bot[-1])
            res[name] = (ic, np.mean(top), np.mean(bot), np.mean(ls))
            print(f"\n[h={h}] {name:9s} IC={ic:+.4f} top={np.mean(top):+.4%} "
                  f"bot={np.mean(bot):+.4%} L-S={np.mean(ls):+.4%} "
                  f"net={np.mean(ls)-FEE:+.4%}", flush=True)
        if "book+flow" in res and "book" in res:
            print(f"[h={h}] IC gain={res['book+flow'][0]-res['book'][0]:+.4f} "
                  f"L-S gain={res['book+flow'][3]-res['book'][3]:+.4%}")


if __name__ == "__main__":
    main()
