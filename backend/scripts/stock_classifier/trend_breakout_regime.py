#!/usr/bin/env python3
"""Trend-breakout + market-regime + sentiment position-cap backtest.

Implements the user's first-version rules:
- market: trend veto (index close<MA60 and MA20 falling) -> no new buys/adds;
  sentiment tiers from up-ratio / MA20 breadth / limit-up-down counts ->
  total exposure caps 0 / 20% / 40% / 60%;
- stock: uptrend breakout (close>MA60, MA20 rising, 20d excess vs industry>0,
  close>prior 20d high, volume>1.2x prior 20d avg); rank by industry excess,
  MA20 slope/ATR, volume ratio;
- portfolio: 2.5% initial, max 5% per stock, 12 names, industry max 20%,
  add once only if sentiment good + position profitable + trend ok; no averaging
  down; T+1; sells on MA60 break, two closes below breakout level, 8% peak
  drawdown, 20-day max hold, or extreme-bad market;
- layers: A selection only (60% cap), B + trend veto, C + sentiment caps,
  fixed20/fixed40 = trend veto + fixed exposure cap (sentiment comparison).

Daily execution at next open; 0.2% round-trip cost; limit-up buy skip and
limit-down sell fail are modelled. Test 2022-2026, report 2022-2024 vs 2025-2026.
"""
from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd

OUT = "/tmp/trend_breakout_regime.json"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
IDX = "/data/quantdb/1_kline_data/index_daily"
START, END = "20220101", "20261106"
WARMUP = "20210101"
N_POS = 12
INIT_PCT = 0.025
MAX_STOCK = 0.05
IND_MAX = 0.20
COST = 0.002
MAX_HOLD = 20
TRAIL = 0.08


def limit_pct(sym, is_st):
    s = sym.split(".")[0]
    if s.startswith(("300", "301", "688", "689")):
        return 0.20
    if s.startswith(("4", "8", "92")):
        return 0.30
    return 0.05 if is_st else 0.10


def load(cal, inst, st):
    st = st.rename(columns={"time": "day"})[["symbol", "day", "is_st"]]
    frames = []
    for d in cal:
        if not (WARMUP <= d <= END):
            continue
        p = f"{DAILY}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=["symbol", "open", "high", "low",
                                         "close", "volume", "amount"])
        df["day"] = d
        frames.append(df)
    df = pd.concat(frames, ignore_index=True).sort_values(
        ["symbol", "day"], kind="mergesort")
    df["industry"] = df.symbol.map(inst["rs_hyname"])
    df["is_st_cur"] = df.symbol.map(inst["IsSTGP"]).astype(str).eq("1")
    start = df.symbol.map(inst["J_start"])
    df["days_listed"] = (pd.to_datetime(df.day, format="%Y%m%d") -
                         pd.to_datetime(start, format="%Y%m%d",
                                        errors="coerce")).dt.days
    df = df.merge(st, left_on=["symbol", "day"], right_on=["symbol", "day"],
                  how="left")
    df["is_st"] = df["is_st"].fillna(df["is_st_cur"]).astype(bool)
    g = df.groupby("symbol", sort=False)
    df["prev_close"] = g["close"].shift(1)
    df["ma20"] = g["close"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    df["ma60"] = g["close"].transform(lambda s: s.rolling(60, min_periods=60).mean())
    df["ma20_prev5"] = g["ma20"].shift(5)
    df["high20_prev"] = g["high"].transform(
        lambda s: s.shift(1).rolling(20, min_periods=20).max())
    df["vol_ma20"] = g["volume"].transform(
        lambda s: s.shift(1).rolling(20, min_periods=20).mean())
    df["ret20"] = g["close"].pct_change(20)
    prev = g["close"].shift(1)
    tr = pd.concat([df.high - df.low, (df.high - prev).abs(),
                    (df.low - prev).abs()], axis=1).max(axis=1)
    df["atr14"] = tr.groupby(df.symbol, sort=False).transform(
        lambda s: s.rolling(14, min_periods=14).mean())
    df["ind_ex"] = df.ret20 - df.groupby(["day", "industry"])["ret20"].transform("mean")
    df["pct"] = [limit_pct(s, st_) for s, st_ in zip(df.symbol, df.is_st)]
    df["limit_up"] = (df.prev_close * (1 + df.pct)).round(2)
    df["limit_dn"] = (df.prev_close * (1 - df.pct)).round(2)
    # market breadth (all eligible stocks, suspended excluded by amount>0)
    m = df[(df.close >= 2) & (df.amount > 0) &
           (df.days_listed.fillna(0) >= 15) & (~df.is_st)]
    breadth = m.groupby("day").apply(lambda x: pd.Series({
        "up_ratio": float((x.close > x.prev_close).mean()),
        "ma20_breadth": float((x.close > x.ma20).mean()),
        "lu_n": int((x.high >= x.limit_up - 0.005).sum()),
        "ld_n": int((x.low <= x.limit_dn + 0.005).sum()),
    })).reset_index()
    df = df.merge(breadth, on="day", how="left")
    df["eligible"] = ((df.close >= 2) & (df.amount > 0) &
                      (df.days_listed.fillna(0) >= 15) & (~df.is_st))
    # index regime
    rows = []
    for d in cal:
        if not (WARMUP <= d <= END):
            continue
        p = f"{IDX}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close"])
        x = x[x.symbol == "000852.SH"]
        if len(x):
            rows.append((d, float(x.close.iloc[0])))
    idx = pd.Series(dict(rows)).sort_index()
    idx_ma20 = idx.rolling(20).mean()
    idx_ma60 = idx.rolling(60).mean()
    idx_df = pd.DataFrame({"day": idx.index, "idx_close": idx.values,
                           "idx_ma20": idx_ma20.values,
                           "idx_ma60": idx_ma60.values})
    idx_df["idx_ma20_prev5"] = idx_df.idx_ma20.shift(5)
    idx_df["trend_ok"] = ~((idx_df.idx_close < idx_df.idx_ma60) &
                           (idx_df.idx_ma20 < idx_df.idx_ma20_prev5))
    df = df.merge(idx_df, on="day", how="left")
    return df


