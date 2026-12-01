#!/usr/bin/env python3
"""Return decomposition for the fixed candidate-B event.

No parameter changes. The same confirmation event is split into:
    seg1  entry (t+3s)  -> same-day close (15:00)
    seg2  close         -> next-day 09:31
    seg3  09:31         -> exit (09:45 or 11:30)
and each leg is compared with the market proxy over the same clock window.

Market proxy L(d,t) = cross-sectional mean of mid(t)/prev_close over the
extracted universe. The level at the signal time is linearly interpolated
between the two surrounding clock points; entry times are spread over the
grid, so the interpolation error averages out in the means but adds per-trade
noise. Sector excess is NOT computed: there is no PIT sector membership in
this build.
"""
from __future__ import annotations

import argparse
import glob

import numpy as np
import pandas as pd

TIMES = ["0931", "0945", "1000", "1030", "1100", "1130", "1330", "1400", "1450", "1500"]
SEC = {"0931": 9 * 3600 + 31 * 60, "0945": 9 * 3600 + 45 * 60, "1000": 10 * 3600,
       "1030": 10 * 3600 + 30 * 60, "1100": 11 * 3600, "1130": 11 * 3600 + 30 * 60,
       "1330": 13 * 3600 + 30 * 60, "1400": 14 * 3600, "1450": 14 * 3600 + 50 * 60,
       "1500": 15 * 3600}
SPLIT = "20250101"


def load(out):
    sig = pd.concat([pd.read_parquet(f) for f in
                     sorted(glob.glob(f"{out}/signals/date=*.parquet"))], ignore_index=True)
    px = pd.concat([pd.read_parquet(f) for f in
                    sorted(glob.glob(f"{out}/prices/date=*.parquet"))], ignore_index=True)
    return sig, px


def market_levels(px):
    """day -> DataFrame(time -> cross-sectional mean of mid/prev_close)."""
    out = {}
    g = px.groupby("day", sort=False)
    for d, x in g:
        rel = {t: float((x[f"{t}_mid"] / x.prev_close).mean()) for t in TIMES}
        out[d] = rel
    return out


def interp_level(levels, day, sec):
    """Market level at an arbitrary time, linear between clock points."""
    lv = levels.get(day)
    if lv is None:
        return np.nan
    pts = [(SEC[t], lv[t]) for t in TIMES if np.isfinite(lv[t])]
    if not pts:
        return np.nan
    xs = np.array([p[0] for p in pts]); ys = np.array([p[1] for p in pts])
    if sec <= xs[0]:
        return float(ys[0])
    if sec >= xs[-1]:
        return float(ys[-1])
    return float(np.interp(sec, xs, ys))


