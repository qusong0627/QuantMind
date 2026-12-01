#!/usr/bin/env python3
"""5%-move target: intraday strong stocks that offer a >=5% next-day exit,
sold next day on weakness or deteriorating order-book sentiment.

This is a different objective from touch_120. Label:
  next_high_5 = max high of the next trading day (09:31-14:50) / entry - 1 >= 5%
where entry is the next-minute open after the signal.

Train: 2026-09-24..10-22 (15 consecutive days; last label uses 10-23).
Test:  2026-10-26..11-06 (portfolio 10 days; classification 9 days because
       11-06 has no next-day label).

Exits tested on the sell day:
  weak      : price < VWAP or price < day open (current baseline)
  sent      : weak, or order-book sentiment bad for 2 consecutive minutes
              (imb10 < -0.15, large_flow_5m < 0, rel_ret < 0)
  tp5_sent  : take profit at +5% from entry, otherwise weak/sent, else 14:50
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier, LGBMRegressor
from sklearn.metrics import roc_auc_score

AGE_PATH = "/app/backend/scripts/stock_classifier/l2_model_age_study.py"
spec = importlib.util.spec_from_file_location("age", AGE_PATH)
age = importlib.util.module_from_spec(spec)
spec.loader.exec_module(age)
sim = age.sim
m = age.m

OUT = "/tmp/l2_five_pct_study.json"
TRAIN_END = "20261022"
TEST = ["20261026", "20261027", "20261028", "20261029", "20261030",
        "20261102", "20261103", "20261104", "20261105", "20261106"]
LABEL_TEST = TEST[:-1]  # 11-06 has no next day
DOWN_WEEK, UP_WEEK = TEST[:5], TEST[5:]
EPS = 1e-9


def cache_hash() -> str:
    return hashlib.md5(
        ("|".join(m.FEATURES) + "|" + m.CACHE_VERSION).encode()
    ).hexdigest()[:8]


def load_days(days, cal, inst):
    h = cache_hash()
    frames = []
    for d in days:
        p = f"{m.TRAIN_CACHE}/{d}_{h}.parquet"
        if not os.path.exists(p):
            m.build([d], cal, inst)
        frames.append(pd.read_parquet(p))
    return pd.concat(frames, ignore_index=True)


def attach_next_high(c: pd.DataFrame, cal, day: str) -> pd.DataFrame:
    nd = m.next_day(cal, day)
    c = c.copy()
    if not nd or not os.path.exists(f"{m.L2}/dt={nd}/data.parquet"):
        c["next_high_ret"] = np.nan
        c["next_close_ret"] = np.nan
        c["next_high_5"] = np.nan
        return c
    df = pd.read_parquet(
        f"{m.L2}/dt={nd}/data.parquet",
        columns=["symbol", "time", "high", "close"],
    )
    df["minute"] = df.time.dt.strftime("%H%M")
    df = df[(df.minute >= "0931") & (df.minute <= "1450")]
    hi = df.groupby("symbol")["high"].max()
    cl = df[df.minute == "1450"].set_index("symbol")["close"]
    c["next_high_ret"] = c.symbol.map(hi) / c.entry - 1
    c["next_close_ret"] = c.symbol.map(cl) / c.entry - 1
    c["next_high_5"] = (c.next_high_ret >= 0.05).astype(float)
    c.loc[c.next_high_ret.isna(), "next_high_5"] = np.nan
    return c


def fit(train: pd.DataFrame):
    feats = list(m.FEATURES)
    X = train[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    y = train["next_high_5"].astype(int).to_numpy()
    pos = int(y.sum()); neg = len(y) - pos
    clf = LGBMClassifier(n_estimators=300, learning_rate=0.05, num_leaves=15,
                         min_child_samples=200, subsample=0.8,
                         colsample_bytree=0.8,
                         scale_pos_weight=max(1.0, neg / max(pos, 1)),
                         random_state=7, n_jobs=4)
    clf.fit(X, y)
    reg = LGBMRegressor(n_estimators=300, learning_rate=0.05, num_leaves=15,
                        min_child_samples=200, subsample=0.8,
                        colsample_bytree=0.8, objective="huber",
                        random_state=7, n_jobs=4)
    reg.fit(X, train["next_high_ret"].to_numpy())
    return clf, reg, feats


def evaluate(df: pd.DataFrame, clf, feats) -> dict:
    X = df[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    p = clf.predict_proba(X)[:, 1]
    y = df["next_high_5"].astype(int).to_numpy()
    auc = float(roc_auc_score(y, p))
    d = df[["day", "symbol", "next_high_5"]].copy()
    d["p"] = p
    topk = {}
    for k in (5, 10, 20):
        vals = []
        for _, g in d.groupby("day"):
            gg = g.sort_values("p", ascending=False).drop_duplicates("symbol").head(k)
            vals.append(float(gg.next_high_5.mean()))
        topk[f"p{k}"] = float(np.mean(vals))
    return {"auc": auc, "base_rate": float(y.mean()), **topk}


def day_prices_ext(day_df, cand):
    prices = sim.day_prices(day_df)
    sent = {}
    if not cand.empty:
        for s, g in cand.groupby("symbol", sort=False):
            g = g.sort_values("minute_i")
            sent[s] = {"mi": g.minute_i.to_numpy(),
                       "imb10": g.imb10.fillna(0).to_numpy(),
                       "lf": g.large_flow_5m.fillna(0).to_numpy(),
                       "rr": g.rel_ret.fillna(0).to_numpy()}
    return prices, sent


def sent_at(arr, mi):
    idx = np.searchsorted(arr["mi"], mi, side="right") - 1
    if idx < 0:
        return None
    return float(arr["imb10"][idx]), float(arr["lf"][idx]), float(arr["rr"][idx])


def simulate(days, model, cal, inst, exit_mode="sent", buy_mode="ev",
             p_min=0.5, max_per_slot=1, tag="sim", model_for_day=None,
             p_min_for_day=None):
    clf, reg = model if model is not None else (None, None)
    cash = sim.INIT_CAP
    positions: dict[str, dict] = {}
    equity_rows, trades = [], []
    for di, day in enumerate(days):
        if model_for_day is not None:
            clf, reg = model_for_day[day]
        day_df, cand = age.score_day(day, clf, reg, cal, inst)
        prices, sent = day_prices_ext(day_df, cand)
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
                pos = positions[s]
                sell_px = None
                if exit_mode == "tp5_sent" and px >= pos["entry"] * 1.05:
                    sell_px = px
                else:
                    hit, px2 = sim.weak(arr, mi, "weak")
                    if hit:
                        sell_px = px2
                    elif exit_mode in ("sent", "tp5_sent"):
                        sarr = sent.get(s)
                        vals = sent_at(sarr, mi) if sarr else None
                        if vals and vals[0] < -0.15 and vals[1] < 0 and vals[2] < 0:
                            pos["bad_count"] += 1
                        else:
                            pos["bad_count"] = 0
                        if pos["bad_count"] >= 2:
                            sell_px = px
                    if sell_px is None and mi >= 1450:
                        sell_px = px
                if sell_px is None:
                    continue
                positions.pop(s)
                cash += pos["qty"] * sell_px * (1 - sim.COST / 2)
                trades.append({"day": day, "symbol": s, "side": "SELL",
                               "px": sell_px, "qty": pos["qty"],
                               "ret": sell_px / pos["entry"] - 1 - sim.COST,
                               "hold_days": di - pos["buy_di"] + 1})
                sold.add(s)
            sub = cand_groups.get(mi)
            if sub is None or sub.empty:
                continue
            if buy_mode == "ev":
                sub = sub.sort_values("pred_ret", ascending=False)
            else:
                pm = p_min_for_day[day] if p_min_for_day is not None else p_min
                sub = sub[sub.p >= pm].sort_values("pred_ret", ascending=False)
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
                                "buy_di": di, "bad_count": 0}
                trades.append({"day": day, "symbol": s, "side": "BUY", "px": px,
                               "qty": qty, "ret": np.nan, "hold_days": np.nan})
                n_buy += 1
        mv = 0.0
        for s, p in positions.items():
            arr = prices.get(s)
            if arr is not None:
                mv += p["qty"] * float(arr["close"][-1])
        eq = cash + mv
        equity_rows.append({"day": day, "equity": eq, "cash": cash,
                            "n_pos": len(positions)})
        print(f"[{tag}] {day} eq={eq:,.0f} pos={len(positions)}", flush=True)
        del day_df, cand, prices, sent, cand_groups
    return pd.DataFrame(equity_rows), pd.DataFrame(trades)


def window_returns(eq: pd.DataFrame) -> dict:
    e = eq.set_index("day")["equity"]
    down_end = float(e.loc[DOWN_WEEK[-1]])
    return {"down_week": down_end / sim.INIT_CAP - 1,
            "up_week": float(e.loc[UP_WEEK[-1]]) / down_end - 1,
            "full": float(e.loc[TEST[-1]]) / sim.INIT_CAP - 1}


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    train_days = age.window_ending(cal, TRAIN_END, 15)
    print(f"[train] {train_days[0]}..{train_days[-1]} ({len(train_days)}d)")
    print(f"[test] {TEST[0]}..{TEST[-1]} ({len(TEST)}d); labels through {LABEL_TEST[-1]}")

    tr = load_days(train_days, cal, inst)
    te = load_days(TEST, cal, inst)
    tr = pd.concat([attach_next_high(g, cal, d) for d, g in tr.groupby("day")],
                   ignore_index=True)
    te = pd.concat([attach_next_high(g, cal, d) for d, g in te.groupby("day")],
                   ignore_index=True)
    tr = tr[tr.next_high_ret.notna()].copy()
    te_lab = te[te.next_high_ret.notna()].copy()
    print(f"[label] train base={tr.next_high_5.mean():.3%} "
          f"test base={te_lab.next_high_5.mean():.3%} "
          f"train_next_high_mean={tr.next_high_ret.mean():+.2%}")

    clf, reg, feats = fit(tr)
    ev = evaluate(te_lab, clf, feats)
    print(f"[cls] AUC={ev['auc']:.4f} p5={ev['p5']:.3f} p10={ev['p10']:.3f} "
          f"p20={ev['p20']:.3f} base={ev['base_rate']:.3f}")
    ptr = clf.predict_proba(
        tr[feats].replace([np.inf, -np.inf], np.nan).fillna(0.0))[:, 1]
    p_min = float(np.quantile(ptr, 0.90))
    print(f"[threshold] train p90={p_min:.3f}")

    result = {"train_days": train_days, "test": TEST,
              "train_base": float(tr.next_high_5.mean()),
              "test_base": float(te_lab.next_high_5.mean()),
              "classification": ev, "p_min": p_min, "portfolio": {}}
    for buy_mode in ("ev", "mix"):
        for exit_mode in ("weak", "sent", "tp5_sent"):
            eq, trades = simulate(
                TEST, (clf, reg), cal, inst, exit_mode=exit_mode,
                buy_mode=buy_mode, p_min=p_min,
                tag=f"{buy_mode}:{exit_mode}")
            sells = trades[trades.side == "SELL"]
            wr = window_returns(eq)
            v = {"cum": float(eq.equity.iloc[-1] / sim.INIT_CAP - 1),
                 "dd": float((eq.equity / eq.equity.cummax() - 1).min()),
                 "trades": int(len(sells)),
                 "win": float((sells.ret > 0).mean()) if len(sells) else None,
                 "avg_ret": float(sells.ret.mean()) if len(sells) else None,
                 "week_returns": wr}
            result["portfolio"][f"{buy_mode}_{exit_mode}"] = v
            print(f"[{buy_mode}/{exit_mode}] cum={v['cum']:+.2%} "
                  f"dd={v['dd']:.2%} trades={v['trades']} "
                  f"win={(v['win'] or 0):.0%} avg={(v['avg_ret'] or 0):+.3%} "
                  f"| down={wr['down_week']:+.2%} up={wr['up_week']:+.2%}")

    with open(OUT, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[saved] {OUT}")


if __name__ == "__main__":
    main()
