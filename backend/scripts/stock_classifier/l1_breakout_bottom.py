#!/usr/bin/env python3
"""500-bar daily context + breakout/bottom/top swing strategy (daily baseline).

Stage 1 (this script): use 500 daily bars to define context, then test whether
breakout/bottom entries and top/trailing exits have swing edge. Tick-time
confirmation will be added only if the daily rules show positive expectancy.

Context at day d close (all from prior/current daily bars, causal):
- prior 20/60/500-day high/low (excluding d);
- MA20/60/500, ATR14, RSI14, 20-day volume mean, Bollinger width;
- position in the 500-day range.

Entries (signal at d close -> buy d+1 open):
- breakout: close > prior 20d high, close > MA60, volume > 1.5x 20d avg,
  500d range position > 0.7;
- bottom: close within 5% of prior 500d low, RSI14 < 35, close > open
  (reversal bar), volume > 1.2x 20d avg.
No entry in the middle of the range / low-volatility chop.

Exits (at close -> sell next open):
- close within 3% of prior 500d high, or RSI14 > 75, or close < MA20,
  or trailing stop 8% from the post-entry peak, or max hold 20 days.

Portfolio: 20 x 5%, 0.2% round-trip cost, daily open execution.
Test 2022-01..2026-11; compare breakout-only, bottom-only, both.
"""
from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd

OUT = "/tmp/l1_breakout_bottom.json"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
START, END = "20220101", "20261106"
N_POS = 20
POS_PCT = 0.05
COST = 0.002
STOP_TRAIL = 0.08
MAX_HOLD = 20


def load_daily(cal):
    frames = []
    for d in cal:
        if not ("20180101" <= d <= END):
            continue
        p = f"{DAILY}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "open", "high", "low",
                                         "close", "volume", "amount"])
        df["day"] = d
        frames.append(df)
    df = pd.concat(frames, ignore_index=True)
    return df.sort_values(["symbol", "day"], kind="mergesort")


def add_context(df):
    g = df.groupby("symbol", sort=False)
    for n in (20, 60, 500):
        df[f"high{n}_prev"] = g["high"].transform(
            lambda s, n=n: s.shift(1).rolling(n, min_periods=n).max())
        df[f"low{n}_prev"] = g["low"].transform(
            lambda s, n=n: s.shift(1).rolling(n, min_periods=n).min())
    for n in (20, 60, 500):
        df[f"ma{n}"] = g["close"].transform(
            lambda s, n=n: s.rolling(n, min_periods=n).mean())
    df["vol_ma20"] = g["volume"].transform(
        lambda s: s.rolling(20, min_periods=20).mean())
    delta = g["close"].diff()
    up = delta.clip(lower=0)
    dn = (-delta).clip(lower=0)
    au = up.groupby(df.symbol, sort=False).transform(
        lambda s: s.rolling(14, min_periods=14).mean())
    ad = dn.groupby(df.symbol, sort=False).transform(
        lambda s: s.rolling(14, min_periods=14).mean())
    df["rsi14"] = 100 - 100 / (1 + au / (ad + 1e-9))
    prev_close = g["close"].shift(1)
    tr = pd.concat([df.high - df.low, (df.high - prev_close).abs(),
                    (df.low - prev_close).abs()], axis=1).max(axis=1)
    df["atr14"] = tr.groupby(df.symbol, sort=False).transform(
        lambda s: s.rolling(14, min_periods=14).mean())
    ma20 = df["ma20"]
    std20 = g["close"].transform(lambda s: s.rolling(20, min_periods=20).std())
    df["bb_width"] = 4 * std20 / (ma20 + 1e-9)
    df["range_pos500"] = ((df.close - df.low500_prev) /
                          (df.high500_prev - df.low500_prev + 1e-9))
    df["close_prev"] = prev_close
    return df


