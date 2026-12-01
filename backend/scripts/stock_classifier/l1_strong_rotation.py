#!/usr/bin/env python3
"""Daily strong-stock rotation: scan volume/price + technicals + L2 factors,
buy a random subset of the strongest names, hold 1-3 days, sell on weakness or
stop, recycle into new strong names.

Signal at day d close:
- universe: close>=2, amount>0, listed>=15d, non-ST (PIT where available),
  liquidity rank >= 0.2;
- cross-sectional ranks of 10 factors (momentum, breakout, volume/turnover,
  L2 flow/depth, industry/concept strength);
- composite = mean rank; top decile = strong.

Execution:
- signal at d close -> buy at d+1 open, 5% each, max 20 positions;
- each position gets a random max hold of 1-3 trading days at entry;
- at each close: sell next open if return <= -4%, close < MA5, or held >= max_hold;
- random sample among the top decile each day; 20 seeds.
- placebo: random sample from the whole eligible universe, same exits.

Costs: 0.2% round trip (0.1% per side). No limit-up/down fill constraints in
this first pass.
"""
from __future__ import annotations

import json
import os
import random
from collections import defaultdict

import numpy as np
import pandas as pd

OUT = "/tmp/l1_strong_rotation.json"
FACT = "/data/quantdb/6_ml_datasets/l1_l2_factors"
START, END = "20240101", "20241231"
N_POS = 20
POS_PCT = 0.05
COST = 0.002
STOP = 0.04
SEEDS = 2
FACTORS = ["mom_ret_5d", "mom_ret_20d", "tech_close_to_high_20",
           "amt_ratio_1_5", "turn_ratio_1_5", "flow_net_ratio",
           "flow_large_net", "micro_depth_imbalance_5", "ind_strength_20",
           "concept_hot_score"]
COLS = ["symbol", "date", "open", "high", "low", "close", "amount"] + FACTORS


def load_panel(cal, inst, st):
    frames = []
    for d in cal:
        if not (START <= d <= END):
            continue
        p = f"{FACT}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=COLS)
        df["date"] = d
        frames.append(df)
    df = pd.concat(frames, ignore_index=True)
    df = df.sort_values(["symbol", "date"], kind="mergesort")
    df["industry"] = df.symbol.map(inst["rs_hyname"])
    df["is_st_cur"] = df.symbol.map(inst["IsSTGP"]).astype(str).eq("1")
    start = df.symbol.map(inst["J_start"])
    df["days_listed"] = (pd.to_datetime(df.date, format="%Y%m%d") -
                         pd.to_datetime(start, format="%Y%m%d",
                                        errors="coerce")).dt.days
    if st is not None and len(st):
        df = df.merge(st, left_on=["symbol", "date"], right_on=["symbol", "date"],
                      how="left")
        df["is_st"] = df["is_st"].fillna(df["is_st_cur"])
    else:
        df["is_st"] = df["is_st_cur"]
    df["ma5"] = df.groupby("symbol", sort=False)["close"].transform(
        lambda s: s.rolling(5, min_periods=5).mean())
    for c in FACTORS:
        df[f"r_{c}"] = df.groupby("date")[c].rank(pct=True)
    rcols = [f"r_{c}" for c in FACTORS]
    df["score"] = df[rcols].fillna(0.5).mean(axis=1)
    df["liq_rank"] = df.groupby("date")["amount"].rank(pct=True)
    df["eligible"] = ((df.close >= 2) & (df.amount > 0) &
                      (df.days_listed.fillna(0) >= 15) &
                      (~df.is_st) & (df.liq_rank >= 0.2))
    return df


def run(panel, mode="strong", seed=0):
    rng = random.Random(seed)
    dates = sorted(panel.date.unique())
    syms = sorted(panel.symbol.unique())
    si = {s: i for i, s in enumerate(syms)}
    di = {d: i for i, d in enumerate(dates)}
    n, m = len(dates), len(syms)
    close = np.full((n, m), np.nan)
    op = np.full((n, m), np.nan)
    ma5 = np.full((n, m), np.nan)
    score = np.full((n, m), np.nan)
    elig = np.zeros((n, m), dtype=bool)
    for d, g in panel.groupby("date", sort=False):
        i = di[d]
        idx = g.symbol.map(si).to_numpy()
        close[i, idx] = g.close.to_numpy()
        op[i, idx] = g.open.to_numpy()
        ma5[i, idx] = g.ma5.to_numpy()
        score[i, idx] = g.score.to_numpy()
        elig[i, idx] = g.eligible.to_numpy()
    top = []
    for i in range(n):
        e = np.where(elig[i] & np.isfinite(score[i]))[0]
        if len(e):
            thr = np.quantile(score[i, e], 0.90)
            top.append(e[score[i, e] >= thr])
        else:
            top.append(np.array([], dtype=int))
    all_e = [np.where(elig[i])[0] for i in range(n)]

    cash = 1_000_000.0
    pos = {}
    pending_sell = []
    pending_buy = []
    equity = []
    trades = []
    for i in range(n - 1):
        # execute at open i
        for s in pending_sell:
            if s in pos:
                px = op[i, s]
                if np.isfinite(px) and px > 0:
                    p = pos.pop(s)
                    cash += p["qty"] * px * (1 - COST / 2)
                    trades.append({"symbol": syms[s], "entry": p["entry"],
                                   "exit": px, "ret": px / p["entry"] - 1 - COST,
                                   "hold": i - p["entry_i"]})
        buys = pending_buy
        pending_buy = []
        for s in buys:
            if s in pos or len(pos) >= N_POS:
                continue
            px = op[i, s]
            if not np.isfinite(px) or px <= 0:
                continue
            budget = min(cash, 1_000_000.0 * POS_PCT)
            if budget < 10_000:
                continue
            qty = budget / px
            cash -= qty * px * (1 + COST / 2)
            pos[s] = {"qty": qty, "entry": px, "entry_i": i,
                      "max_hold": rng.choice((1, 2, 3))}
        pending_sell = []
        pending_buy = []
        # mark and decide exits at close i
        mv = 0.0
        for s, p in list(pos.items()):
            px = close[i, s]
            if np.isfinite(px):
                mv += p["qty"] * px
                held = i - p["entry_i"]
                ret = px / p["entry"] - 1
                weak = np.isfinite(ma5[i, s]) and px < ma5[i, s]
                if ret <= -STOP or weak or held >= p["max_hold"]:
                    pending_sell.append(s)
        eq = cash + mv
        equity.append((dates[i], eq))
        # select for next open
        cand = top[i] if mode == "strong" else all_e[i]
        cand = [int(x) for x in cand if int(x) not in pos]
        rng.shuffle(cand)
        slots = N_POS - len(pos) + len(pending_sell)
        pending_buy = cand[:max(0, slots)]
    # final mark at last close
    mv = sum(p["qty"] * close[n - 1, s] for s, p in pos.items()
             if np.isfinite(close[n - 1, s]))
    equity.append((dates[n - 1], cash + mv))
    return pd.DataFrame(equity, columns=["date", "equity"]), pd.DataFrame(trades)


