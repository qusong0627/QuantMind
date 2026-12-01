#!/usr/bin/env python3
"""Layered daily score -> Top 500 watch list.

Factor signs come from the platform factor library's last six monthly IC
snapshots (factor_research/ic.parquet, through 2026-10-30):

    positive : REV1M .176, HLPOS .172, PRICEZ .168, PBPCTL .162, MA20BIAS .161,
               DASTD .115, TURN20 .114, STOM .113, PB .110, REV5D .108,
               UPVOLRATIO .098, BIGDOWN .094, AMOUNT20 .093
    negative : MOM20 -.197, MOM60 -.121, RELRET60 -.121, BETA -.080

We rebuild the same factors from daily bars for the whole market (the library
itself only stores a ~165-name sample per monthly snapshot), keep the sign of
each factor as the recent IC implies, and layer them into categories:

    反转/位置 : rev1m, rev5d, hlpos20, ma20bias
    流动性     : turn20, amt20, upvolratio20
    波动       : dastd20, bigdown20
    估值       : pb, pb_pctl
    筹码       : price_vs_main_cost, va_pos_60, poc_dist_60   (if available)

Composite = equal-weight mean of the available category scores. This is a
sign-from-recent-IC heuristic, not a fitted model; the holdout check is the
job of the following simulation.
"""
from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
VAL = "/data/quantdb/5_technical_derived/valuation"


