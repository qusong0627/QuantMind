#!/usr/bin/env python3
"""Frozen future-limit-up model: immediate vs MA5-pullback replay.

Model/features are frozen after the PURGED train<=2024-12-24 / test>=2025-01-02
split. 2025-2026 is explicitly exploration, not final acceptance.

Candidates: top20 per day by P(limit-up touch within next 3 days), universe =
not limit-up today.

Two pre-registered entries, same candidates and same exit rule (sell at the
close of the next trading day after entry):
- immediate: buy d+1 open, sell d+2 close;
- pullback : d+1 low <= MA5 and d+1 close >= MA5 -> buy d+2 open, sell d+3 close.

Reports per-trade net return / MAE / 5% loss tail / limit-up rate, and an
account replay with 20 x 5%, cash, unfilled and missed counts, 0.3% cost.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier

P = "/tmp/limit_up_characteristics.parquet"
FEATURES = ["turn_1", "vol_amp_20", "vol_std_20", "amt_z_20",
            "concept_leader_score", "mom_rsi_14", "amt_ratio_5_20",
            "micro_vpin_20", "tech_bb_pos", "mom_ma_gap_20"]
COST = 0.003
INIT = 1_000_000.0
POS = 0.05
MAXPOS = 20


def load():
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    last_train = cal[cal.index("20250102") - 6]
    cols = (["symbol", "day", "open", "high", "low", "close", "volume",
             "limit_px", "lu_touch", "lu_close"] +
            [c + "_next" for c in FEATURES])
    df = pd.read_parquet(P, columns=cols).sort_values(
        ["symbol", "day"], kind="mergesort")
    g = df.groupby("symbol", sort=False)
    df["next3_lu"] = pd.concat(
        [g["lu_touch"].shift(-k) for k in range(1, 4)], axis=1).max(axis=1)
    df["ma5"] = g["close"].transform(lambda s: s.rolling(5, min_periods=5).mean())
    for k in range(1, 6):
        for c in ("open", "high", "low", "close", "limit_px", "ma5"):
            df[f"{c}{k}"] = g[c].shift(-k)
    df["entry_lim"] = df.open1 >= df.limit_px1 - 0.005
    df["pb_entry_lim"] = df.open2 >= df.limit_px2 - 0.005
    df["pb_ok"] = (df.low1 <= df.ma51) & (df.close1 >= df.ma51)
    raw = df[["symbol", "day", "open", "close", "limit_px"]].copy()
    df = df[(df.lu_touch == 0) & (df.lu_close == 0)].copy()
    return df, raw, last_train


def score(df, last_train):
    tr = df[(df.day <= last_train) & df.next3_lu.notna()].sort_values(
        "day", kind="mergesort")
    te = df[(df.day >= "20250102") & df.next3_lu.notna()].copy()
    cols = [c + "_next" for c in FEATURES]
    Xtr = tr[cols].replace([np.inf, -np.inf], np.nan).fillna(0)
    Xte = te[cols].replace([np.inf, -np.inf], np.nan).fillna(0)
    y = tr.next3_lu.astype(int)
    pos = int(y.sum()); neg = len(y) - pos
    m = LGBMClassifier(n_estimators=200, learning_rate=0.05, num_leaves=15,
                       min_child_samples=500, subsample=0.8,
                       colsample_bytree=0.8,
                       scale_pos_weight=max(1.0, neg / max(pos, 1)),
                       random_state=7, n_jobs=8)
    m.fit(Xtr, y)
    te["p"] = m.predict_proba(Xte)[:, 1]
    return te


def per_trade(picks):
    out = {}
    # immediate
    x = picks[~picks.entry_lim].copy()
    x["entry"] = x.open1
    x["ret"] = x.close2 / x.entry - 1 - COST
    x["mae"] = x[["low1", "low2"]].min(axis=1) / x.entry - 1
    out["immediate"] = x
    # pullback
    y = picks[(~picks.entry_lim) & picks.pb_ok & (~picks.pb_entry_lim)].copy()
    y["entry"] = y.open2
    y["ret"] = y.close3 / y.entry - 1 - COST
    y["mae"] = y[["low2", "low3"]].min(axis=1) / y.entry - 1
    out["pullback"] = y
    for name, z in out.items():
        z = z[z.ret.notna() & z.mae.notna() & (z.entry > 0)]
        out[name] = z
        print(f"\n[{name}] n={len(z):,} mean={z.ret.mean():+.2%} "
              f"median={z.ret.median():+.2%} hit={(z.ret>0).mean():.0%} "
              f"p5={z.ret.quantile(0.05):+.2%} "
              f"MAE_mean={z.mae.mean():+.2%} MAE_median={z.mae.median():+.2%} "
              f"limit3={z.next3_lu.mean():.1%}")
        z["year"] = z.day.str[:4]
        for y, s in z.groupby("year"):
            print(f"  {y}: n={len(s):,} mean={s.ret.mean():+.2%} "
                  f"hit={(s.ret>0).mean():.0%} p5={s.ret.quantile(0.05):+.2%} "
                  f"MAE={s.mae.mean():+.2%}")
    return out


def account(df, raw, picks, name):
    dates = sorted(raw[raw.day >= "20250102"].day.unique())
    di = {d: i for i, d in enumerate(dates)}
    syms = sorted(raw.symbol.unique())
    si = {s: i for i, s in enumerate(syms)}
    n, m = len(dates), len(syms)
    op = np.full((n, m), np.nan); cl = np.full((n, m), np.nan)
    lim = np.full((n, m), np.nan)
    for d, g in raw[raw.day >= "20250102"].groupby("day", sort=False):
        i = di[d]
        j = g.symbol.map(si).to_numpy()
        op[i, j] = g.open.to_numpy(); cl[i, j] = g.close.to_numpy()
        lim[i, j] = g.limit_px.to_numpy()
    entries = {i: [] for i in range(n)}
    for _, r in picks.iterrows():
        if r.day not in di or r.symbol not in si:
            continue
        i = di[r.day]; s = si[r.symbol]
        if name == "immediate":
            if i + 2 < n and not r.entry_lim:
                entries[i + 1].append((s, i + 2))
        else:
            if i + 3 < n and (not r.pb_entry_lim) and r.pb_ok:
                entries[i + 2].append((s, i + 3))
    cash = INIT; pos = {}; eq_rows = []; trades = []; unfilled = 0
    exits = {}
    for i in range(n):
        for s, ex in entries.get(i, []):
            if s in pos:
                continue
            if len(pos) >= MAXPOS:
                unfilled += 1; continue
            px = op[i, s]
            if not np.isfinite(px) or px <= 0:
                unfilled += 1; continue
            if np.isfinite(lim[i, s]) and px >= lim[i, s] - 0.005:
                unfilled += 1; continue
            budget = min(cash, INIT * POS)
            if budget < 5000:
                unfilled += 1; continue
            qty = budget / px
            cash -= qty * px * (1 + COST / 2)
            pos[s] = {"qty": qty, "entry": px, "exit": ex}
            exits.setdefault(ex, []).append(s)
        for s in list(exits.get(i, [])):
            if s not in pos:
                continue
            px = cl[i, s]
            if not np.isfinite(px) or px <= 0:
                ne = i + 1
                if ne < n:
                    exits.setdefault(ne, []).append(s)
                continue
            p = pos.pop(s)
            cash += p["qty"] * px * (1 - COST / 2)
            trades.append(px / p["entry"] - 1 - COST)
        mv = sum(p["qty"] * (cl[i, s] if np.isfinite(cl[i, s]) and cl[i, s] > 0
                             else p["entry"]) for s, p in pos.items())
        eq_rows.append((dates[i], cash + mv))
    eq = pd.DataFrame(eq_rows, columns=["day", "equity"])
    dd = float((eq.equity / eq.equity.cummax() - 1).min())
    tr = pd.Series(trades)
    print(f"\n[account {name}] total={eq.equity.iloc[-1]/INIT-1:+.2%} "
          f"dd={dd:.2%} trades={len(tr)} win={(tr>0).mean():.0%} "
          f"unfilled={unfilled} avg={tr.mean():+.2%}")
    return eq, tr


def main():
    df, raw, last_train = load()
    print(f"[split] last_train={last_train}")
    te = score(df, last_train)
    picks = te.sort_values("p", ascending=False).groupby(
        "day", group_keys=False).head(20).copy()
    print(f"[picks] {len(picks):,} over {picks.day.nunique()} days")
    pt = per_trade(picks)
    for name in ("immediate", "pullback"):
        account(df, raw, picks, name)


if __name__ == "__main__":
    main()
