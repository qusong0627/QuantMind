#!/usr/bin/env python3
"""Supermarket dry-run: daily watch list -> intraday rotation, T+1, 500k.

Design (fixed before the run):
  1. pre-market : Top 500 by the daily heuristic score over the whole market
                  (if the watch list is missing, the L2 universe is used).
  2. intraday   : rank the tradable pool by the Round-2 30-minute score each
                  minute; buy the best names not already held.
  3. exposure   : scaled by market breadth (up-ratio among the pool):
                  >=0.60 -> 100%, 0.50-0.60 -> 70%, 0.40-0.50 -> 40%, else 15%.
  4. positions  : equal weight, target 40 names, hard cap 60, min lot 100.
  5. exit       : next day from 09:35, sell when the name falls below the
                  median score rank, hits -3%, or 14:50 force.
  6. fees       : commission 0.025% (min 5), stamp 0.05% sell, transfer 0.001%.
"""
from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

GROUPS = {
    "G1": [("x_ret1", -1), ("x_ret5", -1), ("x_ret15", -1), ("accel5", -1)],
    "G2": [("net1m", 1), ("net15s", 1), ("net60s", 1), ("pos_frac5", 1)],
    "G4": [("rec30", -1), ("dd30", -1)],
    "G5": [("imb1", 1), ("fresh", -1)],
}
FACTORS = sorted({f for v in GROUPS.values() for f, _ in v})
COMM, MIN_COMM, STAMP, TRANSFER = 0.00025, 5.0, 0.0005, 0.00001


def limit_pct(sym):
    s = sym.split(".")[0]
    if s.startswith(("300", "301", "688", "689")):
        return 0.20
    if s.startswith(("4", "8", "92")):
        return 0.30
    return 0.10


def fees_buy(n):
    return max(n * COMM, MIN_COMM) + n * TRANSFER


def fees_sell(n):
    return max(n * COMM, MIN_COMM) + n * STAMP + n * TRANSFER


