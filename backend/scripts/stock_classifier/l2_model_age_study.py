#!/usr/bin/env python3
"""Model-age / retrain-cadence study for the L2 touch_120 model.

Question: how long does one trained model stay useful, and what does retraining
every N trading days buy versus never retraining?

Design
- Fixed model: trained once on `train_days` ending 2 trading days before the
  test span starts (so its last return label is realised before the first test
  day), then applied unchanged to every test day.
- Rolling model: retrained at the start of every block on the trailing
  `train_days` ending 2 trading days before the block (same boundary rule).
- Same test span, same features/labels/model params; only model age differs.

Two views are reported per block:
1. Classification: AUC + precision@5/10/20 on the 5-min labeled candidates.
2. Portfolio: 1-min scan, weak/14:50 exit, 20 x 5%, T+1, 0.3% round-trip cost,
   run as one continuous simulation so overnight positions carry across blocks.
"""
from __future__ import annotations

import argparse
import gc
import importlib.util
import json
import os
import time

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

SIM_PATH = "/app/backend/scripts/stock_classifier/l2_portfolio_sim.py"
spec = importlib.util.spec_from_file_location("sim", SIM_PATH)
sim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sim)
m = sim.m

OUT = "/tmp/l2_model_age_study.json"


def trading_days(start: str, end: str) -> list[str]:
    cal = m.cal_days()
    return [d for d in cal if start <= d <= end]


def window_ending(cal: list[str], day: str, n: int) -> list[str]:
    """n trading days ending at `day` (inclusive)."""
    i = cal.index(day)
    return cal[max(0, i - n + 1): i + 1]


def train(days: list[str], cal, inst, tag: str):
    t0 = time.time()
    clf, reg = sim.train_model(
        days, cal, inst, family="lgb", label_mode="touch120", ret_col="ret_1450"
    )
    print(f"[train] {tag}: {days[0]}..{days[-1]} ({len(days)}d) {time.time()-t0:.0f}s",
          flush=True)
    return clf, reg