def arrays(df):
    dates = sorted(df.day.unique())
    syms = sorted(df.symbol.unique())
    si = {s: i for i, s in enumerate(syms)}
    di = {d: i for i, d in enumerate(dates)}
    n, m = len(dates), len(syms)
    cols = ["open", "close", "ma20", "ma60", "ma20_prev5", "high20_prev",
            "volume", "vol_ma20", "ret20", "ind_ex", "atr14", "limit_up",
            "limit_dn", "eligible"]
    arr = {c: np.full((n, m), np.nan) for c in cols}
    arr["eligible"] = np.zeros((n, m), dtype=bool)
    for d, g in df.groupby("day", sort=False):
        i = di[d]
        j = g.symbol.map(si).to_numpy()
        for c in cols:
            if c == "eligible":
                arr[c][i, j] = g[c].to_numpy()
            else:
                arr[c][i, j] = g[c].to_numpy()
    ind_id = df.drop_duplicates("symbol").set_index("symbol")["industry"].map(
        {v: k for k, v in enumerate(sorted(df.industry.dropna().unique()))})
    ind = np.array([ind_id.get(s, -1) for s in syms])
    signal = ((arr["close"] > arr["ma60"]) &
              (arr["ma20"] > arr["ma20_prev5"]) &
              (arr["ind_ex"] > 0) &
              (arr["close"] > arr["high20_prev"]) &
              (arr["volume"] > 1.2 * arr["vol_ma20"]) &
              arr["eligible"])
    # rank composite
    score = np.full((n, m), np.nan)
    for i in range(n):
        e = np.where(signal[i])[0]
        if len(e) == 0:
            continue
        r1 = pd.Series(arr["ind_ex"][i, e]).rank(pct=True).to_numpy()
        slope = (arr["ma20"][i, e] - arr["ma20_prev5"][i, e]) / (
            arr["atr14"][i, e] + 1e-9)
        r2 = pd.Series(slope).rank(pct=True).to_numpy()
        r3 = pd.Series(arr["volume"][i, e] / (arr["vol_ma20"][i, e] + 1e-9)
                       ).rank(pct=True).to_numpy()
        score[i, e] = (r1 + r2 + r3) / 3
    idx = (df[["day", "idx_close", "idx_ma20", "idx_ma60",
               "idx_ma20_prev5", "trend_ok", "up_ratio", "ma20_breadth",
               "lu_n", "ld_n"]]
           .drop_duplicates("day").set_index("day"))
    return dates, syms, arr, ind, signal, score, idx