def exposure_mult(b):
    if b >= 0.60:
        return 1.00
    if b >= 0.50:
        return 0.70
    if b >= 0.40:
        return 0.40
    return 0.15


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="/out/panel_2026")
    ap.add_argument("--watchlist", default="/out/panel_2026/watchlist.parquet")
    ap.add_argument("--st", default="/data/quantdb/2_base_sector/st_pit/st_pit.parquet")
    ap.add_argument("--start", default="20261008")
    ap.add_argument("--end", default="20261021")
    ap.add_argument("--capital", type=float, default=500_000)
    ap.add_argument("--target-pos", type=int, default=40)
    ap.add_argument("--max-pos", type=int, default=60)
    ap.add_argument("--stop", type=float, default=0.03)
    ap.add_argument("--entry-rank", type=float, default=0.80)
    ap.add_argument("--exit-rank", type=float, default=0.50)
    ap.add_argument("--fixed-exit", type=int, default=-1, help="tmin force exit, -1=14:50")
    ap.add_argument("--max-pos500", type=float, default=1.01,
                    help="only buy below this 500-day range position")
    ap.add_argument("--veto", type=float, default=-1.0, help="auction risk veto threshold")
    ap.add_argument("--day-filter", type=float, default=-1.0,
                    help="skip new entries if breadth at 10:00 is below this")
    ap.add_argument("--entry-start", type=int, default=15)
    args = ap.parse_args()

    files = [f for f in sorted(glob.glob(f"{args.panel}/date=*.parquet"))
             if args.start <= os.path.basename(f)[5:13] <= args.end]
    pc = pd.read_parquet(f"{args.panel}/prevclose.parquet").set_index(["day", "symbol"])["prev_close"]
    watch = {}
    if os.path.exists(args.watchlist):
        w = pd.read_parquet(args.watchlist)
        watch = {d: set(g.symbol) for d, g in w.groupby("day")}
    stset = {}
    if os.path.exists(args.st):
        st = pd.read_parquet(args.st)
        st["day"] = st.time.astype(int).astype(str)
        st = st[st.is_st.astype(bool)]
        stset = {d: set(g.symbol.str.upper()) for d, g in st.groupby("day")}
        print(f"[st] days={len(stset)}", flush=True)
    print(f"[sim] days={len(files)} watch_days={len(watch)} capital={args.capital:,.0f} "
          f"target={args.target_pos} cap={args.max_pos}", flush=True)

    cash = args.capital
    pos = {}
    trades, daily = [], []
    budget = args.capital / args.target_pos
    force_t = args.fixed_exit if args.fixed_exit >= 0 else 230

    for f in files:
        day = os.path.basename(f)[5:13]
        df = pd.read_parquet(f)
        df = df[df.qualified == 1]
        wset = watch.get(day) or set()
        if len(df) < 50:
            print(f"  [{day}] pool too small ({df.symbol.nunique()}), skipped", flush=True)
            continue
        rk = {}
        for c in FACTORS:
            A = df.pivot(index="tmin", columns="symbol", values=c).rank(axis=1, pct=True).to_numpy(float)
            med = np.nanmedian(A, axis=1, keepdims=True)
            rk[c] = np.where(np.isfinite(A), A, med)
        gs = {g: sum(s * rk[fc] for fc, s in spec) / len(spec) for g, spec in GROUPS.items()}
        S = sum(gs.values()) / len(gs)
        pp5 = df.pivot(index="tmin", columns="symbol", values="pos500").to_numpy(float) \
            if "pos500" in df.columns else None
        par = df.pivot(index="tmin", columns="symbol", values="auc_amt_ratio").rank(axis=1, pct=True).to_numpy(float) \
            if "auc_amt_ratio" in df.columns else None
        pg = df.pivot(index="tmin", columns="symbol", values="gap").rank(axis=1, pct=True).to_numpy(float)
        pm = df.pivot(index="tmin", columns="symbol", values="mid")
        ps = df.pivot(index="tmin", columns="symbol", values="spread")
        mid = pm.to_numpy(float); spr = ps.to_numpy(float)
        tmins = pm.index.to_numpy(); syms = np.array(pm.columns)
        sidx = {s: j for j, s in enumerate(syms)}
        n_t, n_s = mid.shape
        rank = 1.0 - np.argsort(np.argsort(-np.nan_to_num(S, nan=-1e9), axis=1), axis=1) / max(n_s - 1, 1)
        prevc = np.array([pc.get((day, s), np.nan) for s in syms])
        breadth = np.nanmean(mid > prevc[None, :], axis=1)
        day_ok = True
        if args.day_filter > 0:
            k30 = np.where(tmins >= 30)[0]
            if len(k30):
                b30 = float(np.nanmean(mid[k30[0]] > prevc))
                day_ok = b30 >= args.day_filter
                if not day_ok:
                    print(f"    [{day}] 10:00 breadth {b30:.3f} < {args.day_filter} -> no new buys", flush=True)
        recent = {}
        for i in range(n_t):
            t = int(tmins[i]); px = mid[i]; sp = spr[i]
            # exits
            for sym in list(pos.keys()):
                p = pos[sym]
                if p["entry_day"] == day:
                    continue
                j = sidx.get(sym)
                if j is None or not np.isfinite(px[j]) or px[j] <= 0:
                    continue
                pv = px[j]
                ldn = round(p["prev_close"] * (1 - limit_pct(sym)), 2) if np.isfinite(p["prev_close"]) else np.nan
                if np.isfinite(ldn) and pv <= ldn + 0.01:
                    continue
                sr = rank[i, j]
                hit = pv <= p["entry_px"] * (1 - args.stop)
                dyn = sr < args.exit_rank
                if not (hit or dyn or t >= force_t):
                    continue
                p["last_px"] = pv
                sell = pv * (1 - sp[j] / 2) if np.isfinite(sp[j]) else pv
                proceeds = sell * p["qty"]; fee = fees_sell(proceeds)
                cash += proceeds - fee
                trades.append({"day": day, "symbol": sym, "entry_day": p["entry_day"],
                               "entry_px": p["entry_px"], "exit_px": sell, "qty": p["qty"],
                               "pnl": proceeds - fee - p["entry_px"] * p["qty"] - p["entry_fee"],
                               "fee": fee + p["entry_fee"],
                               "reason": "stop" if hit else ("force" if t >= force_t else "rank")})
                del pos[sym]
            # entries
            mult = exposure_mult(float(breadth[i]) if np.isfinite(breadth[i]) else 0.5)
            target = args.capital * mult
            invested = sum(p["qty"] * (px[sidx[s]] if s in sidx and np.isfinite(px[sidx[s]])
                                       else p["last_px"]) for s, p in pos.items())
            if day_ok and args.entry_start <= t <= 225 and len(pos) < args.max_pos and invested < target:
                for j in np.argsort(-np.nan_to_num(S[i], nan=-1e9)):
                    if len(pos) >= args.max_pos or invested >= target:
                        break
                    sym = syms[j]
                    if wset and sym not in wset:
                        continue
                    if sym.upper() in stset.get(day, ()):
                        continue
                    if sym in pos or not np.isfinite(px[j]) or px[j] <= 0:
                        continue
                    if rank[i, j] < args.entry_rank:
                        break
                    if args.max_pos500 < 1.0 and pp5 is not None:
                        v5 = pp5[i, j]
                        if np.isfinite(v5) and v5 > args.max_pos500:
                            continue
                    if args.veto > 0 and par is not None:
                        rk2 = (par[i, j] + pg[i, j]) / 2
                        if np.isfinite(rk2) and rk2 >= args.veto:
                            continue
                    if np.isfinite(prevc[j]) and px[j] >= round(prevc[j] * (1 + limit_pct(sym)), 2) - 0.01:
                        continue
                    buy = px[j] * (1 + sp[j] / 2) if np.isfinite(sp[j]) else px[j]
                    qty = np.floor(min(budget, max(target - invested, 0), cash) / buy / 100) * 100
                    if qty < 100:
                        continue
                    notional = buy * qty; fee = fees_buy(notional)
                    if notional + fee > cash:
                        continue
                    cash -= notional + fee
                    pos[sym] = {"qty": qty, "entry_px": buy, "entry_day": day,
                                "entry_fee": fee, "prev_close": prevc[j],
                                "last_px": buy}
                    invested += notional
        last = mid[-1]
        for s, p in pos.items():
            j = sidx.get(s)
            if j is not None and np.isfinite(last[j]):
                p["last_px"] = last[j]
        mv = sum(p["qty"] * p["last_px"] for p in pos.values())
        eq = cash + mv
        daily.append({"day": day, "positions": len(pos), "cash": cash, "mv": mv,
                      "equity": eq, "ret": eq / args.capital - 1})
        print(f"  [{day}] pos={len(pos)} cash={cash:,.0f} mv={mv:,.0f} "
              f"eq={eq:,.0f} ({eq/args.capital-1:+.2%}) breadth={np.nanmean(breadth):.3f}",
              flush=True)

    d = pd.DataFrame(daily); tr = pd.DataFrame(trades)
    print(f"\n[result] final={d.equity.iloc[-1]:,.0f} ret={d.equity.iloc[-1]/args.capital-1:+.2%} "
          f"mdd={(d.equity/d.equity.cummax()-1).min():.2%} trades={len(tr)}")
    if len(tr):
        print(f"[trades] win={(tr.pnl>0).mean():.0%} avg={tr.pnl.mean():,.0f} "
              f"fees={tr.fee.sum():,.0f} reasons={tr.reason.value_counts().to_dict()}")
        print(tr.groupby("day").agg(n=("pnl", "size"), pnl=("pnl", "sum")).to_string())
    d.to_csv(f"{args.panel}/sm_daily.csv", index=False)
    if len(tr):
        tr.to_csv(f"{args.panel}/sm_trades.csv", index=False)


if __name__ == "__main__":
    main()
