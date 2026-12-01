#!/usr/bin/env python3
"""Intraday strong-stock rules on l2_min1 — one week, with controls/ablations.

Signal features (causal): ret vs prev close, dist to limit, rel to industry,
same-time cumulative-amount multiple (past 5 days), VWAP position, day-high
breakout, 5-min return/drawdown, industry breadth.
Variants: full score / ret-only / amount-multiple-only / random from filter.
Entries: signal-bar close, next-bar open, next-bar close.
Exits: same-day close, next-day open, next-day close (T+1 realistic), cost 0.3%.
"""
from __future__ import annotations
import numpy as np
import pandas as pd
from decimal import Decimal, ROUND_HALF_UP

BASE = "/media/zbox/data/quantmind/quantdb"
L2 = f"{BASE}/1_kline_data/l2_min1"
DAILY = f"{BASE}/1_kline_data/daily_unadjusted"
CAL = f"{BASE}/2_base_sector/trading_calendar/trading_days.parquet"
INST = f"{BASE}/2_base_sector/instrument_detail/instrument_detail.parquet"
import sys
TARGET_DAYS = sys.argv[1].split(",") if len(sys.argv) > 1 else ["20261102", "20261103", "20261104", "20261105", "20261106"]
SLOTS = [f"{h:02d}{m:02d}" for h in (9, 10, 11) for m in range(0, 60, 5)]
SLOTS = [x for x in SLOTS if "0945" <= x <= "1130"] + [f"13{m:02d}" for m in range(5, 60, 5)] + [f"14{m:02d}" for m in range(0, 31, 5)]
TOP_N = 20
COST = 0.003
RNG = np.random.default_rng(20261110)


def cal_days():
    df = pd.read_parquet(CAL)
    return sorted(str(x) for x in df[df.IsTradingDay == 1].TradingDate.tolist())


def prev_days(cal, day, n):
    i = cal.index(day); return cal[max(0, i - n):i]


def next_day(cal, day):
    i = cal.index(day); return cal[i + 1] if i + 1 < len(cal) else ""


def daily(day):
    return pd.read_parquet(f"{DAILY}/dt={day}/data.parquet", columns=["symbol", "open", "close"]).set_index("symbol")