def summarize(eq, tr, bench):
    rets = eq.equity.pct_change().dropna()
    eq = eq.copy()
    eq["month"] = eq.date.str[:6]
    monthly = eq.groupby("month").equity.apply(
        lambda s: s.iloc[-1] / s.iloc[0] - 1).to_dict()
    total = eq.equity.iloc[-1] / 1_000_000 - 1
    dd = float((eq.equity / eq.equity.cummax() - 1).min())
    win = float((tr.ret > 0).mean()) if len(tr) else None
    return {"total": float(total), "dd": dd,
            "win": win, "trades": int(len(tr)),
            "avg_hold": float(tr.hold.mean()) if len(tr) else None,
            "monthly": {k: float(v) for k, v in monthly.items()}}


def main():
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    inst = pd.read_parquet(
        "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet",
        columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    st = pd.read_parquet("/data/quantdb/2_base_sector/st_pit/st_pit.parquet")
    st = st.rename(columns={"time": "date", "is_st": "is_st"})[
        ["symbol", "date", "is_st"]]
    print("[load] factors ...", flush=True)
    panel = load_panel(cal, inst, st)
    print(f"[panel] rows={len(panel):,} days={panel.date.nunique()} "
          f"symbols={panel.symbol.nunique()}", flush=True)

    # monthly CSI1000 benchmark from index_daily
    idx_rows = []
    for d in cal:
        if not (START <= d <= END):
            continue
        p = f"/data/quantdb/1_kline_data/index_daily/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close"])
        x = x[x.symbol == "000852.SH"]
        if len(x):
            idx_rows.append((d, float(x.close.iloc[0])))
    idx = pd.Series(dict(idx_rows)).sort_index()
    idx_m = idx.groupby(idx.index.str[:6]).apply(
        lambda s: s.iloc[-1] / s.iloc[0] - 1).to_dict()

    out = {"strong": [], "placebo": []}
    for mode in ("strong", "placebo"):
        for seed in range(SEEDS):
            eq, tr = run(panel, mode=mode, seed=seed)
            s = summarize(eq, tr, idx_m)
            out[mode].append(s)
            print(f"[{mode} seed={seed:02d}] total={s['total']:+.2%} "
                  f"dd={s['dd']:.2%} win={(s['win'] or 0):.0%} "
                  f"trades={s['trades']} hold={s['avg_hold']:.1f}", flush=True)

    print("\n=== mean across seeds ===")
    for mode in ("strong", "placebo"):
        vals = out[mode]
        print(f"{mode:8s} total_mean={np.mean([x['total'] for x in vals]):+.2%} "
              f"total_median={np.median([x['total'] for x in vals]):+.2%} "
              f"dd_mean={np.mean([x['dd'] for x in vals]):.2%} "
              f"win_mean={np.mean([x['win'] or 0 for x in vals]):.0%} "
              f"trades_mean={np.mean([x['trades'] for x in vals]):.0f} "
              f"hold_mean={np.mean([x['avg_hold'] or 0 for x in vals]):.2f}")
    # monthly average strong
    months = sorted(set().union(*[x["monthly"].keys() for x in out["strong"]]))
    print("\nmonth strong_mean placebo_mean CSI1000")
    for mth in months:
        sm = np.mean([x["monthly"].get(mth, 0.0) for x in out["strong"]])
        pm = np.mean([x["monthly"].get(mth, 0.0) for x in out["placebo"]])
        print(f"{mth} {sm:+.2%} {pm:+.2%} {idx_m.get(mth, 0.0):+.2%}")

    out["benchmark_monthly"] = {k: float(v) for k, v in idx_m.items()}
    with open(OUT, "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
