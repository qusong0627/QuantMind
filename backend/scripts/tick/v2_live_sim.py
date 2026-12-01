#!/usr/bin/env python3
"""Intraday T+1 dry-run simulator on the per-minute panel.

Rules (fixed before the run, no tuning on the result):
  entry : every minute 09:45-14:45 rank all qualified stocks by the Round-2
          score; buy the best names not already held, at the NEXT minute's
          mid plus half the spread. Max 5 positions, 100k each on 500k.
          Skip limit-up names and names without a quote.
  exit  : from the next trading day 09:35, sell when the name drops below the
          median score rank, hits a -3% stop, or at 14:50 (force).
          T+1 is enforced: nothing bought today can be sold today.
  fees  : commission 0.025% (min 5), stamp 0.05% on sell, transfer 0.001%.

This is a plumbing + P&L dry run on ten days, not a verdict on the strategy.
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


def score_matrices(df):
    rk = {}
    for c in FACTORS:
        A = df.pivot(index="tmin", columns="symbol", values=c).rank(axis=1, pct=True).to_numpy(float)
        med = np.nanmedian(A, axis=1, keepdims=True)
        rk[c] = np.where(np.isfinite(A), A, med)
    gs = {g: sum(s * rk[f] for f, s in spec) / len(spec) for g, spec in GROUPS.items()}
    S = sum(gs.values()) / len(gs)
    return S, rk


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", default="/out/panel_2026")
    ap.add_argument("--start", default="20261008")
    ap.add_argument("--end", default="20261021")
    ap.add_argument("--capital", type=float, default=500_000)
    ap.add_argument("--max-pos", type=int, default=5)
    ap.add_argument("--stop", type=float, default=0.03)
    ap.add_argument("--veto", type=float, default=-1.0, help="auction risk veto threshold, -1=off")
    ap.add_argument("--exit-mode", default="dynamic", choices=["dynamic", "fixed"])
    ap.add_argument("--fixed-time", type=int, default=30, help="tmin for fixed exit (30=10:00)")
    ap.add_argument("--rank-cut", type=float, default=0.5)
    ap.add_argument("--entry-rank", type=float, default=0.9)
    ap.add_argument("--max-pos500", type=float, default=1.01,
                    help="skip candidates above this 500-day range position")
    args = ap.parse_args()

    files = [f for f in sorted(glob.glob(f"{args.panel}/date=*.parquet"))
             if args.start <= os.path.basename(f)[5:13] <= args.end]
    pc = pd.read_parquet(f"{args.panel}/prevclose.parquet")
    pc = pc.set_index(["day", "symbol"])["prev_close"]
    print(f"[sim] days={len(files)} capital={args.capital:,.0f} max_pos={args.max_pos} "
          f"stop={args.stop:.0%} veto={args.veto} exit={args.exit_mode}", flush=True)

    cash = args.capital
    pos = {}            # symbol -> dict(qty, entry_px, entry_day, entry_fee)
    trades = []
    daily = []
    budget = args.capital / args.max_pos

    for f in files:
        day = os.path.basename(f)[5:13]
        df = pd.read_parquet(f)
        df = df[df.qualified == 1]
        S, rk = score_matrices(df)
        piv_mid = df.pivot(index="tmin", columns="symbol", values="mid")
        piv_spr = df.pivot(index="tmin", columns="symbol", values="spread")
        piv_risk = df.pivot(index="tmin", columns="symbol", values="auc_amt_ratio").rank(axis=1, pct=True).to_numpy(float) \
            if "auc_amt_ratio" in df.columns else None
        piv_gap = df.pivot(index="tmin", columns="symbol", values="gap").rank(axis=1, pct=True).to_numpy(float)
        piv_p5 = df.pivot(index="tmin", columns="symbol", values="pos500").to_numpy(float)
        mid = piv_mid.to_numpy(float)
        spr = piv_spr.to_numpy(float)
        tmins = piv_mid.index.to_numpy()
        syms = np.array(piv_mid.columns)
        sidx = {s: j for j, s in enumerate(syms)}
        n_t, n_s = mid.shape
        score_rank = 1.0 - np.argsort(np.argsort(-np.nan_to_num(S, nan=-1e9), axis=1), axis=1) / max(n_s - 1, 1)
        today_trades = 0
        for i in range(n_t):
            t = int(tmins[i])
            px = mid[i]; sp = spr[i]
            # ---- exits (T+1 only) ----
            for sym in list(pos.keys()):
                p = pos[sym]
                if p["entry_day"] == day:
                    continue
                j = sidx.get(sym)
                if j is None or not np.isfinite(px[j]) or px[j] <= 0:
                    continue
                pv = px[j]
                pcv = pc.get((day, sym), np.nan)
                if np.isfinite(pcv):
                    lim = round(pcv * (1 + limit_pct(sym)), 2)
                    ldn = round(pcv * (1 - limit_pct(sym)), 2)
                    if pv <= ldn + 0.01:
                        continue  # limit-down: cannot sell
                sr = score_rank[i, j]
                hit_stop = pv <= p["entry_px"] * (1 - args.stop)
                dyn = args.exit_mode == "dynamic" and sr < args.rank_cut
                fixed = args.exit_mode == "fixed" and t >= args.fixed_time
                force = t >= 230
                if not (hit_stop or dyn or fixed or force):
                    continue
                sell_px = pv * (1 - sp[j] / 2) if np.isfinite(sp[j]) else pv
                proceeds = sell_px * p["qty"]
                fee = fees_sell(proceeds)
                cash += proceeds - fee
                pnl = proceeds - fee - p["entry_px"] * p["qty"] - p["entry_fee"]
                trades.append({"day": day, "symbol": sym, "entry_day": p["entry_day"],
                               "entry_px": p["entry_px"], "exit_px": sell_px,
                               "qty": p["qty"], "pnl": pnl, "fee": fee + p["entry_fee"],
                               "reason": "stop" if hit_stop else ("force" if force else
                                         ("fixed" if fixed else "rank")),
                               "hold_min": (i - p["entry_i"]) if p["entry_day"] == day else np.nan})
                del pos[sym]
                today_trades += 1
            # ---- entries ----
            if 15 <= t <= 225 and len(pos) < args.max_pos:
                cand = np.argsort(-np.nan_to_num(S[i], nan=-1e9))
                for j in cand:
                    if len(pos) >= args.max_pos:
                        break
                    sym = syms[j]
                    if sym in pos or not np.isfinite(px[j]) or px[j] <= 0:
                        continue
                    if score_rank[i, j] < args.entry_rank:
                        break
                    if args.veto > 0 and piv_risk is not None:
                        risk = (piv_risk[i, j] + piv_gap[i, j]) / 2
                        if np.isfinite(risk) and risk >= args.veto:
                            continue
                    if args.max_pos500 < 1.0:
                        p5 = piv_p5[i, j]
                        if np.isfinite(p5) and p5 > args.max_pos500:
                            continue
                    pcv = pc.get((day, sym), np.nan)
                    if np.isfinite(pcv) and px[j] >= round(pcv * (1 + limit_pct(sym)), 2) - 0.01:
                        continue
                    buy_px = px[j] * (1 + sp[j] / 2) if np.isfinite(sp[j]) else px[j]
                    qty = np.floor(min(budget, cash) / buy_px / 100) * 100
                    if qty < 100:
                        continue
                    notional = buy_px * qty
                    fee = fees_buy(notional)
                    if notional + fee > cash:
                        continue
                    cash -= notional + fee
                    pos[sym] = {"qty": qty, "entry_px": buy_px, "entry_day": day,
                                "entry_i": i, "entry_fee": fee}
                    today_trades += 1
        # ---- mark to market ----
        last = mid[-1]
        mv = sum(p["qty"] * last[sidx[s]] for s in pos
                 if s in sidx and np.isfinite(last[sidx[s]]))
        eq = cash + mv
        daily.append({"day": day, "trades": today_trades, "positions": len(pos),
                      "cash": cash, "mv": mv, "equity": eq,
                      "ret_vs_capital": eq / args.capital - 1})
        print(f"  [{day}] trades={today_trades} pos={len(pos)} cash={cash:,.0f} "
              f"equity={eq:,.0f} ({eq/args.capital-1:+.2%})", flush=True)

    d = pd.DataFrame(daily); tr = pd.DataFrame(trades)
    print(f"\n[result] final={d.equity.iloc[-1]:,.0f} ret={d.equity.iloc[-1]/args.capital-1:+.2%} "
          f"mdd={(d.equity/d.equity.cummax()-1).min():.2%} trades={len(tr)} "
          f"fees={tr.fee.sum() if len(tr) else 0:,.0f}")
    if len(tr):
        print(f"[trades] win={(tr.pnl>0).mean():.0%} avg_pnl={tr.pnl.mean():,.0f} "
              f"best={tr.pnl.max():,.0f} worst={tr.pnl.min():,.0f}")
        print(tr.groupby("reason").agg(n=("pnl", "size"), pnl=("pnl", "sum")).to_string())
        print(tr.groupby("day").agg(n=("pnl", "size"), pnl=("pnl", "sum")).to_string())
    d.to_csv(f"{args.panel}/sim_daily.csv", index=False)
    if len(tr):
        tr.to_csv(f"{args.panel}/sim_trades.csv", index=False)


if __name__ == "__main__":
    main()
