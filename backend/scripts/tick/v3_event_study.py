#!/usr/bin/env python3
"""A-share limit-up event study (daily data, 2018-2026).

Event types:
    first_board   close at limit-up with no limit-up in the previous 5 sessions
    consecutive   close at limit-up and the previous session also closed at limit
    zha_ban       touched the limit intraday but closed below it
    break_board   previous session closed at limit, today did not

For each event we measure what is actually executable:
    next open -> next close, next close -> close, T+3 and T+5 from the next open
    plus a "can buy at the open" flag (open below the limit price)

Reported by event type, board, market regime and year, with costs.
"""
from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"


def board(sym):
    s = sym.split(".")[0]
    if s.startswith(("300", "301", "688", "689")):
        return "growth"
    if s.startswith(("4", "8", "92")):
        return "bj"
    return "main"


def limit_pct(sym):
    b = board(sym)
    if b == "growth":
        return 0.20
    if b == "bj":
        return 0.30
    return 0.10


def load(start="20180101", end="20261110"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "high", "low", "close",
                                        "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    return p.sort_values(["symbol", "day"], kind="mergesort")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20180101")
    ap.add_argument("--end", default="20261110")
    ap.add_argument("--out", default="/out/event_study.parquet")
    args = ap.parse_args()
    p = load(args.start, args.end)
    g = p.groupby("symbol", sort=False)
    p["prev_close"] = g["close"].shift(1)
    p["ret"] = p.close / p.prev_close - 1
    p["pct"] = p.symbol.map(limit_pct)
    p["lim"] = (p.prev_close * (1 + p.pct)).round(2)
    p["lim_dn"] = (p.prev_close * (1 - p.pct)).round(2)
    p["lu_close"] = p.close >= p.lim - 0.005
    p["lu_touch"] = p.high >= p.lim - 0.005
    p["ld_close"] = p.close <= p.lim_dn + 0.005
    p["lu_prev5"] = g["lu_close"].transform(
        lambda x: x.rolling(5, min_periods=1).sum().shift(1))
    p["lu_prev"] = g["lu_close"].shift(1)
    p["n_open"] = g["open"].shift(-1)
    p["n_close"] = g["close"].shift(-1)
    p["n_high"] = g["high"].shift(-1)
    p["n_low"] = g["low"].shift(-1)
    p["n3_close"] = g["close"].shift(-3)
    p["n5_close"] = g["close"].shift(-5)
    p["n_lim"] = (p.close * (1 + p.pct)).round(2)
    p["can_buy_open"] = p.n_open < p.n_lim - 0.005

    p["ev_first"] = p.lu_close & (p.lu_prev5 == 0)
    p["ev_cons"] = p.lu_close & (p.lu_prev == 1)
    p["ev_zha"] = p.lu_touch & (~p.lu_close)
    p["ev_break"] = (p.lu_prev == 1) & (~p.lu_close)

    p["r_oc"] = p.n_close / p.n_open - 1
    p["r_cc"] = p.n_close / p.close - 1
    p["r_o3"] = p.n3_close / p.n_open - 1
    p["r_o5"] = p.n5_close / p.n_open - 1
    p["mfe"] = p.n_high / p.n_open - 1
    p["mae"] = p.n_low / p.n_open - 1
    p["board_kind"] = p.symbol.map(board)

    keep = ["day", "symbol", "board_kind", "close", "ret", "lu_close", "lu_touch",
            "lu_prev", "ev_first", "ev_cons", "ev_zha", "ev_break",
            "can_buy_open", "r_oc", "r_cc", "r_o3", "r_o5", "mfe", "mae"]
    q = p[keep].copy()
    q.to_parquet(args.out, index=False)
    print(f"[out] rows={len(q)} -> {args.out}")

    cost = 0.0025  # round-trip spread + fees for a same-day open->close trade
    print("\n[event study] next open -> next close, net of 0.25% cost")
    print(f"{'event':12s} {'n':>8s} {'buyable':>8s} {'net_oc':>8s} {'win':>6s} "
          f"{'mae':>7s} {'r_cc':>8s} {'r_o3':>8s} {'r_o5':>8s}")
    for ev in ("ev_first", "ev_cons", "ev_zha", "ev_break"):
        x = q[q[ev]]
        if not len(x):
            continue
        print(f"{ev:12s} {len(x):8d} {x.can_buy_open.mean():8.1%} "
              f"{x.r_oc.mean()-cost:+8.2%} {(x.r_oc>cost).mean():6.1%} "
              f"{x.mae.mean():+7.2%} {x.r_cc.mean()-cost:+8.2%} "
              f"{x.r_o3.mean()-cost:+8.2%} {x.r_o5.mean()-cost:+8.2%}")

    print("\n[first board by year] buyable subset, r_oc net")
    fb = q[q.ev_first & q.can_buy_open]
    t = fb.groupby(fb.day.str[:4]).agg(n=("r_oc", "size"), ret=("r_oc", "mean"),
                                       win=("r_oc", lambda x: (x > cost).mean()),
                                       mae=("mae", "mean"))
    print((t.assign(ret=t.ret - cost)).round(4).to_string())

    print("\n[first board by board type]")
    t2 = fb.groupby("board_kind").agg(n=("r_oc", "size"), ret=("r_oc", "mean"),
                                      win=("r_oc", lambda x: (x > cost).mean()),
                                      mae=("mae", "mean"))
    print((t2.assign(ret=t2.ret - cost)).round(4).to_string())


if __name__ == "__main__":
    main()
