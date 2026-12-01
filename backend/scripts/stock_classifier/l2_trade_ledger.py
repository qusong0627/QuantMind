#!/usr/bin/env python3
"""Generate a 1M CNY trade ledger for the L2 portfolio simulation (clean fold C)."""
from __future__ import annotations
import importlib.util
import json
import os
import numpy as np
import pandas as pd

SIM = "/app/backend/scripts/stock_classifier/l2_portfolio_sim.py"
spec = importlib.util.spec_from_file_location("sim", SIM)
sim = importlib.util.module_from_spec(spec); spec.loader.exec_module(sim)
m = sim.m
CACHE = "/tmp/l2_seal_model_32254abceb.joblib"
TRAIN_DAYS = ["20261019","20261020","20261021","20261022","20261023",
              "20261026","20261027","20261028","20261029"]
TEST_DAYS = ["20261102","20261103","20261104","20261105","20261106"]
INIT = 1_000_000.0
MAX_POS = 20
POS_PCT = 0.05
COMM_RATE = 0.00025
COMM_MIN = 5.0
STAMP_RATE = 0.0005
TRANSFER_RATE = 0.00001
SLIP_RATE = 0.001  # each side, explicit cost line


def fees_buy(amount):
    c = max(amount * COMM_RATE, COMM_MIN)
    t = amount * TRANSFER_RATE
    s = amount * SLIP_RATE
    return {"commission": round(c, 2), "stamp": 0.0, "transfer": round(t, 2),
            "slippage": round(s, 2), "total": round(c + t + s, 2)}


def fees_sell(amount):
    c = max(amount * COMM_RATE, COMM_MIN)
    st = amount * STAMP_RATE
    t = amount * TRANSFER_RATE
    s = amount * SLIP_RATE
    return {"commission": round(c, 2), "stamp": round(st, 2), "transfer": round(t, 2),
            "slippage": round(s, 2), "total": round(c + st + t + s, 2)}