def sell_px(row, qty, t):
    done = 0.0; cost = 0.0
    for i in range(1, 6):
        p = row[f"{t}_bp{i}"]; v = row[f"{t}_bv{i}"]
        if not np.isfinite(p) or p <= 0 or not np.isfinite(v) or v <= 0:
            continue
        take = min(v, qty - done)
        if take <= 0:
            break
        done += take; cost += take * p
    if done <= 0:
        return np.nan
    rest = qty - done
    if rest > 1e-9:
        mid = row.get(f"{t}_mid")
        if not np.isfinite(mid):
            return np.nan
        cost += rest * mid
        done = qty
    return cost / done


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/out/routeb_v1")
    ap.add_argument("--exit", default="0945")
    args = ap.parse_args()
    sig, px = load(args.out)
    sig = sig[sig.buy1_ok.astype(bool)].copy()
    sig = sig.sort_values(["day", "bucket", "symbol"]).drop_duplicates(
        ["day", "symbol"], keep="first").reset_index(drop=True)

    levels = market_levels(px)
    px_idx = px.set_index(["day", "symbol"]).sort_index()
    # next trading day within the extracted set
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    have = set(px.day.unique())
    nxt = {}
    for d in sorted(have):
        try:
            i = cal.index(d)
        except ValueError:
            continue
        if i + 1 < len(cal) and cal[i + 1] in have:
            nxt[d] = cal[i + 1]

    rows = []
    for _, r in sig.iterrows():
        d = r.day
        if d not in nxt:
            continue
        d1 = nxt[d]
        key0 = (d, r.symbol); key1 = (d1, r.symbol)
        if key0 not in px_idx.index or key1 not in px_idx.index:
            continue
        p0 = px_idx.loc[key0]; p1 = px_idx.loc[key1]
        if isinstance(p0, pd.DataFrame): p0 = p0.iloc[-1]
        if isinstance(p1, pd.DataFrame): p1 = p1.iloc[-1]
        entry = r.buy1_px
        qty = r.buy1_qty
        if not np.isfinite(entry) or entry <= 0 or not np.isfinite(qty) or qty <= 0:
            continue
        close = p0["1500_mid"]; open1 = p1["0931_mid"]
        exitp = sell_px(p1, qty, args.exit)
        if not (np.isfinite(close) and np.isfinite(open1) and np.isfinite(exitp)):
            continue
        t0 = interp_level(levels, d, float(r.sec))
        mclose = interp_level(levels, d, SEC["1500"])
        mopen1 = interp_level(levels, d1, SEC["0931"])
        mexit = interp_level(levels, d1, SEC[args.exit])
        seg1 = close / entry - 1
        seg2 = open1 / close - 1
        seg3 = exitp / open1 - 1
        # mid-to-mid legs: same decomposition without paying the spread
        emid = float(r.mid)
        seg1m = close / emid - 1 if np.isfinite(emid) and emid > 0 else np.nan
        exitm = float(p1[f"{args.exit}_mid"])
        totalm = exitm / emid - 1 if np.isfinite(emid) and np.isfinite(exitm) else np.nan
        # Market legs, each measured over the same window as the stock leg.
        # L(d,t) = mean(mid_t / prev_close_d): every level on day d shares the
        # same denominator, so ratios of levels are same-window returns.
        # L(d+1,0931) is already relative to close_d, i.e. the overnight gap.
        m1 = mclose / t0 - 1
        m2 = mopen1 - 1
        m3 = mexit / mopen1 - 1
        # MAE / MFE from the clock grid between entry and exit
        path = []
        for t in TIMES:
            if SEC[t] >= r["sec"]:
                path.append(p0[f"{t}_mid"] / entry - 1)
        path.append(open1 / entry - 1)
        path = [x for x in path if np.isfinite(x)]
        rows.append({
            "day": d, "symbol": r.symbol, "seg1": seg1, "seg2": seg2, "seg3": seg3,
            "total": exitp / entry - 1,
            "x1": seg1 - m1, "x2": seg2 - m2, "x3": seg3 - m3,
            "mkt_total": (1 + m1) * (1 + m2) * (1 + m3) - 1,
            "xt": (exitp / entry - 1) - ((1 + m1) * (1 + m2) * (1 + m3) - 1),
            "seg1m": seg1m, "totalm": totalm,
            "x1m": seg1m - m1,
            "xtm": totalm - ((1 + m1) * (1 + m2) * (1 + m3) - 1) if np.isfinite(totalm) else np.nan,
            "mae": min(path) if path else np.nan,
            "mfe": max(path) if path else np.nan,
        })
    df = pd.DataFrame(rows)
    df["y"] = df.day.str[:4]
    df.to_parquet(f"{args.out}/decomp_{args.exit}.parquet", index=False)
    print(f"[n] {len(df)} signals  exit={args.exit}")
    hdr = ("  {k:16s} {a:>9s} {b:>9s} {c:>9s} {d:>9s} {e:>9s}")
    print(hdr.format(k="segment", a="stock", b="market", c="excess",
                     d="hit", e="t"))
    for name, a, b in (("seg1 entry->close", "seg1", "x1"),
                       ("seg2 close->open", "seg2", "x2"),
                       ("seg3 open->exit", "seg3", "x3"),
                       ("total", "total", "xt")):
        for y in ["2023", "2024", "2025", "ALL"]:
            g = df if y == "ALL" else df[df.y == y]
            if len(g) < 20:
                continue
            ex = g[b]
            t = ex.mean() / (ex.std(ddof=1) / np.sqrt(len(ex)))
            print(hdr.format(k=f"{name} {y}", a=f"{g[a].mean():+.2%}",
                             b=f"{g[a].mean() - ex.mean():+.2%}",
                             c=f"{ex.mean():+.2%}", d=f"{(ex>0).mean():.0%}",
                             e=f"{t:+.1f}"))
    print(f"\n[mid-to-mid, spread excluded]")
    for name, a, b in (("seg1 entry->close", "seg1m", "x1m"), ("total", "totalm", "xtm")):
        for y in ["2023", "2024", "2025", "ALL"]:
            g = df if y == "ALL" else df[df.y == y]
            ex = g[b].dropna()
            if len(ex) < 20:
                continue
            t = ex.mean() / (ex.std(ddof=1) / np.sqrt(len(ex)))
            st = g[a].dropna()
            print(f"  {name+' '+y:22s} stock={st.mean():+.2%} excess={ex.mean():+.2%} "
                  f"hit={(ex>0).mean():.0%} t={t:+.1f} n={len(ex)}")

    print(f"\n[mae] mean={df.mae.mean():+.2%}  p05={df.mae.quantile(.05):+.2%}")
    print(f"[mfe] mean={df.mfe.mean():+.2%}  p95={df.mfe.quantile(.95):+.2%}")


if __name__ == "__main__":
    main()