def limit_px(prev, sym, is_st):
    s = sym.split(".")[0]
    if s.startswith(("300", "301", "688", "689")): pct = 0.20
    elif s.startswith(("4", "8", "92")): pct = 0.30
    else: pct = 0.05 if is_st else 0.10
    return float(Decimal(str(prev * (1 + pct))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def cum_table(day):
    df = pd.read_parquet(f"{L2}/dt={day}/data.parquet", columns=["symbol", "time", "amount"])
    df = df[df.amount > 0].sort_values(["symbol", "time"], kind="mergesort")
    df["cum"] = df.groupby("symbol", sort=False)["amount"].cumsum()
    df["minute"] = df.time.dt.strftime("%H%M")
    return df[["symbol", "minute", "cum"]]


def build_base(cal, day):
    frames = [cum_table(d) for d in prev_days(cal, day, 5)]
    allb = pd.concat(frames, ignore_index=True)
    return allb.groupby(["symbol", "minute"], sort=False)["cum"].mean().reset_index().rename(columns={"cum": "base_amt"})


def load_day(cal, day, inst, base):
    prev_close = daily(prev_days(cal, day, 1)[0])["close"].to_dict()
    df = pd.read_parquet(f"{L2}/dt={day}/data.parquet",
                         columns=["symbol", "time", "open", "high", "close", "volume", "amount"])
    df = df[(df.amount > 0) & (df.volume > 0)].sort_values(["symbol", "time"], kind="mergesort")
    g = df.groupby("symbol", sort=False)
    df["cum_amt"] = g["amount"].cumsum(); df["cum_vol"] = g["volume"].cumsum()
    df["vwap"] = df.cum_amt * 1e4 / df.cum_vol.replace(0, np.nan)
    df["minute"] = df.time.dt.strftime("%H%M"); df["minute_i"] = df.minute.astype(int)
    df["prev_close"] = df.symbol.map(prev_close)
    df = df[df.prev_close > 0].copy()
    df["ret"] = df.close / df.prev_close - 1
    cmax = df.groupby("symbol", sort=False)["high"].cummax()
    df["prior_high"] = cmax.groupby(df["symbol"], sort=False).shift(1)
    df["new_high"] = df.close > df.prior_high
    df["close5"] = df.groupby("symbol", sort=False)["close"].shift(5)
    df["ret5"] = df.close / df.close5 - 1
    rollmax = df.groupby("symbol", sort=False)["close"].transform(lambda s: s.rolling(5, min_periods=3).max())
    df["dd5"] = df.close / rollmax - 1
    df["industry"] = df.symbol.map(inst["rs_hyname"])
    ind = df.groupby(["minute", "industry"], sort=False)["ret"].agg(
        ind_ret="mean", ind_breadth=lambda x: float((x > 0).mean())).reset_index()
    df = df.merge(ind, on=["minute", "industry"], how="left")
    df["rel_ret"] = df.ret - df.ind_ret
    df = df.merge(base, on=["symbol", "minute"], how="left")
    df["amt_mult"] = df.cum_amt / df.base_amt.replace(0, np.nan)
    df["is_st"] = df.symbol.map(inst["IsSTGP"]).astype(str).eq("1")
    uniq = df[["symbol", "prev_close", "is_st"]].drop_duplicates("symbol")
    uniq["limit_px"] = [limit_px(p, s, st) for p, s, st in zip(uniq.prev_close, uniq.symbol, uniq.is_st)]
    df = df.merge(uniq[["symbol", "limit_px"]], on="symbol", how="left")
    df["dist_limit"] = df.limit_px / df.close - 1
    start = df.symbol.map(inst["J_start"])
    df["days_listed"] = (pd.to_datetime(day, format="%Y%m%d") - pd.to_datetime(start, format="%Y%m%d", errors="coerce")).dt.days
    return df[df.days_listed.fillna(9999) >= 15].copy()


def filtered(sl):
    m = ((sl.ret > 0.005) & (sl.dist_limit > 0.015) & (sl.amt_mult >= 1.5) &
         (sl.close > sl.vwap) & (sl.new_high) & (sl.ind_breadth >= 0.5) &
         (sl.rel_ret > 0) & (~sl.is_st) & (sl.close >= 2.0) &
         (sl.close < sl.limit_px - 0.005))
    c = sl[m].copy()
    if len(c) < 5:
        c["score"] = np.nan; c["vwap_pos"] = np.nan
        return c.iloc[0:0]
    c["vwap_pos"] = c.close / c.vwap - 1
    z = pd.Series(0.0, index=c.index)
    for f in ("ret", "rel_ret", "amt_mult", "vwap_pos", "ret5", "dd5"):
        x = c[f].replace([np.inf, -np.inf], np.nan)
        sd = x.std(ddof=0)
        if np.isfinite(sd) and sd > 0:
            z = z + ((x - x.mean()) / sd).clip(-3, 3)
    c["score"] = z
    return c


def outcomes(picks, day_df, cal, day):
    nd = daily(next_day(cal, day))
    groups = {}
    for s, g in day_df.groupby("symbol", sort=False):
        groups[s] = (g.minute_i.to_numpy(), g.open.to_numpy(), g.high.to_numpy(), g.close.to_numpy(), float(g.limit_px.iloc[0]))
    rows = []
    for _, p in picks.iterrows():
        s = p.symbol; slot = int(p["slot"] if "slot" in p.index else p["minute"])
        arr = groups.get(s)
        if arr is None: continue
        mi, op, hi, cl, lim = arr
        mask = mi > slot
        if not mask.any(): continue
        e_sig = float(p["close"])
        e_open = float(op[mask][0]); e_close = float(cl[mask][0])
        touch = bool((hi[mask] >= lim - 0.005).any())
        dclose = float(cl[-1])
        no = float(nd.loc[s, "open"]) if s in nd.index else np.nan
        nc = float(nd.loc[s, "close"]) if s in nd.index else np.nan
        row = {"day": day, "symbol": s, "slot": slot, "score": float(p.get("score", np.nan)),
               "touch": touch, "e_sig": e_sig, "e_open": e_open, "e_close": e_close,
               "same_close": dclose / e_sig - 1}
        for tag, e in (("sig", e_sig), ("open", e_open), ("close", e_close)):
            row[f"nopen_{tag}"] = no / e - 1 - COST if np.isfinite(no) else np.nan
            row[f"nclose_{tag}"] = nc / e - 1 - COST if np.isfinite(nc) else np.nan
        rows.append(row)
    return pd.DataFrame(rows)


def pick_top(day_df, variant):
    rows = []
    for slot in SLOTS:
        sl = day_df[day_df.minute == slot]
        if sl.empty: continue
        c = filtered(sl)
        if c.empty: continue
        if variant == "score": c = c.sort_values("score", ascending=False)
        elif variant == "ret": c = c.sort_values("ret", ascending=False)
        elif variant == "amt": c = c.sort_values("amt_mult", ascending=False)
        elif variant == "random":
            n = min(TOP_N, len(c)); idx = RNG.choice(c.index.to_numpy(), size=n, replace=False); c = c.loc[idx]
        top = c.head(TOP_N).copy(); top["slot"] = int(slot); rows.append(top)
    if not rows: return pd.DataFrame()
    sdf = pd.concat(rows, ignore_index=True)
    if variant != "random":
        sdf = sdf.sort_values("score" if variant in ("score", "ret", "amt") else "ret", ascending=False)
    sdf = sdf.drop_duplicates("symbol", keep="first")
    return sdf.head(TOP_N)


def main():
    cal = cal_days()
    inst = pd.read_parquet(INST, columns=["Symbol", "Name", "rs_hyname", "J_start", "IsSTGP"]).set_index("Symbol")
    variants = ["score", "ret", "amt", "random"]
    results = {v: [] for v in variants}
    results["filter_universe"] = []
    results["market_1000"] = []
    for day in TARGET_DAYS:
        print(f"[{day}] baseline ...", flush=True)
        base = build_base(cal, day)
        day_df = load_day(cal, day, inst, base)
        print(f"[{day}] rows={len(day_df)} symbols={day_df.symbol.nunique()}", flush=True)
        for v in variants:
            p = pick_top(day_df, v)
            if p.empty: continue
            results[v].append(outcomes(p, day_df, cal, day))
        # filtered universe (all unique symbols meeting filter at any slot, first slot)
        names = []
        for slot in SLOTS:
            sl = day_df[day_df.minute == slot]
            if sl.empty: continue
            c = filtered(sl)
            if c.empty: continue
            cc = c.copy(); cc["slot"] = int(slot); names.append(cc)
        if names:
            u = pd.concat(names, ignore_index=True).sort_values(["symbol", "slot"]).drop_duplicates("symbol", keep="first")
            results["filter_universe"].append(outcomes(u, day_df, cal, day))
        mk = day_df[day_df.minute == "1000"]
        mk = mk[(~mk.is_st) & (mk.close >= 2.0) & (mk.close < mk.limit_px - 0.005)].drop_duplicates("symbol").copy()
        mk["slot"] = 1000
        results["market_1000"].append(outcomes(mk, day_df, cal, day))
    out = {k: pd.concat(v, ignore_index=True) for k, v in results.items() if v}
    print("\n=== WEEK SUMMARY (entry=next-bar open, exit=next-day open, cost 0.3%) ===")
    for k, df in out.items():
        if df.empty: continue
        print(f"{k:16s} n={len(df):5d} touch={df.touch.mean():.3f} "
              f"T1open={df.nopen_open.mean():.4f} med={df.nopen_open.median():.4f} win={np.nanmean(df.nopen_open>0):.3f} "
              f"T1close={df.nclose_open.mean():.4f} same={df.same_close.mean():.4f}")
    print("\n=== per-day: score variant ===")
    s = out.get("score")
    if s is not None:
        print(s.groupby("day").agg(n=("symbol","size"), touch=("touch","mean"),
                                   t1open=("nopen_open","mean"), t1close=("nclose_open","mean"),
                                   same=("same_close","mean")).round(4).to_string())
        s.to_csv("/tmp/l2_week_picks_v2.csv", index=False)
        print("\ntop losers (score variant):")
        print(s.nsmallest(5, "nopen_open")[["day","symbol","slot","touch","e_sig","nopen_open","nclose_open"]].round(4).to_string(index=False))
        print("\ntop winners (score variant):")
        print(s.nlargest(5, "nopen_open")[["day","symbol","slot","touch","e_sig","nopen_open","nclose_open"]].round(4).to_string(index=False))
    uni = out.get("filter_universe")
    if uni is not None and len(uni) > 50:
        u = uni.dropna(subset=["score"]).copy()
        u["decile"] = pd.qcut(u["score"], 10, labels=False, duplicates="drop")
        print("\n=== score deciles (filtered universe, touch / T+1 open) ===")
        print(u.groupby("decile").agg(n=("symbol","size"), touch=("touch","mean"),
                                       t1open=("nopen_open","mean"), t1close=("nclose_open","mean")).round(4).to_string())
        uni.to_csv("/tmp/l2_week_filter_universe_v2.csv", index=False)
    if s is not None:
        print("\n=== score picks: touch vs no-touch ===")
        print(s.groupby("touch").agg(n=("symbol","size"), t1open=("nopen_open","mean"),
                                     t1close=("nclose_open","mean"), same=("same_close","mean")).round(4).to_string())
        print("overlap score-vs-ret picks:", len(set(map(tuple, s[["day","symbol"]].values)) & set(map(tuple, out["ret"][["day","symbol"]].values))) if "ret" in out else "n/a")
    print("\n=== per-day market 10:00 ===")
    mk = out.get("market_1000")
    if mk is not None:
        print(mk.groupby("day").agg(n=("symbol","size"), touch=("touch","mean"),
                                    t1open=("nopen_open","mean"), t1close=("nclose_open","mean")).round(4).to_string())


if __name__ == "__main__":
    main()
