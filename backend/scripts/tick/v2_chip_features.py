#!/usr/bin/env python3
"""Chip structure: main/retail net-position cost, POC and 70% value area.

Definitions follow the user's terminal panel:
  main  = XL + L active-trade notional,  retail = M + S
  net-position cost = cumulative daily net, sells do not lower the remaining
  cost, a sign flip reopens at that day's VWAP (starting from zero)
  value area = 70% of the window's turnover around the POC, with each day's
  amount spread uniformly over its low-high range on a 24-bin grid
  retail sell price = |net| weighted VWAP of retail net-sell days

Labels are forward close-to-close returns and their market excess.
Development = 2026 H1, holdout = 2026 H2.
"""
from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
BINS = 24
WINDOWS = (60, 120)


def load_daily(start="20250301", end="20261110"):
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
    g = p.groupby("symbol", sort=False)
    for k in (1, 3, 5):
        p[f"fwd{k}"] = g["close"].shift(-k) / p["close"] - 1
    mk = p.groupby("day")[[f"fwd{k}" for k in (1, 3, 5)]].mean()
    for k in (1, 3, 5):
        p[f"xfwd{k}"] = p[f"fwd{k}"] - p.day.map(mk[f"fwd{k}"])
    return p


def load_flows(game_dir):
    frames = []
    for f in sorted(glob.glob(f"{game_dir}/date=*.parquet")):
        d = os.path.basename(f)[5:13]
        x = pd.read_parquet(f)
        agg = x.groupby("symbol", sort=False).agg(
            xl_b=("xl_b", "sum"), xl_s=("xl_s", "sum"),
            l_b=("l_b", "sum"), l_s=("l_s", "sum"),
            m_b=("m_b", "sum"), m_s=("m_s", "sum"),
            s_b=("s_b", "sum"), s_s=("s_s", "sum"),
            total_buy=("total_buy", "sum"), total_sell=("total_sell", "sum")).reset_index()
        agg["day"] = d
        frames.append(agg)
    return pd.concat(frames, ignore_index=True)


def net_position_cost(qty_series, px_series):
    """Cumulative net cost with the panel's rule; returns array of costs."""
    qty = 0.0
    cost = np.nan
    out = np.full(len(qty_series), np.nan)
    for i, (q, px) in enumerate(zip(qty_series, px_series, strict=True)):
        if not np.isfinite(q) or not np.isfinite(px) or px <= 0:
            out[i] = cost if qty != 0 else np.nan
            continue
        if qty == 0 or (qty > 0) == (q > 0):
            new_qty = qty + q
            if qty == 0:
                cost = px
            else:
                cost = (cost * abs(qty) + px * abs(q)) / abs(new_qty) if new_qty != 0 else cost
            qty = new_qty
        else:
            new_qty = qty + q
            if (new_qty > 0) != (qty > 0) and new_qty != 0:
                cost = px  # sign flip: reopen at today's VWAP
            qty = new_qty
        if abs(qty) < 1e-9:
            qty = 0.0
        out[i] = cost if qty != 0 else np.nan
    return out