def run(df, mode, cal, inst):
    # pivot arrays
    syms = sorted(df.symbol.unique())
    si = {s: i for i, s in enumerate(syms)}
    dates = sorted(df.day.unique())
    di = {d: i for i, d in enumerate(dates)}
    n, m = len(dates), len(syms)
    arrs = {c: np.full((n, m), np.nan) for c in
            ("open", "close", "high20_prev", "high500_prev", "low500_prev",
             "ma20", "ma60", "vol_ma20", "volume", "rsi14", "bb_width",
             "range_pos500")}
    for d, g in df.groupby("day", sort=False):
        i = di[d]
        idx = g.symbol.map(si).to_numpy()
        for c in arrs:
            arrs[c][i, idx] = g[c].to_numpy()
    eq_rows = []
    trades = []
    cash = 1_000_000.0
    pos = {}
    pending_sell = []
    pending_buy = []
    peak = {}
    for i in range(n - 1):
        d = dates[i]
        # execute at open i
        for s in pending_sell:
            if s in pos:
                px = arrs["open"][i, s]
                if np.isfinite(px) and px > 0:
                    p = pos.pop(s)
                    cash += p["qty"] * px * (1 - COST / 2)
                    trades.append({"entry": p["entry"], "exit": px,
                                   "ret": px / p["entry"] - 1 - COST,
                                   "hold": i - p["entry_i"]})
        buys = pending_buy
        pending_buy = []
        for s in buys:
            if s in pos or len(pos) >= N_POS:
                continue
            px = arrs["open"][i, s]
            if not np.isfinite(px) or px <= 0:
                continue
            budget = min(cash, 1_000_000.0 * POS_PCT)
            if budget < 10_000:
                continue
            qty = budget / px
            cash -= qty * px * (1 + COST / 2)
            pos[s] = {"qty": qty, "entry": px, "entry_i": i}
            peak[s] = px
        pending_sell = []
        # mark and exits at close i
        mv = 0.0
        for s, p in list(pos.items()):
            px = arrs["close"][i, s]
            if not np.isfinite(px):
                continue
            peak[s] = max(peak.get(s, px), px)
            mv += p["qty"] * px
            ret = px / p["entry"] - 1
            held = i - p["entry_i"]
            hi500 = arrs["high500_prev"][i, s]
            near_top = np.isfinite(hi500) and px >= hi500 * 0.97
            rsi = arrs["rsi14"][i, s]
            ma20 = arrs["ma20"][i, s]
            weak = np.isfinite(ma20) and px < ma20
            trail = peak[s] > 0 and px / peak[s] - 1 <= -STOP_TRAIL
            if (near_top or (np.isfinite(rsi) and rsi > 75) or weak or
                    trail or held >= MAX_HOLD):
                pending_sell.append(s)
        eq_rows.append((d, cash + mv))
        # entries for next open
        cand = []
        for j in range(m):
            if j in pos:
                continue
            close = arrs["close"][i, j]
            h20 = arrs["high20_prev"][i, j]
            h500 = arrs["high500_prev"][i, j]
            l500 = arrs["low500_prev"][i, j]
            ma60 = arrs["ma60"][i, j]
            vol = arrs["volume"][i, j]
            vma = arrs["vol_ma20"][i, j]
            rsi = arrs["rsi14"][i, j]
            rp = arrs["range_pos500"][i, j]
            opn = arrs["open"][i, j]
            if not all(np.isfinite(x) for x in (close, h20, h500, l500, ma60,
                                                vol, vma, rsi, rp, opn)):
                continue
            breakout = (close > h20 and close > ma60 and vol > 1.5 * vma and
                        rp > 0.7)
            bottom = (close <= l500 * 1.05 and rsi < 35 and close > opn and
                      vol > 1.2 * vma)
            if (mode == "breakout" and breakout) or \
               (mode == "bottom" and bottom) or \
               (mode == "both" and (breakout or bottom)):
                cand.append(j)
        pending_buy = cand[:max(0, N_POS - len(pos) + len(pending_sell))]
    mv = sum(p["qty"] * arrs["close"][n - 1, s] for s, p in pos.items()
             if np.isfinite(arrs["close"][n - 1, s]))
    eq_rows.append((dates[n - 1], cash + mv))
    return pd.DataFrame(eq_rows, columns=["day", "equity"]), pd.DataFrame(trades)


def main():
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    inst = pd.read_parquet(
        "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet",
        columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]).set_index("Symbol")
    print("[load] daily ...", flush=True)
    df = load_daily(cal)
    print(f"[load] rows={len(df):,}", flush=True)
    print("[context] rolling 500d ...", flush=True)
    df = add_context(df)
    df = df[(df.day >= START) & (df.day <= END)].copy()
    print(f"[test rows] {len(df):,}", flush=True)

    result = {}
    for mode in ("breakout", "bottom", "both"):
        print(f"\n=== {mode} ===", flush=True)
        eq, tr = run(df, mode, cal, inst)
        eq = eq.copy()
        eq["month"] = eq.day.str[:6]
        monthly = eq.groupby("month").equity.apply(
            lambda s: s.iloc[-1] / s.iloc[0] - 1).to_dict()
        total = eq.equity.iloc[-1] / 1_000_000 - 1
        dd = float((eq.equity / eq.equity.cummax() - 1).min())
        print(f"total={total:+.2%} dd={dd:.2%} trades={len(tr)} "
              f"win={(tr.ret>0).mean() if len(tr) else 0:.0%} "
              f"hold={tr.hold.mean() if len(tr) else 0:.1f}", flush=True)
        result[mode] = {"total": float(total), "dd": dd,
                        "trades": int(len(tr)),
                        "win": float((tr.ret > 0).mean()) if len(tr) else None,
                        "hold": float(tr.hold.mean()) if len(tr) else None,
                        "monthly": {k: float(v) for k, v in monthly.items()},
                        "yearly": {y: float(np.prod([1 + v for k, v in monthly.items()
                                                     if k.startswith(y)]) - 1)
                                   for y in ("2022", "2023", "2024", "2025", "2026")}}
    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
