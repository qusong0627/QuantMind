#!/usr/bin/env python3
"""Pure model portfolio: top-N by score, 5-session holding period.

The three-cycle system adds an intraday dip filter on top of the model score.
This script strips that away and asks the simpler question: if you just buy the
model's top N and hold 5 sessions, what do you get? Then the same with the
entry/exit mechanics swapped for the system's (open execution, costs, limit
filters).

Variants
  overlap_daily : every day buy today's top-N, hold exactly 5 sessions, sell on
                  the 5th session's close. Steady state = 5 x N names, i.e.
                  "每天调仓、持有 5 日".
  rotate5       : every 5 sessions sell everything and rebuy the top-N.
  Both are run with two exits: sell at the 5th session's close, or at the 6th
  session's open (exactly 5 sessions of holding).
  Entry is always the next session's open from the score date (the score file
  is already PIT-shifted, so its day is tradable).

Costs: commission 0.025% + transfer 0.001% per side, stamp 0.05% on sells,
plus 0.05% slippage per side -> ~0.15% round trip.
"""
from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
ST = "/data/quantdb/2_base_sector/st_pit/st_pit.parquet"
ROLL = "/data/l2_study/rolling"


def load_daily(a, b):
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (a <= d <= b):
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "close", "amount"])
        x["day"] = d
        rows.append(x)
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    p = p.sort_values(["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["prev_close"] = g["close"].shift(1)
    return p


def load_scores(period_years):
    out = []
    for y in period_years:
        for tag in ("pit", "ens"):
            f = f"{ROLL}/m_score_{y}_{tag}.parquet"
            if os.path.exists(f):
                d = pd.read_parquet(f)[["day", "symbol", "m_score"]]
                d["score_tag"] = tag
                out.append(d)
    s = pd.concat(out, ignore_index=True)
    return s


def build_panel(a, b):
    px = load_daily(a, b)
    scores = load_scores(["2025", "2026"])
    # keep only the score actually used; caller filters by tag
    st = pd.read_parquet(ST)
    st["day"] = st.time.astype(int).astype(str)
    st = st[st.is_st.astype(bool)][["day", "symbol"]].drop_duplicates()
    px = px.merge(st.assign(_st=1), on=["day", "symbol"], how="left")
    px = px[px._st.isna()].drop(columns=["_st"])
    px = px[px.amount >= 3000]
    return px, scores


def simulate(px, score, topn, mode, exit_mode, capital=500_000):
    px = px.sort_values(["day", "symbol"], kind="mergesort")
    piv_o = px.pivot(index="day", columns="symbol", values="open")
    piv_c = px.pivot(index="day", columns="symbol", values="close")
    piv_pc = px.pivot(index="day", columns="symbol", values="prev_close")
    days = list(piv_o.index)
    dayset = {d: i for i, d in enumerate(days)}
    sc = score.set_index(["day", "symbol"]).m_score
    cost_side = 0.00076          # commission + transfer + slippage
    cost_sell = cost_side + 0.0005  # plus stamp duty

    cash = capital
    pos = {}          # symbol -> {qty, entry_i, cost}
    equity = []
    for i, day in enumerate(days):
        # ---- sells due today
        due = [s for s, p in pos.items() if i - p["entry_i"] >= 5]
        o_row = piv_o.loc[day]
        c_row = piv_c.loc[day]
        pc_row = piv_pc.loc[day]
        for s in due:
            if exit_mode == "close":
                px_out = c_row.get(s, np.nan)
            else:  # next open, i.e. the 6th session's open
                if i - pos[s]["entry_i"] < 6:
                    continue
                px_out = o_row.get(s, np.nan)
            if not np.isfinite(px_out) or px_out <= 0:
                continue
            p = pos.pop(s)
            cash += p["qty"] * px_out * (1 - cost_sell)
        # ---- buys
        if mode == "rotate5" and i % 5 != 0:
            cand = []
        else:
            sl = sc.loc[day] if day in sc.index.get_level_values(0) else None
            if sl is None:
                cand = []
            else:
                sl = sl.drop(index=[s for s in sl.index if s not in o_row.index],
                              errors="ignore")
                cand = sl.nlargest(topn).index
        if len(cand):
            slots = topn * (5 if mode == "overlap_daily" else 1) - len(pos)
            cand = [s for s in cand if s not in pos][:max(0, slots)]
            if cand:
                bufsz = capital / (topn * (5 if mode == "overlap_daily" else 1))
                for s in cand:
                    po = o_row.get(s, np.nan)
                    pc = pc_row.get(s, np.nan)
                    if not np.isfinite(po) or po <= 0 or not np.isfinite(pc):
                        continue
                    if po >= round(pc * 1.098, 2) - 0.01:   # limit-up open
                        continue
                    spend = min(bufsz, cash / max(1, len(cand)))
                    qty = np.floor(spend / po / 100) * 100
                    if qty < 100:
                        continue
                    cash -= qty * po * (1 + cost_side)
                    pos[s] = {"qty": qty, "entry_i": i, "last_px": po}
        mv = 0.0
        for s, p in pos.items():
            c = c_row.get(s, np.nan)
            if np.isfinite(c) and c > 0:
                p["last_px"] = c
            mv += p["qty"] * p.get("last_px", 0.0)
        equity.append({"day": day, "equity": cash + mv, "n": len(pos)})
    e = pd.DataFrame(equity).set_index("day")
    e["ret"] = e.equity.pct_change()
    return e


def stats(e):
    r = e.ret.dropna()
    eq = e.equity
    ann = (eq.iloc[-1] / eq.iloc[0]) ** (250 / len(e)) - 1 if len(e) > 20 else np.nan
    return {"total": eq.iloc[-1] / eq.iloc[0] - 1, "ann": ann,
            "sharpe": r.mean() / r.std() * np.sqrt(250) if r.std() > 0 else np.nan,
            "mdd": (eq / eq.cummax() - 1).min(), "days": len(e),
            "avg_pos": e.n.mean()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20250401")
    ap.add_argument("--end", default="20261106")
    ap.add_argument("--topn", type=int, default=20)
    ap.add_argument("--tag", default="ens", choices=["pit", "ens"])
    args = ap.parse_args()
    px, scores = build_panel(args.start, args.end)
    sc = scores[scores.score_tag == args.tag]
    print(f"[data] px rows={len(px)} score rows={len(sc)} tag={args.tag} "
          f"{sc.day.min()}~{sc.day.max()}", flush=True)
    rows = []
    for mode in ("overlap_daily", "rotate5"):
        for exit_mode in ("close", "open"):
            e = simulate(px, sc, args.topn, mode, exit_mode)
            s = stats(e)
            rows.append({"mode": mode, "exit": exit_mode, **s})
            print(f"  {mode:14s} exit={exit_mode:5s} 总收益{s['total']:+7.2%} "
                  f"折年{s['ann']:+7.2%} 夏普{s['sharpe']:5.2f} 回撤{s['mdd']:6.2%} "
                  f"持仓{e.n.mean():.0f}", flush=True)
    # benchmark
    m = px.groupby("day").apply(
        lambda z: (z.close / z.prev_close - 1).mean(), include_groups=False)
    print(f"\n[基准] 等权全市场同期 (1+r).prod-1 = {(1 + m.dropna()).prod() - 1:+.2%}")


if __name__ == "__main__":
    main()