def value_area(low, high, amount, window):
    """POC / 70% area over the trailing window ending at the last row."""
    lo, hi = float(np.nanmin(low)), float(np.nanmax(high))
    if not np.isfinite(lo) or not np.isfinite(hi) or hi <= lo:
        return np.nan, np.nan, np.nan
    edges = np.linspace(lo, hi, BINS + 1)
    left = np.maximum(edges[None, :-1], low[:, None])
    right = np.minimum(edges[None, 1:], high[:, None])
    width = np.clip(right - left, 0.0, None)
    span = np.maximum(high - low, 1e-9)[:, None]
    hist = (amount[:, None] * width / span).sum(axis=0)
    if hist.sum() <= 0:
        return np.nan, np.nan, np.nan
    poc_i = int(np.argmax(hist))
    centers = (edges[:-1] + edges[1:]) / 2
    # grow around POC until 70% of turnover
    target = 0.70 * hist.sum()
    lo_i = hi_i = poc_i
    acc = hist[poc_i]
    while acc < target and (lo_i > 0 or hi_i < BINS - 1):
        left_v = hist[lo_i - 1] if lo_i > 0 else -1
        right_v = hist[hi_i + 1] if hi_i < BINS - 1 else -1
        if right_v >= left_v:
            hi_i += 1; acc += right_v
        else:
            lo_i -= 1; acc += left_v
    return centers[poc_i], edges[lo_i], edges[hi_i + 1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--game", default="/out/game_2026_full")
    ap.add_argument("--out", default="/out/panel_2026/chip_features.parquet")
    ap.add_argument("--start", default="20260101")
    ap.add_argument("--end", default="20261110")
    args = ap.parse_args()

    d = load_daily()
    fl = load_flows(args.game)
    m = d.merge(fl, on=["symbol", "day"], how="inner")
    m["vwap"] = m.amount * 1e4 / m.volume.replace(0, np.nan)
    m["main_net"] = (m.xl_b + m.l_b) - (m.xl_s + m.l_s)
    m["retail_net"] = (m.m_b + m.s_b) - (m.m_s + m.s_s)
    m["main_qty"] = m.main_net / m.vwap
    m = m.sort_values(["symbol", "day"], kind="mergesort")
    print(f"[data] rows={len(m)} symbols={m.symbol.nunique()} days={m.day.nunique()}", flush=True)

    rows = []
    for sym, g in m.groupby("symbol", sort=False):
        g = g.reset_index(drop=True)
        n = len(g)
        if n < 70:
            continue
        close = g.close.to_numpy(float)
        low = g.low.to_numpy(float); high = g.high.to_numpy(float)
        amt = g.amount.to_numpy(float)
        qty = g.main_qty.to_numpy(float); vwap = g.vwap.to_numpy(float)
        rnet = g.retail_net.to_numpy(float)
        days = g.day.to_numpy()
        cost = net_position_cost(qty, vwap)
        for t in range(60, n):
            row = {"symbol": sym, "day": days[t], "close": close[t]}
            row["price_vs_main_cost"] = close[t] / cost[t] - 1 if np.isfinite(cost[t]) else np.nan
            # retail sell price over 60 days
            sl = slice(max(0, t - 60), t + 1)
            rn = rnet[sl]; vw = vwap[sl]
            sell_mask = rn < 0
            row["price_vs_retail_sell"] = (close[t] / (np.abs(rn[sell_mask] * vw[sell_mask]).sum()
                                                       / np.abs(rn[sell_mask]).sum()) - 1
                                           if sell_mask.any() and np.abs(rn[sell_mask]).sum() > 0 else np.nan)
            for w in WINDOWS:
                s = slice(max(0, t - w + 1), t + 1)
                poc, vlo, vhi = value_area(low[s], high[s], amt[s], w)
                row[f"poc_dist_{w}"] = close[t] / poc - 1 if np.isfinite(poc) else np.nan
                row[f"va_pos_{w}"] = ((close[t] - vlo) / (vhi - vlo)
                                      if np.isfinite(vlo) and vhi > vlo else np.nan)
                row[f"va_width_{w}"] = (vhi - vlo) / close[t] if np.isfinite(vlo) and vhi > vlo else np.nan
            row["dd_high_60"] = close[t] / np.nanmax(high[max(0, t - 59):t + 1]) - 1
            row["fwd1"] = g.fwd1.iloc[t]; row["fwd3"] = g.fwd3.iloc[t]; row["fwd5"] = g.fwd5.iloc[t]
            row["xfwd1"] = g.xfwd1.iloc[t]; row["xfwd3"] = g.xfwd3.iloc[t]; row["xfwd5"] = g.xfwd5.iloc[t]
            rows.append(row)
    out = pd.DataFrame(rows)
    out = out[out.day.between(args.start, args.end)]
    out.to_parquet(args.out, index=False)
    print(f"[chip] rows={len(out)} symbols={out.symbol.nunique()} days={out.day.nunique()}", flush=True)

    feats = [c for c in out.columns if c.startswith(("price_vs_", "poc_dist", "va_pos",
                                                     "va_width", "dd_high"))]
    print("\n[rank IC] dev=2026H1 / oos=2026H2")
    dev = out[out.day < "20260701"]; oos = out[out.day >= "20260701"]
    for f in feats:
        cells = []
        for lab in ("xfwd1", "xfwd3", "xfwd5"):
            a = dev[[f, lab, "day"]].dropna()
            b = oos[[f, lab, "day"]].dropna()
            def ic(x):
                if len(x) < 1000:
                    return np.nan, np.nan
                s = x.groupby("day").apply(lambda g: g[f].rank().corr(g[lab].rank()))
                return s.mean(), s.mean() / (s.std(ddof=1) / np.sqrt(len(s)))
            ica, _ = ic(a); icb, tb = ic(b)
            cells.append(f"{ica:+.3f}/{icb:+.3f}({tb:+.1f})")
        print(f"  {f:22s} " + " ".join(f"{c:>20s}" for c in cells))


if __name__ == "__main__":
    main()