def score_day(day: str, clf, reg, cal, inst):
    day_df, cand = sim.test_day_data(cal, inst, day)
    if cand.empty:
        return day_df, cand
    X = cand[m.FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    cand = cand.copy()
    cand["p"] = clf.predict_proba(X)[:, 1]
    cand["pred_ret"] = reg.predict(X)
    return day_df, cand


def stream_sim(days, model_for_day, cal, inst, exit_mode="weak", buy_mode="mix",
               p_min=0.3, max_per_slot=1, tag="sim", block_buy_days=None):
    """Continuous portfolio simulation with per-day model lookup.

    block_buy_days: optional set of days on which no NEW buys are allowed
    (existing positions are still sold normally).
    """
    cash = sim.INIT_CAP
    positions: dict[str, dict] = {}
    equity_rows = []
    trades = []
    for di, day in enumerate(days):
        t0 = time.time()
        clf, reg = model_for_day[day]
        day_df, cand = score_day(day, clf, reg, cal, inst)
        prices = sim.day_prices(day_df)
        cand_groups = {int(k): v for k, v in cand.groupby("slot")} if not cand.empty else {}
        to_sell = [s for s, p in positions.items() if p["sell_day"] <= day]
        sold: set[str] = set()
        for slot in sim.SLOTS:
            mi = int(slot)
            for s in list(to_sell):
                if s in sold:
                    continue
                arr = prices.get(s)
                if arr is None:
                    continue
                px = sim.price_at(arr, mi, "close")
                if not np.isfinite(px):
                    continue
                if px >= arr["limit"] - 0.005:
                    continue
                if exit_mode == "fixed1030" and mi >= 1030:
                    sell_px = px
                elif exit_mode in ("weak", "tight", "vwap"):
                    hit, px2 = sim.weak(arr, mi, exit_mode)
                    if hit:
                        sell_px = px2
                    elif mi >= 1450:
                        sell_px = px
                    else:
                        continue
                elif exit_mode == "close" and mi >= 1450:
                    sell_px = px
                else:
                    continue
                pos = positions.pop(s)
                cash += pos["qty"] * sell_px * (1 - sim.COST / 2)
                trades.append({"day": day, "symbol": s, "side": "SELL",
                               "px": sell_px, "qty": pos["qty"],
                               "ret": sell_px / pos["entry"] - 1 - sim.COST,
                               "hold_days": di - pos["buy_di"] + 1})
                sold.add(s)
            sub = cand_groups.get(mi)
            if sub is None or sub.empty:
                continue
            if block_buy_days and day in block_buy_days:
                continue
            if buy_mode == "seal":
                sub = sub.sort_values("p", ascending=False)
            elif buy_mode == "ev":
                sub = sub.sort_values("pred_ret", ascending=False)
            else:
                sub = sub[sub.p >= p_min].sort_values("pred_ret", ascending=False)
            n_buy = 0
            for _, x in sub.iterrows():
                if n_buy >= max_per_slot or len(positions) >= sim.MAX_POS:
                    break
                s = x.symbol
                if s in positions:
                    continue
                arr = prices.get(s)
                if arr is None:
                    continue
                px = sim.next_open(arr, mi)
                if not np.isfinite(px) or px <= 0:
                    continue
                budget = min(cash, sim.INIT_CAP * sim.POS_PCT)
                if budget < 10000:
                    continue
                qty = budget / px
                cash -= qty * px * (1 + sim.COST / 2)
                positions[s] = {"qty": qty, "entry": px, "buy_day": day,
                                "sell_day": (days[di + 1] if di + 1 < len(days) else ""),
                                "buy_di": di}
                trades.append({"day": day, "symbol": s, "side": "BUY", "px": px,
                               "qty": qty, "ret": np.nan, "hold_days": np.nan})
                n_buy += 1
        mv = 0.0
        for s, p in positions.items():
            arr = prices.get(s)
            if arr is None:
                continue
            mv += p["qty"] * float(arr["close"][-1])
        eq = cash + mv
        equity_rows.append({"day": day, "equity": eq, "cash": cash,
                            "n_pos": len(positions)})
        print(f"[{tag}] {day} eq={eq:,.0f} pos={len(positions)} {time.time()-t0:.0f}s",
              flush=True)
        del day_df, cand, prices, cand_groups
        gc.collect()
    return pd.DataFrame(equity_rows), pd.DataFrame(trades)


def block_metrics(days, clf, reg, cal, inst):
    """AUC and per-day precision@K on 5-min labeled candidates."""
    ps, ys = [], []
    topk = {5: [], 10: [], 20: []}
    for day in days:
        X, meta = m.build([day], cal, inst)
        if meta.empty:
            continue
        p = clf.predict_proba(X)[:, 1]
        y = meta["touch_120"].astype(int).to_numpy()
        ps.append(p)
        ys.append(y)
        d = meta.assign(_p=p).sort_values("_p", ascending=False)
        d = d.drop_duplicates("symbol", keep="first")
        for k in topk:
            topk[k].append(float(d.head(k)["touch_120"].mean()))
    if not ps:
        return {}
    p_all = np.concatenate(ps)
    y_all = np.concatenate(ys)
    return {
        "auc": float(roc_auc_score(y_all, p_all)),
        "p5": float(np.mean(topk[5])),
        "p10": float(np.mean(topk[10])),
        "p20": float(np.mean(topk[20])),
        "base_rate": float(y_all.mean()),
        "n_rows": int(len(y_all)),
    }


def block_returns(eq: pd.DataFrame, blocks: list[list[str]]) -> list[float]:
    """Return of each block measured from prior block-end equity."""
    rets = []
    prev_eq = sim.INIT_CAP
    for block in blocks:
        sub = eq[eq.day.isin(block)]
        end_eq = float(sub.equity.iloc[-1]) if len(sub) else prev_eq
        rets.append(end_eq / prev_eq - 1)
        prev_eq = end_eq
    return rets


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-start", default="20260901")
    ap.add_argument("--test-end", default="20261106")
    ap.add_argument("--train-days", type=int, default=10)
    ap.add_argument("--block", type=int, default=5)
    ap.add_argument("--p-min", type=float, default=0.3)
    args = ap.parse_args()

    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")

    days = trading_days(args.test_start, args.test_end)
    blocks = [days[i:i + args.block] for i in range(0, len(days), args.block)]
    print(f"[plan] test {days[0]}..{days[-1]} = {len(days)}d, blocks={len(blocks)}",
          flush=True)

    # --- fixed model: 10 days ending 2 trading days before test start ---
    first_i = cal.index(days[0])
    fixed_last = cal[first_i - 2]
    fixed_train = window_ending(cal, fixed_last, args.train_days)
    fixed = train(fixed_train, cal, inst, "fixed")
    fixed_for_day = {d: fixed for d in days}

    # --- rolling models: one per block, trailing window ending block_start-2 ---
    rolling_for_day: dict[str, tuple] = {}
    rolling_train: dict[str, list[str]] = {}
    for bi, block in enumerate(blocks):
        last = cal[cal.index(block[0]) - 2]
        tr = window_ending(cal, last, args.train_days)
        if bi == 0:
            model = fixed  # identical window; keep one model
        else:
            model = train(tr, cal, inst, f"roll_b{bi}")
        rolling_train[block[0]] = tr
        for d in block:
            rolling_for_day[d] = model

    # --- classification decay on 5-min labeled candidates ---
    print("\n=== classification (5-min slots) ===", flush=True)
    class_rows = []
    for bi, block in enumerate(blocks):
        f = block_metrics(block, *fixed, cal, inst)
        r = block_metrics(block, *rolling_for_day[block[0]], cal, inst)
        class_rows.append({"block": bi, "start": block[0], "end": block[-1],
                           "age_days": bi * args.block,
                           "fixed": f, "rolling": r})
        print(f"b{bi} {block[0]}..{block[-1]} age={bi*args.block:2d}d | "
              f"fixed AUC={f.get('auc', float('nan')):.3f} p5={f.get('p5', float('nan')):.3f} "
              f"p20={f.get('p20', float('nan')):.3f} | "
              f"rolling AUC={r.get('auc', float('nan')):.3f} p5={r.get('p5', float('nan')):.3f} "
              f"p20={r.get('p20', float('nan')):.3f}", flush=True)

    # --- portfolio: fixed vs rolling, continuous sim ---
    print("\n=== portfolio fixed ===", flush=True)
    eq_f, tr_f = stream_sim(days, fixed_for_day, cal, inst,
                            p_min=args.p_min, tag="fixed")
    print("\n=== portfolio rolling ===", flush=True)
    eq_r, tr_r = stream_sim(days, rolling_for_day, cal, inst,
                            p_min=args.p_min, tag="rolling")

    rets_f = block_returns(eq_f, blocks)
    rets_r = block_returns(eq_r, blocks)
    print("\n=== block comparison ===")
    for bi, block in enumerate(blocks):
        sf = tr_f[(tr_f.side == "SELL") & (tr_f.day.isin(block))]
        sr = tr_r[(tr_r.side == "SELL") & (tr_r.day.isin(block))]
        print(f"b{bi} {block[0]}..{block[-1]} age={bi*args.block:2d}d | "
              f"fixed {rets_f[bi]:+.2%} (n={len(sf)}, win={((sf.ret>0).mean() if len(sf) else float('nan')):.0%}) | "
              f"rolling {rets_r[bi]:+.2%} (n={len(sr)}, win={((sr.ret>0).mean() if len(sr) else float('nan')):.0%}) | "
              f"diff {rets_r[bi]-rets_f[bi]:+.2%}")

    def summarize(eq, tr, name):
        sells = tr[tr.side == "SELL"]
        return {"name": name,
                "cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
                "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
                "trades": int(len(sells)),
                "win": float((sells.ret > 0).mean()) if len(sells) else None,
                "avg_ret": float(sells.ret.mean()) if len(sells) else None}

    result = {
        "test_start": days[0], "test_end": days[-1],
        "fixed_train": fixed_train,
        "rolling_train": rolling_train,
        "blocks": [{"block": bi, "start": b[0], "end": b[-1],
                    "age_days": bi * args.block,
                    "classification": class_rows[bi],
                    "fixed_ret": rets_f[bi], "rolling_ret": rets_r[bi]}
                   for bi, b in enumerate(blocks)],
        "fixed": summarize(eq_f, tr_f, "fixed"),
        "rolling": summarize(eq_r, tr_r, "rolling"),
    }
    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"\n[saved] {OUT}")
    print(f"TOTAL fixed   cum={result['fixed']['cum']:+.2%} dd={result['fixed']['dd']:.2%}")
    print(f"TOTAL rolling cum={result['rolling']['cum']:+.2%} dd={result['rolling']['dd']:.2%}")


if __name__ == "__main__":
    main()