def load_daily(start="20240101", end="20261110"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "high", "low", "close",
                                        "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True).sort_values(["symbol", "day"], kind="mergesort")
    return p


def compute_factors(p):
    g = p.groupby("symbol", sort=False)
    p["ret1"] = g["close"].pct_change()
    p["ret5"] = g["close"].pct_change(5)
    p["ret20"] = g["close"].pct_change(20)
    p["ma20"] = g["close"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p["ma60"] = g["close"].transform(lambda x: x.rolling(60, min_periods=60).mean())
    p["ma120"] = g["close"].transform(lambda x: x.rolling(120, min_periods=80).mean())
    p["hi500"] = g["high"].transform(lambda x: x.rolling(500, min_periods=250).max())
    p["lo500"] = g["low"].transform(lambda x: x.rolling(500, min_periods=250).min())
    p["pos500"] = (p.close - p.lo500) / (p.hi500 - p.lo500).replace(0, np.nan)
    p["slope60"] = g["ma60"].transform(lambda x: x / x.shift(20) - 1)
    p["hi20"] = g["high"].transform(lambda x: x.rolling(20, min_periods=20).max())
    p["lo20"] = g["low"].transform(lambda x: x.rolling(20, min_periods=20).min())
    p["std20"] = g["ret1"].transform(lambda x: x.rolling(20, min_periods=20).std())
    p["amt20"] = g["amount"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p["vol20"] = g["volume"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p["upvol"] = (p.volume.where(p.ret1 > 0, 0.0)).groupby(p.symbol).transform(
        lambda x: x.rolling(20, min_periods=20).sum())
    p["totvol"] = g["volume"].transform(lambda x: x.rolling(20, min_periods=20).sum())
    p["bigdown"] = (p.ret1 < -0.03).astype(float).groupby(p.symbol).transform(
        lambda x: x.rolling(20, min_periods=20).sum())
    p["mclose"] = g["close"].transform(lambda x: x.rolling(60, min_periods=40).mean())
    p["sclose"] = g["close"].transform(lambda x: x.rolling(60, min_periods=40).std())

    p["rev1m"] = -p.ret20
    p["rev5d"] = -p.ret5
    p["hlpos20"] = (p.close - p.lo20) / (p.hi20 - p.lo20).replace(0, np.nan)
    p["ma20bias"] = p.close / p.ma20 - 1
    p["dastd20"] = p.std20
    p["upvolratio20"] = p.upvol / p.totvol.replace(0, np.nan)
    p["bigdown20"] = p.bigdown
    p["pricez"] = (p.close - p.mclose) / p.sclose.replace(0, np.nan)
    p["dist_ma120"] = p.close / p.ma120 - 1
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chip", default="")
    ap.add_argument("--breadth", default="/out/panel_2026/stock_breadth.parquet")
    ap.add_argument("--model", default="/out/model_scores_pit.parquet")
    ap.add_argument("--model-weight", type=float, default=1.0)
    ap.add_argument("--model2", default="")
    ap.add_argument("--model2-weight", type=float, default=4.0)
    ap.add_argument("--model3", default="")
    ap.add_argument("--model3-weight", type=float, default=4.0)
    ap.add_argument("--st", default="/data/quantdb/2_base_sector/st_pit/st_pit.parquet")
    ap.add_argument("--exclude-bj", action="store_true", default=True)
    ap.add_argument("--start", default="20260401")
    ap.add_argument("--end", default="20261021")
    ap.add_argument("--top", type=int, default=500)
    ap.add_argument("--min-amt", type=float, default=3000.0)
    ap.add_argument("--out", default="/out/panel_2026/daily_score.parquet")
    args = ap.parse_args()

    p = load_daily(end=args.end)
    p = compute_factors(p)
    # valuation for PB
    vals = []
    for d in sorted(p.day.unique()):
        f = f"{VAL}/dt={d}/data.parquet"
        if os.path.exists(f):
            v = pd.read_parquet(f, columns=["symbol", "pb", "circulating_capital"])
            v["day"] = d
            vals.append(v)
    if vals:
        v = pd.concat(vals, ignore_index=True)
        p = p.merge(v, on=["day", "symbol"], how="left")
        p["pb_pctl"] = p.groupby("day")["pb"].rank(pct=True)
        p["turn1"] = p.volume / p.circulating_capital.replace(0, np.nan)
        p["turn20"] = p.groupby("symbol", sort=False)["turn1"].transform(
            lambda x: x.rolling(20, min_periods=20).mean())
    else:
        p["pb"] = np.nan; p["pb_pctl"] = np.nan; p["turn20"] = np.nan

    has_model3 = bool(args.model3 and os.path.exists(args.model3))
    if has_model3:
        ms3 = pd.read_parquet(args.model3).drop_duplicates(["day", "symbol"])
        p = p.merge(ms3, on=["day", "symbol"], how="left")
    has_model2 = bool(args.model2 and os.path.exists(args.model2))
    if has_model2:
        ms2 = pd.read_parquet(args.model2)
        p = p.merge(ms2, on=["day", "symbol"], how="left")
    has_model = bool(args.model and os.path.exists(args.model) and args.model_weight > 0)
    if has_model:
        ms = pd.read_parquet(args.model)
        p = p.merge(ms, on=["day", "symbol"], how="left")
    has_breadth = bool(args.breadth and os.path.exists(args.breadth))
    if has_breadth:
        sb = pd.read_parquet(args.breadth, columns=["day", "symbol", "hot_score"])
        p = p.merge(sb, on=["day", "symbol"], how="left")
    if args.chip and os.path.exists(args.chip):
        chip = pd.read_parquet(args.chip)
        p = p.merge(chip[["day", "symbol", "price_vs_main_cost", "price_vs_retail_sell",
                          "va_pos_120", "poc_dist_120"]], on=["day", "symbol"], how="left")

    # universe: whole A-share market minus ST and Beijing exchange
    before = len(p)
    if args.exclude_bj:
        p = p[~p.symbol.str.endswith(".BJ")]
    if args.st and os.path.exists(args.st):
        st = pd.read_parquet(args.st)
        st["day"] = st.time.astype(int).astype(str)
        st = st[st.is_st.astype(bool)][["day", "symbol"]].assign(_st=1)
        p = p.merge(st, on=["day", "symbol"], how="left")
        p = p[p._st.isna()].drop(columns=["_st"])
    p = p[p.amt20 >= args.min_amt]
    print(f"[universe] {before} -> {len(p)} rows after ST/BJ/liquidity", flush=True)
    blocks = {
        "rev_pos": [("rev1m", +1), ("rev5d", +1), ("hlpos20", +1), ("ma20bias", +1)],
        "liq": [("turn20", +1), ("amt20", +1), ("upvolratio20", +1)],
        "vol": [("dastd20", +1), ("bigdown20", +1)],
        "val": [("pb", +1), ("pb_pctl", +1)],
        # 2026H2: every chip item is negative -> cheaper vs the main force's
        # cost / lower in the value area is better
        "chip": [("price_vs_main_cost", -1), ("price_vs_retail_sell", -1),
                 ("va_pos_120", -1), ("poc_dist_120", -1)],
    }
    if has_breadth:
        # 2026H2: every per-stock breadth item turns negative -> cold is better
        blocks["breadth"] = [("hot_score", -1)]
    if has_model:
        blocks["model"] = [("m_score", +1)]
    if has_model2:
        blocks["model2"] = [("m2_score", +1)]
    if has_model3:
        blocks["dip"] = [("dip_score", +1)]
    out = []
    for d, g in p.groupby("day", sort=False):
        if d < args.start or len(g) < 200:
            continue
        r = pd.DataFrame({"symbol": g.symbol.values})
        r["day"] = d
        for c in ("pos500", "ma60", "ma120", "slope60", "close", "dist_ma120"):
            if c in g.columns:
                r[c] = g[c].values
        for bname, items in blocks.items():
            cols = []
            for c, sgn in items:
                if c not in g.columns or g[c].notna().sum() < 100:
                    continue
                r[f"{bname}_{c}"] = sgn * g[c].rank(pct=True).values
                cols.append(f"{bname}_{c}")
            if cols:
                r[bname] = r[cols].mean(axis=1)
        bcols = [b for b in blocks if b in r.columns]
        wts = {b: (args.model3_weight if b == "dip" else
                   args.model2_weight if b == "model2" else
                   args.model_weight if b == "model" else 1.0) for b in bcols}
        wsum = sum(wts.values())
        # missing blocks are neutral, not fatal (a NaN block used to blank the row)
        r["score"] = sum(r[b].fillna(0.5) * wts[b] for b in bcols) / wsum
        r = r.dropna(subset=["score"]).sort_values("score", ascending=False)
        if args.top > 0:
            r = r.head(args.top)
        r["rank"] = np.arange(len(r))
        out.append(r[["day", "symbol", "rank", "score", "pos500", "slope60",
                      "dist_ma120", "close"] + bcols]
                   if "dist_ma120" in r.columns else
                   r[["day", "symbol", "rank", "score", "pos500", "slope60"] + bcols])
    w = pd.concat(out, ignore_index=True)
    w.to_parquet(args.out, index=False)
    print(f"[score] days={w.day.nunique()} rows={len(w)} "
          f"blocks={[c for c in w.columns if c in blocks]} -> {args.out}")
    print(w.groupby("day").size().describe().round(1).to_string())


if __name__ == "__main__":
    main()
