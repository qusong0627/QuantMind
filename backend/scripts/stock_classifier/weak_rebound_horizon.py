#!/usr/bin/env python3
"""Do weak/oversold stocks need several days before a >=5% rebound?

Descriptive horizon study on daily bars (no model, no L2 needed):
- weak day d: RSI12 < 30, or close < BOLL lower(20,2), or 5-day return < -8%,
  or 3+ consecutive down days (all known at d close);
- entry: next day open;
- forward window h = 1/3/5/10 trading days from entry:
    P(max high >= +5%), mean max high, mean close return, median worst low.
- split by market regime: CSI1000 trailing 5-day return at d close
  (<-2% weak market, >+2% strong market, else neutral).

Period 2026-06-01..2026-10-22, all A-share stocks with price>=2, non-ST,
listed>=15 days, amount>0.
"""
from __future__ import annotations

import importlib.util
import json
import os

import numpy as np
import pandas as pd

spec = importlib.util.spec_from_file_location(
    "tech", "/app/backend/scripts/stock_classifier/l2_technical_feature_study.py")
tech = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tech)
m = tech.m

OUT = "/tmp/weak_rebound_horizon.json"
DAILY = f"{m.BASE}/1_kline_data/daily_unadjusted"
IDX = f"{m.BASE}/1_kline_data/index_daily"
EPS = 1e-9
START, END = "20260601", "20261022"
HORIZONS = (1, 3, 5, 10)


def build_panel(cal, inst):
    days = [d for d in cal if "20260101" <= d <= END]
    frames = []
    for d in days:
        p = f"{DAILY}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "open", "high", "low",
                                         "close", "volume", "amount"])
        df["day"] = d
        frames.append(df)
    panel = pd.concat(frames, ignore_index=True)
    panel = panel.sort_values(["symbol", "day"], kind="mergesort")
    g = panel.groupby("symbol", sort=False)

    ma20 = g["close"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    std20 = g["close"].transform(lambda s: s.rolling(20, min_periods=20).std())
    panel["boll_lower"] = ma20 - 2 * std20
    panel["ret5"] = g["close"].pct_change(5)

    delta = g["close"].diff()
    up = delta.clip(lower=0)
    dn = (-delta).clip(lower=0)
    au = up.groupby(panel.symbol, sort=False).transform(
        lambda s: s.rolling(12, min_periods=12).mean())
    ad = dn.groupby(panel.symbol, sort=False).transform(
        lambda s: s.rolling(12, min_periods=12).mean())
    panel["rsi12"] = 100 - 100 / (1 + au / (ad + EPS))

    down = (panel.close < g["close"].shift(1)).astype(int)

    def consec(s):
        out, c = [], 0
        for v in s:
            c = c + 1 if v else 0
            out.append(c)
        return pd.Series(out, index=s.index)

    panel["consec_down"] = down.groupby(panel.symbol, sort=False).transform(consec)

    entry = g["open"].shift(-1)
    panel["entry"] = entry
    for h in HORIZONS:
        fmax = pd.concat([g["high"].shift(-k) for k in range(1, h + 1)],
                         axis=1).max(axis=1)
        fmin = pd.concat([g["low"].shift(-k) for k in range(1, h + 1)],
                         axis=1).min(axis=1)
        fclose = g["close"].shift(-h)
        panel[f"max{h}"] = fmax / entry - 1
        panel[f"min{h}"] = fmin / entry - 1
        panel[f"close{h}"] = fclose / entry - 1

    # market regime: CSI1000 trailing 5-day return at d close
    rows = []
    for d in days:
        p = f"{IDX}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "close"])
        x = df[df.symbol == "000852.SH"]
        if len(x):
            rows.append((d, float(x.close.iloc[0])))
    idx = pd.Series(dict(rows)).sort_index()
    idx_ret5 = idx.pct_change(5)
    panel["idx_ret5"] = panel.day.map(idx_ret5)

    panel["industry"] = panel.symbol.map(inst["rs_hyname"])
    panel["is_st"] = panel.symbol.map(inst["IsSTGP"]).astype(str).eq("1")
    start = panel.symbol.map(inst["J_start"])
    panel["days_listed"] = (pd.to_datetime(panel.day, format="%Y%m%d") -
                            pd.to_datetime(start, format="%Y%m%d",
                                           errors="coerce")).dt.days
    return panel


def summarize(sub: pd.DataFrame, label: str) -> dict:
    out = {"label": label, "n": int(len(sub)),
           "days": int(sub.day.nunique()),
           "stocks": int(sub.symbol.nunique())}
    for h in HORIZONS:
        out[f"h{h}"] = {
            "p_max_5": float((sub[f"max{h}"] >= 0.05).mean()),
            "mean_max": float(sub[f"max{h}"].mean()),
            "mean_close": float(sub[f"close{h}"].mean()),
            "median_min": float(sub[f"min{h}"].median()),
        }
    return out


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    print("[panel] ...", flush=True)
    panel = build_panel(cal, inst)
    print(f"[panel] rows={len(panel):,}", flush=True)

    df = panel[(panel.day >= START) & (panel.day <= END)].copy()
    df = df[(df.close >= 2) & (df.amount > 0) & (~df.is_st) &
            (df.days_listed.fillna(0) >= 15) & (df.entry > 0)]
    df = df.dropna(subset=[f"max{h}" for h in HORIZONS] +
                   [f"close{h}" for h in HORIZONS] + ["rsi12", "ret5"])
    df["weak"] = ((df.rsi12 < 30) | (df.close < df.boll_lower) |
                  (df.ret5 < -0.08) | (df.consec_down >= 3))
    df["strong"] = ((df.rsi12 > 70) | (df.ret5 > 0.08))
    df["mkt"] = np.where(df.idx_ret5 < -0.02, "market_down",
                         np.where(df.idx_ret5 > 0.02, "market_up", "market_flat"))
    print(f"[sample] rows={len(df):,} days={df.day.nunique()} "
          f"weak_share={df.weak.mean():.1%} strong_share={df.strong.mean():.1%}")

    result = {"start": START, "end": END, "horizons": list(HORIZONS),
              "groups": []}
    groups = [
        ("all", df),
        ("weak_all", df[df.weak]),
        ("weak_market_down", df[df.weak & (df.mkt == "market_down")]),
        ("weak_market_up", df[df.weak & (df.mkt == "market_up")]),
        ("strong_all", df[df.strong]),
        ("strong_market_down", df[df.strong & (df.mkt == "market_down")]),
    ]
    for label, sub in groups:
        s = summarize(sub, label)
        result["groups"].append(s)
        print(f"\n[{label}] n={s['n']:,} days={s['days']} stocks={s['stocks']}")
        for h in HORIZONS:
            x = s[f"h{h}"]
            print(f"  h={h:2d}: P(max>=5%)={x['p_max_5']:.1%} "
                  f"mean_max={x['mean_max']:+.2%} "
                  f"mean_close={x['mean_close']:+.2%} "
                  f"median_worst={x['median_min']:+.2%}")

    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"\n[saved] {OUT}")


if __name__ == "__main__":
    main()
