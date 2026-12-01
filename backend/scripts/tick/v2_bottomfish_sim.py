#!/usr/bin/env python3
"""Bottom-fishing dry run with a breadth-pressure gate.

Breadth (0-100, higher = colder / more oversold), computed from the previous
session's close only:
    TRIN (amount version), A/D count ratio, up/down amount ratio,
    % above MA20, % above MA60, limit-up minus limit-down, 52w high minus low.
Each component is percentile-ranked over a rolling 120-day window and oriented
so that a higher value means a weaker market; the composite is their mean.

Entry (intraday, 1-minute):
    pos500 <= 0.35            near the 500-day low
    day_ret <= -2%            beaten down today
    large_net_5m > 0          large orders net buying while ...
    retail_net_5m < 0         ... retail is net selling  (game divergence)
    x_ret5 > 0                price turning up
Exposure by breadth pressure: >=80 -> 100%, 60-80 -> 70%, 40-60 -> 40%,
20-40 -> 20%, <20 -> 10%.

Exit: hold up to 3 sessions; sell if the close breaks the entry-day low,
on a -5% stop, or when the 3 sessions are up.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import v1_core as C  # noqa: E402

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
COMM, MIN_COMM, STAMP, TRANSFER = 0.00025, 5.0, 0.0005, 0.00001


def limit_pct(sym):
    s = sym.split(".")[0]
    if s.startswith(("300", "301", "688", "689")):
        return 0.20
    if s.startswith(("4", "8", "92")):
        return 0.30
    return 0.10


def fees_buy(n): return max(n * COMM, MIN_COMM) + n * TRANSFER
def fees_sell(n): return max(n * COMM, MIN_COMM) + n * STAMP + n * TRANSFER


def breadth_table(start, end, lookback=120):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not ("20250101" <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close", "high", "low", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True).sort_values(["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["prev"] = g["close"].shift(1)
    p["ma20"] = g["close"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p["ma60"] = g["close"].transform(lambda x: x.rolling(60, min_periods=60).mean())
    p["hi252"] = g["high"].transform(lambda x: x.rolling(252, min_periods=120).max())
    p["lo252"] = g["low"].transform(lambda x: x.rolling(252, min_periods=120).min())
    p["ret"] = p.close / p.prev - 1
    p["up"] = (p.ret > 0).astype(float)
    p["dn"] = (p.ret < 0).astype(float)
    p["up_amt"] = np.where(p.ret > 0, p.amount, 0.0)
    p["dn_amt"] = np.where(p.ret < 0, p.amount, 0.0)
    p["lu"] = (p.ret >= 0.095).astype(float)
    p["ld"] = (p.ret <= -0.095).astype(float)
    p["nh"] = (p.close >= p.hi252 - 1e-9).astype(float)
    p["nl"] = (p.close <= p.lo252 + 1e-9).astype(float)
    p["above20"] = (p.close > p.ma20).astype(float)
    p["above60"] = (p.close > p.ma60).astype(float)
    agg = p.groupby("day").agg(adv=("up", "sum"), dec=("dn", "sum"),
                               up_amt=("up_amt", "sum"), dn_amt=("dn_amt", "sum"),
                               lu=("lu", "sum"), ld=("ld", "sum"),
                               nh=("nh", "sum"), nl=("nl", "sum"),
                               above20=("above20", "mean"), above60=("above60", "mean"),
                               n=("symbol", "size")).reset_index()
    agg["trin"] = (agg.adv / agg.dec.clip(lower=1)) / (agg.up_amt / agg.dn_amt.clip(lower=1e-9))
    agg["ad"] = agg.adv / agg.dec.clip(lower=1)
    agg["amt_ratio"] = agg.up_amt / agg.dn_amt.clip(lower=1e-9)
    agg["lud"] = (agg.lu - agg.ld) / agg.n
    agg["nhd"] = (agg.nh - agg.nl) / agg.n
    comps = [("trin", +1), ("ad", -1), ("amt_ratio", -1), ("above20", -1),
             ("above60", -1), ("lud", -1), ("nhd", -1)]
    for c, sgn in comps:
        r = agg[c].rolling(lookback, min_periods=30).apply(
            lambda x: float((x <= x[-1]).mean()), raw=True)
        agg[f"p_{c}"] = (sgn * (r - 0.5) + 0.5)
    agg["pressure"] = agg[[f"p_{c}" for c, _ in comps]].mean(axis=1) * 100
    return agg[["day", "pressure", "trin", "ad", "amt_ratio", "above20", "above60",
                "lud", "nhd"]].set_index("day")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="/out/panel_2026")
    ap.add_argument("--game", default="/out/game_2026")
    ap.add_argument("--watchlist", default="/out/panel_2026/watchlist.parquet")
    ap.add_argument("--start", default="20261008")
    ap.add_argument("--end", default="20261021")
    ap.add_argument("--capital", type=float, default=500_000)
    ap.add_argument("--max-pos", type=int, default=40)
    ap.add_argument("--hold-days", type=int, default=3)
    ap.add_argument("--stop", type=float, default=0.05)
    ap.add_argument("--pos500-max", type=float, default=0.35)
    ap.add_argument("--day-ret-max", type=float, default=-0.02)
    ap.add_argument("--st", default="/data/quantdb/2_base_sector/st_pit/st_pit.parquet")
    args = ap.parse_args()

    files = [f for f in sorted(glob.glob(f"{args.panel}/date=*.parquet"))
             if args.start <= os.path.basename(f)[5:13] <= args.end]
    pc = pd.read_parquet(f"{args.panel}/prevclose.parquet").set_index(["day", "symbol"])["prev_close"]
    br = breadth_table(args.start, args.end)
    print("[breadth]\n" + br.loc[args.start:args.end].round(3).to_string(), flush=True)

    stset = {}
    if os.path.exists(args.st):
        st = pd.read_parquet(args.st); st["day"] = st.time.astype(int).astype(str)
        stset = {d: set(g.symbol.str.upper()) for d, g in st[st.is_st.astype(bool)].groupby("day")}

    cash = args.capital
    pos = {}
    trades, daily = [], []
    budget = args.capital / args.max_pos
    days = [os.path.basename(f)[5:13] for f in files]
    day_idx = {d: i for i, d in enumerate(days)}

    for f in files:
        day = os.path.basename(f)[5:13]
        pn = pd.read_parquet(f)
        pn = pn[pn.qualified == 1]
        gf = f"{args.game}/date={day}.parquet"
        g = pd.read_parquet(gf) if os.path.exists(gf) else None
        lrg = sml = tot = None
        if g is not None:
            g["large_net"] = (g.xl_b + g.l_b) - (g.xl_s + g.l_s)
            g["small_net"] = g.s_b - g.s_s
            g["total"] = g.total_buy + g.total_sell
            g = g.sort_values(["symbol", "tmin"])
            gs = g.groupby("symbol", sort=False)
            g["lrg5"] = gs["large_net"].transform(lambda x: x.rolling(5, min_periods=3).sum())
            g["sml5"] = gs["small_net"].transform(lambda x: x.rolling(5, min_periods=3).sum())
            g["tot5"] = gs["total"].transform(lambda x: x.rolling(5, min_periods=3).sum())
            g["lrg_ratio"] = g.lrg5 / (g.tot5 + 1e-9)
            g["sml_ratio"] = g.sml5 / (g.tot5 + 1e-9)
            piv_l = g.pivot(index="tmin", columns="symbol", values="lrg_ratio")
            piv_s = g.pivot(index="tmin", columns="symbol", values="sml_ratio")
        pm = pn.pivot(index="tmin", columns="symbol", values="mid")
        ps = pn.pivot(index="tmin", columns="symbol", values="spread")
        px5 = pn.pivot(index="tmin", columns="symbol", values="pos500")
        xx5 = pn.pivot(index="tmin", columns="symbol", values="x_ret5")
        mid = pm.to_numpy(float); spr = ps.to_numpy(float)
        p5 = px5.to_numpy(float); xr5 = xx5.to_numpy(float)
        tmins = pm.index.to_numpy(); syms = np.array(pm.columns)
        sidx = {s: j for j, s in enumerate(syms)}
        prevc = np.array([pc.get((day, s), np.nan) for s in syms])
        day_ret = mid / prevc[None, :] - 1
        pres = br.pressure.get(day, 50.0)
        mult = (1.0 if pres >= 80 else 0.7 if pres >= 60 else 0.4
                if pres >= 40 else 0.2 if pres >= 20 else 0.1)
        target = args.capital * mult

        # ---- exits first (T+1, hold up to N days) ----
        for sym in list(pos.keys()):
            p = pos[sym]
            j = sidx.get(sym)
            if j is None:
                continue
            held = day_idx.get(day, 0) - day_idx.get(p["entry_day"], 0)
            if held <= 0:
                continue
            pv = mid[-1, j]
            if not np.isfinite(pv):
                continue
            ldn = round(p["prev_close"] * (1 - limit_pct(sym)), 2) if np.isfinite(p["prev_close"]) else np.nan
            if np.isfinite(ldn) and pv <= ldn + 0.01:
                continue
            broke = pv < p["entry_low"]
            stop = pv <= p["entry_px"] * (1 - args.stop)
            if broke or stop or held >= args.hold_days:
                sell = pv * (1 - spr[-1, j] / 2) if np.isfinite(spr[-1, j]) else pv
                proceeds = sell * p["qty"]; fee = fees_sell(proceeds)
                cash += proceeds - fee
                trades.append({"day": day, "symbol": sym, "entry_day": p["entry_day"],
                               "entry_px": p["entry_px"], "exit_px": sell, "qty": p["qty"],
                               "pnl": proceeds - fee - p["entry_px"] * p["qty"] - p["entry_fee"],
                               "fee": fee + p["entry_fee"], "held": held,
                               "reason": "broke" if broke else ("stop" if stop else "time")})
                del pos[sym]

        # ---- entries ----
        for i in range(len(tmins)):
            t = int(tmins[i])
            if not (15 <= t <= 220) or len(pos) >= args.max_pos:
                continue
            invest = sum(p["qty"] * mid[-1, sidx[s]] for s, p in pos.items()
                         if s in sidx and np.isfinite(mid[-1, sidx[s]]))
            if invest >= target:
                continue
            ok = ((p5[i] <= args.pos500_max) & (day_ret[i] <= args.day_ret_max)
                  & (xr5[i] > 0) & np.isfinite(mid[i]) & (mid[i] > 0))
            if piv_l is not None:
                try:
                    lr = piv_l.loc[t].reindex(syms).to_numpy(float)
                    sr_ = piv_s.loc[t].reindex(syms).to_numpy(float)
                    ok &= (lr > 0) & (sr_ < 0)
                except KeyError:
                    pass
            cand = np.where(ok)[0]
            if not len(cand):
                continue
            order = cand[np.argsort(-xr5[i, cand])]
            for j in order[:max(0, args.max_pos - len(pos))]:
                sym = syms[j]
                if sym in pos or sym.upper() in stset.get(day, ()):
                    continue
                if np.isfinite(prevc[j]) and mid[i, j] >= round(prevc[j] * (1 + limit_pct(sym)), 2) - 0.01:
                    continue
                buy = mid[i, j] * (1 + spr[i, j] / 2) if np.isfinite(spr[i, j]) else mid[i, j]
                qty = np.floor(min(budget, max(target - invest, 0), cash) / buy / 100) * 100
                if qty < 100:
                    continue
                notional = buy * qty; fee = fees_buy(notional)
                if notional + fee > cash:
                    continue
                cash -= notional + fee
                low_today = np.nanmin(mid[:i + 1, j])  # low so far, not the future
                pos[sym] = {"qty": qty, "entry_px": buy, "entry_day": day, "entry_fee": fee,
                            "prev_close": prevc[j], "entry_low": low_today}
                invest += notional

        mv = sum(p["qty"] * (mid[-1, sidx[s]] if s in sidx and np.isfinite(mid[-1, sidx[s]])
                             else p["entry_px"]) for s, p in pos.items())
        eq = cash + mv
        daily.append({"day": day, "pressure": pres, "mult": mult, "pos": len(pos),
                      "cash": cash, "mv": mv, "equity": eq, "ret": eq / args.capital - 1})
        print(f"  [{day}] pressure={pres:5.1f} mult={mult:.1f} pos={len(pos)} "
              f"eq={eq:,.0f} ({eq/args.capital-1:+.2%})", flush=True)

    d = pd.DataFrame(daily); tr = pd.DataFrame(trades)
    print(f"\n[result] final={d.equity.iloc[-1]:,.0f} ret={d.equity.iloc[-1]/args.capital-1:+.2%} "
          f"mdd={(d.equity/d.equity.cummax()-1).min():.2%} trades={len(tr)}")
    if len(tr):
        print(f"[trades] win={(tr.pnl>0).mean():.0%} avg={tr.pnl.mean():,.0f} "
              f"fees={tr.fee.sum():,.0f} held={tr.held.mean():.1f}d "
              f"reasons={tr.reason.value_counts().to_dict()}")
    d.to_csv(f"{args.panel}/bf_daily.csv", index=False)
    if len(tr):
        tr.to_csv(f"{args.panel}/bf_trades.csv", index=False)


if __name__ == "__main__":
    main()
