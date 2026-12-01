#!/usr/bin/env python3
"""Three-cycle system: long -> medium -> short.

Long cycle (previous close): 500-day range position, 60-day MA slope, distance
to MA120. Decides whether a name is structurally eligible at all.

Medium cycle (previous close): the layered daily score from v2_daily_score
(reversal/position, liquidity, volatility, valuation, chip). The Top 500 of
that score is the day's universe.

Short cycle (intraday, 1 minute): inside the eligible universe, buy names that
are down on the day and turning up (day_ret <= -1.5%, 5-min relative return
> 0, net active buying > 0); sell from the next session when the name is up on
the day (day_ret >= +1.5%), on a -5% stop, or after N sessions.

Market gate: no new entries if breadth at 10:00 is below the threshold.
"""
from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="/out/panel_2026")
    ap.add_argument("--score", default="/out/panel_2026/daily_score.parquet")
    ap.add_argument("--start", default="20261008")
    ap.add_argument("--end", default="20261021")
    ap.add_argument("--capital", type=float, default=500_000)
    ap.add_argument("--max-pos", type=int, default=40)
    ap.add_argument("--watch-pool", type=int, default=120)
    ap.add_argument("--passive-buy", action="store_true")
    ap.add_argument("--fill-window", type=int, default=5)
    ap.add_argument("--fill-start", type=int, default=0,
                    help="first minute (relative to the signal) a passive order may fill; "
                         "1 = next minute, i.e. no same-minute fill")
    ap.add_argument("--strict-fill", action="store_true",
                    help="require the price to trade THROUGH the limit (lo < lim), not just touch")
    ap.add_argument("--size-by-score", action="store_true",
                    help="position budget scales with the daily score percentile")
    ap.add_argument("--size-strength", type=float, default=-999.0,
                    help="size multiplier = 1 + k*(2*pct-1) within the watch pool; "
                         "k=0.2 -> 0.8..1.2, k=0.5 -> 0.5..1.5 (overrides --size-by-score)")
    ap.add_argument("--hold-days", type=int, default=3)
    ap.add_argument("--stop", type=float, default=0.05)
    ap.add_argument("--buy-dip", type=float, default=-0.015)
    ap.add_argument("--entry-pct-max", type=float, default=1.01,
                    help="only buy when price sits in the bottom X of the day's range so far")
    ap.add_argument("--sell-rise", type=float, default=0.015)
    ap.add_argument("--exit-breadth", type=float, default=-1.0,
                    help="sell on close if market breadth is below this")
    ap.add_argument("--vol-size", action="store_true",
                    help="size positions inversely to 20-day volatility")
    ap.add_argument("--target-vol", type=float, default=0.025)
    ap.add_argument("--false-break", default="",
                    help="require a reclaimed breakdown at this level: ma20 | lo20 | ma60")
    ap.add_argument("--fall-table", default="/out/fall_model_pit.parquet")
    ap.add_argument("--max-fall-score", type=float, default=1e9,
                    help="skip entries whose fall score is above this")
    ap.add_argument("--avoid-table", default="",
                    help="parquet with day,symbol pairs to skip at entry "
                         "(e.g. the BOLL-S blow-off list)")
    ap.add_argument("--exit-avoid-table", default="",
                    help="parquet with day,symbol pairs; sell at the close when the "
                         "held name is in the set today")
    ap.add_argument("--exit-fall-score", type=float, default=1e9,
                    help="sell at the close when the fall score is above this")
    ap.add_argument("--edge-lookback", type=int, default=0,
                    help="stop new entries when the system's own last-N-day return is below --edge-min")
    ap.add_argument("--edge-min", type=float, default=0.0)
    ap.add_argument("--regime-table", default="/out/market_bocpd.parquet")
    ap.add_argument("--max-vol-pace", type=float, default=1e9,
                    help="entry requires cumulative volume pace <= this x the 20-day average")
    ap.add_argument("--min-age", type=int, default=-1)
    ap.add_argument("--max-age", type=int, default=10**9)
    ap.add_argument("--avoid-false-breakout", action="store_true",
                    help="skip names that poked above the 20-day high and fell back")
    ap.add_argument("--min-bounce", type=float, default=-1.0,
                    help="require x_ret5 >= this at entry")
    ap.add_argument("--day-filter", type=float, default=0.45)
    ap.add_argument("--day-gate-file", default="",
                    help="parquet/csv with columns day,gate (0/1); ANDed into the day gate")
    ap.add_argument("--day-size-file", default="",
                    help="parquet/csv with columns day,pct (0-1); position size = 0.5 + pct")
    ap.add_argument("--pos500-lo", type=float, default=0.10)
    ap.add_argument("--pos500-hi", type=float, default=0.85)
    ap.add_argument("--slope-min", type=float, default=-0.08)
    ap.add_argument("--ma120-min", type=float, default=-0.15)
    ap.add_argument("--st", default="/data/quantdb/2_base_sector/st_pit/st_pit.parquet")
    ap.add_argument("--regime", default="/out/market_regime.parquet")
    ap.add_argument("--crisis-ew5", type=float, default=-1.0,
                    help="no new entries when the prior 5-day EW return is below this")
    args = ap.parse_args()

    ext_gate: dict[str, int] = {}
    if args.day_gate_file:
        if args.day_gate_file.endswith(".parquet"):
            gg = pd.read_parquet(args.day_gate_file)
        else:
            gg = pd.read_csv(args.day_gate_file, dtype={"day": str})
        ext_gate = {str(d): int(g) for d, g in zip(gg.day, gg.gate)}
    day_size: dict[str, float] = {}
    if args.day_size_file:
        if args.day_size_file.endswith(".parquet"):
            ss = pd.read_parquet(args.day_size_file)
        else:
            ss = pd.read_csv(args.day_size_file, dtype={"day": str})
        day_size = {str(d): float(p) for d, p in zip(ss.day, ss.pct)}

    files = [f for f in sorted(glob.glob(f"{args.panel}/date=*.parquet"))
             if args.start <= os.path.basename(f)[5:13] <= args.end]
    days = [os.path.basename(f)[5:13] for f in files]
    day_idx = {d: i for i, d in enumerate(days)}
    pc = pd.read_parquet(f"{args.panel}/prevclose.parquet").set_index(["day", "symbol"])["prev_close"]
    sc = pd.read_parquet(args.score)
    sc = sc[sc.day.between(args.start, args.end)]
    # tradable universe = names with intraday data; the score itself is
    # computed on the whole market, so this only limits what we can watch.
    panel_uni = {}
    for f in files:
        dd = os.path.basename(f)[5:13]
        q = pd.read_parquet(f, columns=["symbol", "qualified"])
        panel_uni[dd] = set(q[q.qualified == 1].symbol.unique())
    med = {}
    for d, g in sc.groupby("day", sort=False):
        g = g[(g.pos500.between(args.pos500_lo, args.pos500_hi)) &
              (g.slope60 >= args.slope_min) &
              (g.get("dist_ma120", pd.Series(0, index=g.index)) >= args.ma120_min)]
        g = g[g.symbol.isin(panel_uni.get(d, set()))].sort_values("rank")
        med[d] = set(g.head(args.watch_pool).symbol)
    reg = {}
    if args.regime and os.path.exists(args.regime):
        rg = pd.read_parquet(args.regime).set_index("day")["ew5"].to_dict()
        reg = rg
    fall = {}
    if args.fall_table and os.path.exists(args.fall_table):
        ft = pd.read_parquet(args.fall_table, columns=["day", "symbol", "fall_score"])
        fall = dict(zip(zip(ft.day, ft.symbol), ft.fall_score))
    avoid = set()
    if args.avoid_table and os.path.exists(args.avoid_table):
        av = pd.read_parquet(args.avoid_table)
        avoid = set(zip(av.day.astype(str), av.symbol))
    exit_avoid = set()
    if args.exit_avoid_table and os.path.exists(args.exit_avoid_table):
        ea = pd.read_parquet(args.exit_avoid_table)
        exit_avoid = set(zip(ea.day.astype(str), ea.symbol))
    rage = {}
    if args.regime_table and os.path.exists(args.regime_table):
        rg = pd.read_parquet(args.regime_table)
        rage = dict(zip(rg.day, rg.regime_age))
    spct = {}
    if args.size_by_score or args.size_strength > -900:
        # The watch pool is "long-cycle filter first, then head(watch_pool)", so a
        # name in the pool can have a market-wide rank well past watch_pool.
        # Define the percentile by the rank inside the intended pool instead:
        # rank 0 -> 1.0, rank >= watch_pool-1 -> 0.0.
        W = max(2, args.watch_pool)
        q = sc.dropna(subset=["rank"])
        for d, sym, rk in zip(q.day, q.symbol, q["rank"]):
            spct[(d, sym)] = float(max(0.0, 1.0 - min(float(rk), W - 1.0) / (W - 1.0)))
    stset = {}
    if os.path.exists(args.st):
        st = pd.read_parquet(args.st); st["day"] = st.time.astype(int).astype(str)
        stset = {d: set(g.symbol.str.upper()) for d, g in st[st.is_st.astype(bool)].groupby("day")}
    print(f"[sim] days={len(days)} eligible/day=" +
          str({d: len(med.get(d, ())) for d in days}), flush=True)

    cash = args.capital
    pos, trades, daily = {}, [], []
    edge_hist = []
    prev_eq = args.capital
    budget = args.capital / args.max_pos

    for f in files:
        day = os.path.basename(f)[5:13]
        pn = pd.read_parquet(f)
        pn = pn[pn.qualified == 1]
        allowed = med.get(day, set())
        if not allowed:
            print(f"  [{day}] no eligible names", flush=True)
            continue
        pn = pn[pn.symbol.isin(allowed)]
        pamt = pn.pivot(index="tmin", columns="symbol", values="amt5")
        pstd = pn.pivot(index="tmin", columns="symbol", values="std20")
        p_dm20 = pn.pivot(index="tmin", columns="symbol", values="dist_ma20")
        p_dm60 = pn.pivot(index="tmin", columns="symbol", values="dist_ma60")
        p_dl20 = pn.pivot(index="tmin", columns="symbol", values="dist_lo20")
        p_dh20 = pn.pivot(index="tmin", columns="symbol", values="dist_hi20")
        plo = pn.pivot(index="tmin", columns="symbol", values="lo")
        plo = pn.pivot(index="tmin", columns="symbol", values="lo")
        pm = pn.pivot(index="tmin", columns="symbol", values="mid")
        ps = pn.pivot(index="tmin", columns="symbol", values="spread")
        px5 = pn.pivot(index="tmin", columns="symbol", values="x_ret5")
        pn6 = pn.pivot(index="tmin", columns="symbol", values="net60s")
        mid = pm.to_numpy(float); spr = ps.to_numpy(float)
        lo = plo.to_numpy(float)
        std20 = pstd.to_numpy(float)
        amt5v = pamt.to_numpy(float)
        cumamt = np.nancumsum(np.nan_to_num(amt5v, nan=0.0) / 5.0, axis=0)
        amt20v = pn.pivot(index="tmin", columns="symbol", values="amt20").to_numpy(float)
        depthv = pn.pivot(index="tmin", columns="symbol", values="depth").to_numpy(float)
        dm20 = p_dm20.to_numpy(float); dm60 = p_dm60.to_numpy(float)
        dl20 = p_dl20.to_numpy(float); dh20 = p_dh20.to_numpy(float)
        lo = plo.to_numpy(float)
        xr5 = px5.to_numpy(float); net6 = pn6.to_numpy(float)
        tmins = pm.index.to_numpy(); syms = np.array(pm.columns)
        sidx = {s: j for j, s in enumerate(syms)}
        prevc = np.array([pc.get((day, s), np.nan) for s in syms])
        pv2 = prevc[None, :]
        lvl_ma20 = pv2 / (1 + dm20); lvl_ma60 = pv2 / (1 + dm60)
        lvl_lo20 = pv2 / (1 + dl20); lvl_hi20 = pv2 / (1 + dh20)
        dret = mid / prevc[None, :] - 1
        safe = np.where(np.isfinite(mid), mid, np.inf)
        cummin = np.fmin.accumulate(safe, axis=0)
        cummax = np.fmax.accumulate(np.where(np.isfinite(mid), mid, -np.inf), axis=0)
        rng = np.maximum(cummax - cummin, 1e-9)
        pos_in_range = (mid - cummin) / rng
        k30 = np.where(tmins >= 30)[0]
        b30 = float(np.nanmean(mid[k30[0]] > prevc)) if len(k30) else 0.5
        day_ok = b30 >= args.day_filter
        if ext_gate and not ext_gate.get(day, 0):
            day_ok = False
        if args.min_age >= 0 or args.max_age < 10**9:
            ag = rage.get(day, None)
            if ag is not None and not (args.min_age <= ag <= args.max_age):
                day_ok = False
        if args.crisis_ew5 > -1:
            prev_day = days[max(0, day_idx[day] - 1)]
            ew5 = reg.get(prev_day, None)
            if ew5 is not None and ew5 < args.crisis_ew5:
                day_ok = False

        # exits (T+1, up on the day / stop / time)
        for sym in list(pos.keys()):
            p = pos[sym]
            j = sidx.get(sym)
            if j is None:
                continue
            held = day_idx[day] - day_idx.get(p["entry_day"], 0)
            if held <= 0:
                continue
            pv = mid[-1, j]
            if not np.isfinite(pv):
                continue
            ldn = round(p["prev_close"] * (1 - limit_pct(sym)), 2) if np.isfinite(p["prev_close"]) else np.nan
            if np.isfinite(ldn) and pv <= ldn + 0.01:
                continue
            up = dret[-1, j] >= args.sell_rise
            stop = pv <= p["entry_px"] * (1 - args.stop)
            weak = False
            if args.exit_breadth > 0:
                bclose = float(np.nanmean(mid[-1] > prevc))
                weak = bclose < args.exit_breadth
            fsc = fall.get((day, sym), np.nan)
            ffall = np.isfinite(fsc) and fsc >= args.exit_fall_score
            sf = bool(exit_avoid) and (day, sym) in exit_avoid
            if up or stop or weak or ffall or sf or held >= args.hold_days:
                sell = pv * (1 - spr[-1, j] / 2) if np.isfinite(spr[-1, j]) else pv
                proceeds = sell * p["qty"]; fee = fees_sell(proceeds)
                cash += proceeds - fee
                trades.append({"day": day, "symbol": sym, "entry_day": p["entry_day"],
                               "entry_px": p["entry_px"], "exit_px": sell, "qty": p["qty"],
                               "pnl": proceeds - fee - p["entry_px"] * p["qty"] - p["entry_fee"],
                               "fee": fee + p["entry_fee"], "held": held,
                               "entry_tmin": p.get("entry_tmin"),
                               "entry_amt5": p.get("entry_amt5"),
                               "entry_depth": p.get("entry_depth"),
                               "entry_spr": p.get("entry_spr"),
                               "reason": "up" if up else ("fall" if ffall else
                                         ("s" if sf else
                                         ("weak" if weak else
                                         ("stop" if stop else "time"))))})
                del pos[sym]

        if args.edge_lookback > 0 and len(edge_hist) >= args.edge_lookback:
            er = float(np.prod([1 + r for r in edge_hist[-args.edge_lookback:]]) - 1)
            if er < args.edge_min:
                day_ok = False
        if day_ok:
            for i in range(len(tmins)):
                t = int(tmins[i])
                if not (15 <= t <= 225) or len(pos) >= args.max_pos:
                    continue
                lvl = None
                if args.false_break == "ma20":
                    lvl = lvl_ma20[i]
                elif args.false_break == "ma60":
                    lvl = lvl_ma60[i]
                elif args.false_break == "lo20":
                    lvl = lvl_lo20[i]
                ok = ((dret[i] <= args.buy_dip)
                      & (xr5[i] > max(0.0, args.min_bounce)) & (net6[i] > 0)
                      & (pos_in_range[i] <= args.entry_pct_max)
                      & np.isfinite(mid[i]) & (mid[i] > 0))
                if lvl is not None:
                    ok &= (cummin[i] <= lvl) & (mid[i] > lvl) & np.isfinite(lvl)
                if args.max_vol_pace < 1e8:
                    frac = max(t, 1) / 240.0
                    base = amt20v[i] * 1e4 * frac
                    pace = cumamt[i] / np.where(base > 0, base, np.nan)
                    ok &= np.isfinite(pace) & (pace <= args.max_vol_pace)
                if args.avoid_false_breakout:
                    ok &= ~((cummax[i] >= lvl_hi20[i]) & (mid[i] < lvl_hi20[i]))
                cand = np.where(ok)[0]
                if not len(cand):
                    continue
                order = cand[np.argsort(dret[i, cand])]  # deepest dip first
                for j in order[:max(0, args.max_pos - len(pos))]:
                    sym = syms[j]
                    if sym in pos or sym.upper() in stset.get(day, ()):
                        continue
                    if fall.get((day, sym), 0.0) > args.max_fall_score:
                        continue
                    if avoid and (day, sym) in avoid:
                        continue
                    if np.isfinite(prevc[j]) and mid[i, j] >= round(prevc[j] * (1 + limit_pct(sym)), 2) - 0.01:
                        continue
                    if args.passive_buy:
                        lim = mid[i, j]
                        start = i + args.fill_start
                        win = range(start, min(start + args.fill_window + 1, len(tmins)))
                        if args.strict_fill:
                            ok = any(np.isfinite(lo[k, j]) and lo[k, j] < lim for k in win)
                        else:
                            ok = any(np.isfinite(lo[k, j]) and lo[k, j] <= lim for k in win)
                        if not ok:
                            continue
                        buy = lim
                    else:
                        buy = mid[i, j] * (1 + spr[i, j] / 2) if np.isfinite(spr[i, j]) else mid[i, j]
                    mult = 1.0
                    if args.vol_size and np.isfinite(std20[i, j]) and std20[i, j] > 0:
                        mult = float(np.clip(args.target_vol / std20[i, j], 0.5, 2.0))
                    if args.size_strength > -900:
                        p = spct.get((day, sym), 0.5)
                        mult *= max(0.2, 1.0 + args.size_strength * (2 * p - 1))
                    elif args.size_by_score:
                        mult *= 0.5 + 1.5 * spct.get((day, sym), 0.5)
                    if day_size:
                        mult = mult * (0.5 + day_size.get(day, 0.5))
                    qty = np.floor(min(budget * mult, cash) / buy / 100) * 100
                    if qty < 100:
                        continue
                    notional = buy * qty; fee = fees_buy(notional)
                    if notional + fee > cash:
                        continue
                    cash -= notional + fee
                    pos[sym] = {"qty": qty, "entry_px": buy, "entry_day": day,
                                "entry_fee": fee, "prev_close": prevc[j],
                                "entry_tmin": int(tmins[i]),
                                "entry_amt5": float(amt5v[i, j]) if np.isfinite(amt5v[i, j]) else float("nan"),
                                "entry_depth": float(depthv[i, j]) if np.isfinite(depthv[i, j]) else float("nan"),
                                "entry_spr": float(spr[i, j]) if np.isfinite(spr[i, j]) else float("nan")}
        mv = sum(p["qty"] * (mid[-1, sidx[s]] if s in sidx and np.isfinite(mid[-1, sidx[s]])
                             else p["entry_px"]) for s, p in pos.items())
        eq = cash + mv
        edge_hist.append(eq / prev_eq - 1 if prev_eq > 0 else 0.0)
        prev_eq = eq
        daily.append({"day": day, "breadth": b30, "pos": len(pos), "cash": cash,
                      "mv": mv, "equity": eq, "ret": eq / args.capital - 1,
                      "mv_ratio": mv / eq if eq > 0 else 0.0})
        print(f"  [{day}] b30={b30:.2f} pos={len(pos)} eq={eq:,.0f} "
              f"({eq/args.capital-1:+.2%})", flush=True)

    d = pd.DataFrame(daily); tr = pd.DataFrame(trades)
    print(f"\n[result] final={d.equity.iloc[-1]:,.0f} ret={d.equity.iloc[-1]/args.capital-1:+.2%} "
          f"mdd={(d.equity/d.equity.cummax()-1).min():.2%} trades={len(tr)}")
    if len(tr):
        print(f"[trades] win={(tr.pnl>0).mean():.0%} avg={tr.pnl.mean():,.0f} "
              f"fees={tr.fee.sum():,.0f} held={tr.held.mean():.1f}d "
              f"reasons={tr.reason.value_counts().to_dict()}")
    d.to_csv(f"{args.panel}/cyc_daily.csv", index=False)
    if len(tr):
        tr.to_csv(f"{args.panel}/cyc_trades.csv", index=False)


if __name__ == "__main__":
    main()