def load_scores(days, cal, inst, clf, reg):
    scores = {}
    for day in days:
        print(f"[prep] {day}", flush=True)
        base = m.build_base(cal, day)
        day_df = m.load_day(cal, day, inst, base)
        cand = sim.day_candidates_fast(day_df, day)
        if cand.empty:
            scores[day] = {"day_df": day_df, "cand": cand}
            continue
        X = cand[m.FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        cand = cand.copy()
        cand["p"] = clf.predict_proba(X)[:, 1]
        cand["pred_ret"] = reg.predict(X)
        scores[day] = {"day_df": day_df, "cand": cand}
    return scores


def outcome(day_df, symbol, slot):
    g = day_df[day_df.symbol == symbol]
    if g.empty:
        return False, False
    lim = float(g.limit_px.iloc[0])
    after = g[g.minute_i > int(slot)]
    touch = bool((after.high >= lim - 0.005).any())
    sealed = bool(float(g.close.iloc[-1]) >= lim - 0.005)
    return touch, sealed


def run(days, scores, buy_mode, p_min=0.5):
    cash = INIT
    positions = {}
    fills = []
    daily = []
    tid = 0
    for di, day in enumerate(days):
        day_df = scores[day]["day_df"]
        prices = sim.day_prices(day_df)
        cand = scores[day]["cand"]
        cand_groups = {int(k): v for k, v in cand.groupby("slot")} if not cand.empty else {}
        sellable = [s for s, p in positions.items() if p["sell_day"] <= day]
        for slot in sim.MIN_SLOTS:
            mi = int(slot)
            # ---- sells ----
            for s in list(sellable):
                pos = positions.get(s)
                if pos is None:
                    continue
                arr = prices.get(s)
                if arr is None:
                    continue
                px = sim.price_at(arr, mi, "close")
                if not np.isfinite(px):
                    continue
                if px >= arr["limit"] - 0.005:  # sealed, cannot sell
                    continue
                vw = sim.price_at(arr, mi, "vwap")
                weak = (np.isfinite(vw) and px < vw) or (px < arr["day_open"])
                if not (weak or mi >= 1450):
                    continue
                amount = pos["qty"] * px
                f = fees_sell(amount)
                net = amount - f["total"]
                cash += net
                pnl = net - pos["cost"]
                fills.append({
                    "id": pos["tid"], "side": "SELL", "day": day, "time": slot,
                    "symbol": s, "name": pos["name"], "price": round(px, 3),
                    "qty": pos["qty"], "amount": round(amount, 2),
                    "commission": f["commission"], "stamp": f["stamp"],
                    "transfer": f["transfer"], "slippage": f["slippage"],
                    "fee_total": f["total"], "net": round(net, 2),
                    "pnl": round(pnl, 2),
                    "ret": round(pnl / pos["cost"], 6) if pos["cost"] else 0,
                    "hold_days": di - pos["buy_di"] + 1,
                    "cash_after": round(cash, 2),
                })
                positions.pop(s)
            # ---- buys ----
            sub = cand_groups.get(mi)
            if sub is None or sub.empty:
                continue
            if buy_mode == "seal":
                sub = sub.sort_values("p", ascending=False)
            elif buy_mode == "ev":
                sub = sub.sort_values("pred_ret", ascending=False)
            else:
                sub = sub[sub.p >= p_min].sort_values("pred_ret", ascending=False)
            bought = 0
            for _, x in sub.iterrows():
                if bought >= 1 or len(positions) >= MAX_POS:
                    break
                s = x.symbol
                if s in positions:
                    continue
                arr = prices.get(s)
                if arr is None:
                    continue
                px = sim.next_open(arr, mi)
                if not np.isfinite(px) or px <= 0 or px >= arr["limit"] - 0.005:
                    continue
                budget = min(cash, INIT * POS_PCT)
                if budget < 10000:
                    continue
                qty = int(budget / (px * 100)) * 100
                while qty > 0 and qty * px * (1 + COMM_RATE + TRANSFER_RATE + SLIP_RATE) + COMM_MIN > cash:
                    qty -= 100
                if qty <= 0:
                    continue
                amount = qty * px
                f = fees_buy(amount)
                cost = amount + f["total"]
                cash -= cost
                tid += 1
                sig = {k: (round(float(x[k]), 6) if pd.notna(x[k]) and np.isfinite(float(x[k])) else None)
                       for k in m.FEATURES}
                touch, sealed = outcome(day_df, s, mi)
                positions[s] = {"qty": qty, "entry": px, "cost": cost, "tid": tid,
                                "name": str(x.get("name", s)), "buy_day": day,
                                "buy_di": di,
                                "sell_day": days[di + 1] if di + 1 < len(days) else "",
                                "signal": sig, "p_seal": round(float(x.get("p", 0)), 4),
                                "pred_ret": round(float(x.get("pred_ret", 0)), 4),
                                "touch": touch, "sealed": sealed}
                fills.append({
                    "id": tid, "side": "BUY", "day": day, "time": slot,
                    "symbol": s, "name": positions[s]["name"], "price": round(px, 3),
                    "qty": qty, "amount": round(amount, 2),
                    "commission": f["commission"], "stamp": 0.0,
                    "transfer": f["transfer"], "slippage": f["slippage"],
                    "fee_total": f["total"], "net": round(-cost, 2),
                    "pnl": None, "ret": None, "hold_days": None,
                    "cash_after": round(cash, 2),
                    "signal": sig, "p_seal": positions[s]["p_seal"],
                    "pred_ret": positions[s]["pred_ret"],
                    "touch": touch, "sealed": sealed,
                })
                bought += 1
        # mark to market
        mv = 0.0
        for s, p in positions.items():
            arr = prices.get(s)
            if arr is not None:
                mv += p["qty"] * float(arr["close"][-1])
        eq = cash + mv
        daily.append({"day": day, "equity": round(eq, 2), "cash": round(cash, 2),
                      "positions": len(positions), "market_value": round(mv, 2)})
    # round trips
    buys = {f["id"]: f for f in fills if f["side"] == "BUY"}
    trips = []
    for f in fills:
        if f["side"] != "SELL":
            continue
        b = buys.get(f["id"])
        if not b:
            continue
        trips.append({
            "id": f["id"], "symbol": f["symbol"], "name": f["name"],
            "buy_day": b["day"], "buy_time": b["time"], "buy_price": b["price"],
            "sell_day": f["day"], "sell_time": f["time"], "sell_price": f["price"],
            "qty": f["qty"],
            "buy_amount": b["amount"], "sell_amount": f["amount"],
            "buy_fee": b["fee_total"], "sell_fee": f["fee_total"],
            "fee_total": round(b["fee_total"] + f["fee_total"], 2),
            "pnl": f["pnl"], "ret": f["ret"], "hold_days": f["hold_days"],
            "status": "closed",
            "signal": b.get("signal"), "p_seal": b.get("p_seal"),
            "pred_ret": b.get("pred_ret"), "touch": b.get("touch"),
            "sealed": b.get("sealed"),
        })
    # open positions at end
    last_day = days[-1]
    last_prices = sim.day_prices(scores[last_day]["day_df"])
    opens = []
    for s, p in positions.items():
        arr = last_prices.get(s)
        if arr is None:
            continue
        px = float(arr["close"][-1])
        mv = p["qty"] * px
        opens.append({
            "id": p["tid"], "symbol": s, "name": p["name"], "buy_day": p["buy_day"],
            "qty": p["qty"], "buy_price": round(p["entry"], 3),
            "last_price": round(px, 3), "cost": round(p["cost"], 2),
            "market_value": round(mv, 2), "unrealized": round(mv - p["cost"], 2),
            "ret": round((mv - p["cost"]) / p["cost"], 6) if p["cost"] else 0,
            "status": "open",
            "signal": p.get("signal"), "p_seal": p.get("p_seal"),
            "pred_ret": p.get("pred_ret"), "touch": p.get("touch"),
            "sealed": p.get("sealed"),
        })
    sells = [f for f in fills if f["side"] == "SELL"]
    total_fees = sum(f["fee_total"] for f in fills)
    total_slip = sum(f["slippage"] for f in fills)
    final_eq = daily[-1]["equity"] if daily else INIT
    peak = INIT; mdd = 0.0
    for d in daily:
        peak = max(peak, d["equity"])
        mdd = min(mdd, d["equity"] / peak - 1)
    summary = {
        "initial": INIT, "final": round(final_eq, 2),
        "return": round(final_eq / INIT - 1, 6),
        "max_drawdown": round(mdd, 6),
        "round_trips": len(trips), "open_positions": len(opens),
        "win_rate": round(sum(1 for t in trips if t["pnl"] > 0) / len(trips), 4) if trips else 0,
        "avg_ret": round(sum(t["ret"] for t in trips) / len(trips), 6) if trips else 0,
        "avg_hold_days": round(sum(t["hold_days"] for t in trips) / len(trips), 2) if trips else 0,
        "total_fees": round(total_fees, 2), "total_slippage": round(total_slip, 2),
        "turnover": round(sum(f["amount"] for f in fills if f["side"] == "BUY") / INIT, 3),
    }
    return {"summary": summary, "daily": daily, "fills": fills,
            "round_trips": trips, "open_positions": opens}


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(m.INST, columns=["Symbol", "Name", "rs_hyname", "J_start", "IsSTGP"]).set_index("Symbol")
    import joblib
    if os.path.exists(CACHE):
        print("[model] load", CACHE, flush=True)
        clf, reg = joblib.load(CACHE)
    else:
        clf, reg = sim.train_model(TRAIN_DAYS, cal, inst)
    scores = load_scores(TEST_DAYS, cal, inst, clf, reg)
    out = {"meta": {"train_days": TRAIN_DAYS, "test_days": TEST_DAYS,
                    "initial": INIT, "max_pos": MAX_POS, "pos_pct": POS_PCT,
                    "fees": {"commission": "0.025% (min 5)", "stamp_sell": "0.05%",
                             "transfer": "0.001%", "slippage": "0.1% per side"}},
           "variants": {}}
    for mode in ("ev", "mix", "seal"):
        print(f"[sim] {mode}", flush=True)
        r = run(TEST_DAYS, scores, mode)
        # attach names into candles if missing
        out["variants"][mode] = r
    with open("/tmp/l2_ledger.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, default=str)
    print("saved /tmp/l2_ledger.json", flush=True)
    for k, v in out["variants"].items():
        s = v["summary"]
        print(k, s["return"], s["max_drawdown"], s["round_trips"], s["win_rate"], s["total_fees"])


if __name__ == "__main__":
    main()