def cap_for(day_row, mode):
    if mode == "A":
        return 0.60, True
    if mode == "B":
        return 0.60, bool(day_row.trend_ok)
    if mode == "C":
        trend = bool(day_row.trend_ok)
        up, mb = day_row.up_ratio, day_row.ma20_breadth
        lu, ld = day_row.lu_n, day_row.ld_n
        if up < 0.30 and ld > lu:
            return 0.0, trend
        if mb < 0.40:
            return 0.20, trend
        if mb >= 0.60 and up >= 0.55 and lu > ld:
            return 0.60, trend
        return 0.40, trend
    if mode == "fixed20":
        return 0.20, bool(day_row.trend_ok)
    if mode == "fixed40":
        return 0.40, bool(day_row.trend_ok)
    raise ValueError(mode)


def run(dates, syms, arr, ind, signal, score, idx, mode):
    n, m = len(dates), len(syms)
    cash = 1_000_000.0
    pos = {}
    pending_sell = []
    pending_buy = []
    eq_rows = []
    trades = []
    unfilled = 0
    util = []
    for i in range(n - 1):
        # execute at open i
        for s in pending_sell:
            if s in pos:
                px = arr["open"][i, s]
                if np.isfinite(px) and px > 0 and px > arr["limit_dn"][i, s] + 0.005:
                    p = pos.pop(s)
                    cash += p["qty"] * px * (1 - COST / 2)
                    trades.append({"ret": px / p["entry"] - 1 - COST,
                                   "hold": i - p["entry_i"]})
        buys = pending_buy
        pending_buy = []
        for s, add in buys:
            if s in pos and not add:
                continue
            px = arr["open"][i, s]
            if not np.isfinite(px) or px <= 0:
                unfilled += 1
                continue
            if px >= arr["limit_up"][i, s] - 0.005:
                unfilled += 1
                continue
            eq = cash + sum(
                p["qty"] * (arr["close"][i, x]
                            if np.isfinite(arr["close"][i, x]) and arr["close"][i, x] > 0
                            else p.get("last_px", p["entry"]))
                for x, p in pos.items())
            target = eq * (INIT_PCT if not add else INIT_PCT)
            if add and s in pos:
                cur = pos[s]["qty"] * px
                target = min(eq * MAX_STOCK - cur, eq * INIT_PCT)
                if target <= 0:
                    continue
            if not add:
                if len(pos) >= N_POS:
                    continue
                # industry cap
                iid = ind[s]
                ind_val = sum(
                    p["qty"] * (arr["close"][i, x]
                                if np.isfinite(arr["close"][i, x]) and arr["close"][i, x] > 0
                                else p.get("last_px", p["entry"]))
                    for x, p in pos.items() if ind[x] == iid)
                if ind_val + target > eq * IND_MAX:
                    continue
            budget = min(cash, target)
            if budget < 5000:
                continue
            qty = budget / px
            cash -= qty * px * (1 + COST / 2)
            if add and s in pos:
                pos[s]["qty"] += qty
                pos[s]["added"] = True
            else:
                pos[s] = {"qty": qty, "entry": px, "entry_i": i,
                          "breakout": arr["high20_prev"][i, s],
                          "peak": px, "added": False, "last_px": px}
        pending_sell = []
        # mark + exits at close i
        mv = 0.0
        for s, p in list(pos.items()):
            px = arr["close"][i, s]
            if not np.isfinite(px) or px <= 0:
                mv += p["qty"] * p.get("last_px", p["entry"])
                continue
            p["last_px"] = px
            mv += p["qty"] * px
            p["peak"] = max(p["peak"], px)
            held = i - p["entry_i"]
            weak_ma = np.isfinite(arr["ma60"][i, s]) and px < arr["ma60"][i, s]
            below = px < p["breakout"]
            p["below_cnt"] = p.get("below_cnt", 0) + 1 if below else 0
            trail = px / p["peak"] - 1 <= -TRAIL
            if weak_ma or p["below_cnt"] >= 2 or trail or held >= MAX_HOLD:
                pending_sell.append(s)
        eq = cash + mv
        eq_rows.append((dates[i], eq))
        util.append(mv / eq if eq > 0 else 0)
        # next day regime
        row = idx.loc[dates[i]] if dates[i] in idx.index else None
        if row is None:
            continue
        cap, trend_ok = cap_for(row, mode)
        # extreme -> sell all sellable
        if cap == 0:
            for s in pos:
                if s not in pending_sell:
                    pending_sell.append(s)
            continue
        # cap enforcement
        exposure = mv / eq if eq > 0 else 0
        if exposure > cap:
            # sell oldest positions until under cap
            order = sorted(pos.keys(), key=lambda s: pos[s]["entry_i"])
            cur = mv
            for s in order:
                if cur / eq <= cap:
                    break
                if s not in pending_sell:
                    pending_sell.append(s)
                cur -= pos[s]["qty"] * arr["close"][i, s]
        if not trend_ok:
            continue
        # add-on: sentiment good, profit after cost, trend ok, not added
        if mode == "C" and cap >= 0.60:
            for s, p in pos.items():
                if p["added"] or s in pending_sell:
                    continue
                px = arr["close"][i, s]
                if np.isfinite(px) and px / p["entry"] - 1 > COST:
                    pending_buy.append((s, True))
        # new buys
        room = max(0.0, cap - exposure)
        max_new = max(0, int(room / INIT_PCT) - sum(1 for _, a in pending_buy if a))
        slots = min(N_POS - len(pos) + len(pending_sell), max_new)
        if slots <= 0:
            continue
        cand = np.where(signal[i])[0]
        cand = [int(x) for x in cand if syms[int(x)] not in pos]
        cand.sort(key=lambda x: score[i, x], reverse=True)
        for x in cand[:max(0, slots)]:
            if syms[x] not in [syms[s] for s, _ in pending_buy]:
                pending_buy.append((x, False))
    mv = sum(p["qty"] * arr["close"][n - 1, s] for s, p in pos.items()
             if np.isfinite(arr["close"][n - 1, s]))
    eq_rows.append((dates[n - 1], cash + mv))
    eq = pd.DataFrame(eq_rows, columns=["day", "equity"])
    eq["month"] = eq.day.str[:6]
    monthly = eq.groupby("month").equity.apply(
        lambda s: s.iloc[-1] / s.iloc[0] - 1).to_dict()
    total = eq.equity.iloc[-1] / 1_000_000 - 1
    dd = float((eq.equity / eq.equity.cummax() - 1).min())
    tr = pd.DataFrame(trades)
    return {"total": float(total), "dd": dd,
            "trades": int(len(tr)),
            "win": float((tr.ret > 0).mean()) if len(tr) else None,
            "hold": float(tr.hold.mean()) if len(tr) else None,
            "turnover": float(len(tr) / max(1, len(eq))),
            "util": float(np.mean(util)) if util else None,
            "unfilled": int(unfilled),
            "monthly": {k: float(v) for k, v in monthly.items()},
            "yearly": {y: float(np.prod([1 + v for k, v in monthly.items()
                                         if k.startswith(y)]) - 1)
                       for y in ("2022", "2023", "2024", "2025", "2026")}}


def main():
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    inst = pd.read_parquet(
        "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet",
        columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]).set_index("Symbol")
    st = pd.read_parquet("/data/quantdb/2_base_sector/st_pit/st_pit.parquet")
    print("[load] daily ...", flush=True)
    df = load(cal, inst, st)
    df = df[(df.day >= START) & (df.day <= END)].copy()
    print(f"[panel] rows={len(df):,} days={df.day.nunique()}", flush=True)
    dates, syms, arr, ind, signal, score, idx = arrays(df)
    result = {}
    for mode in ("A", "B", "C", "fixed20", "fixed40"):
        print(f"\n=== {mode} ===", flush=True)
        r = run(dates, syms, arr, ind, signal, score, idx, mode)
        result[mode] = r
        print(f"total={r['total']:+.2%} dd={r['dd']:.2%} trades={r['trades']} "
              f"win={(r['win'] or 0):.0%} util={(r['util'] or 0):.0%} "
              f"unfilled={r['unfilled']}", flush=True)
        print("yearly:", {k: f"{v:+.2%}" for k, v in r["yearly"].items()})
    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
