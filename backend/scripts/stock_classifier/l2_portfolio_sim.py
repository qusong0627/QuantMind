#!/usr/bin/env python3
"""Portfolio simulation for the L2 intraday strong-stock mode.

Mode (user): buy through the day, hold overnight, sell through next day,
sell when weak. T+1 enforced; limit-up sealed positions carried forward.

Reuses the seal/return models from l2_seal_model_validate.py.
"""
from __future__ import annotations
import hashlib
import importlib.util
import os
import sys
import numpy as np
import pandas as pd

MODEL = "/app/backend/scripts/stock_classifier/l2_seal_model_validate.py"
spec = importlib.util.spec_from_file_location("sealmod", MODEL)
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
from lightgbm import LGBMClassifier, LGBMRegressor

BASE = "/data/quantdb"
L2 = f"{BASE}/1_kline_data/l2_min1"
def _minute_slots():
    out=[]
    for h in (9,10,11):
        for mi in range(0,60):
            x=f"{h:02d}{mi:02d}"
            if "0931" <= x <= "1130": out.append(x)
    for h in (13,14):
        for mi in range(0,60):
            x=f"{h:02d}{mi:02d}"
            if "1301" <= x <= "1450": out.append(x)
    return out

MIN_SLOTS = _minute_slots()
SLOTS = MIN_SLOTS
COST = 0.003
INIT_CAP = 1_000_000.0
TEST_CACHE = "/tmp/portfolio_test_cache"
PRICE_CACHE = "/tmp/portfolio_price_cache"
CACHE_VERSION = "v3_touch120_ret1450"
os.makedirs(TEST_CACHE, exist_ok=True)
os.makedirs(PRICE_CACHE, exist_ok=True)
FEAT_HASH = hashlib.md5(("|".join(m.FEATURES) + "|" + CACHE_VERSION).encode()).hexdigest()[:8]
MAX_POS = 20
POS_PCT = 0.05


MIN_SLOT_SET = set(MIN_SLOTS)


def test_day_data(cal, inst, day):
    """按天缓存 1 分钟候选特征 + 价格子集，窗口对比不再重算特征。"""
    cand_p = f"{TEST_CACHE}/{day}_{FEAT_HASH}.parquet"
    price_p = f"{PRICE_CACHE}/{day}_{FEAT_HASH}.parquet"
    if os.path.exists(cand_p) and os.path.exists(price_p):
        cand = pd.read_parquet(cand_p)
        day_df = pd.read_parquet(price_p)
        return day_df, cand
    base = m.build_base(cal, day)
    day_df = m.load_day(cal, day, inst, base)
    cand = day_candidates_fast(day_df, day)
    price_cols = ["symbol", "minute_i", "open", "high", "close", "vwap", "limit_px"]
    tmp = price_p + ".tmp"
    day_df[price_cols].to_parquet(tmp, index=False)
    os.replace(tmp, price_p)
    if not cand.empty:
        tmp = cand_p + ".tmp"
        cand.to_parquet(tmp, index=False)
        os.replace(tmp, cand_p)
    return day_df, cand


def day_candidates_fast(day_df, day):
    rows=[]
    for slot, sl in day_df.groupby("minute", sort=True):
        if slot not in MIN_SLOT_SET:
            continue
        msk = ((sl.ret > 0) & (sl.dist_limit > 0.01) & (sl.amt_mult >= 1.0) &
               (~sl.is_st) & (sl.close >= 2.0) & (sl.close < sl.limit_px - 0.005))
        c = sl[msk].copy()
        if c.empty:
            continue
        c["mkt_breadth"] = float((sl.ret > 0).mean())
        c["mkt_limitup_n"] = int((sl.close >= sl.limit_px - 0.005).sum())
        c["slot"] = int(slot); c["day"] = day
        c["slot_min"] = (c["slot"] // 100) * 60 + (c["slot"] % 100) - 570
        c["tick_dist"] = (c["limit_px"] - c["close"]) / 0.01
        rows.append(c)
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def train_model(train_days, cal, inst, family="lgb", label_mode="sealed", ret_col="ret_1030"):
    key = hashlib.md5(("|".join(train_days) + "|" + ",".join(m.FEATURES) + "|" + family + "|" + label_mode + "|" + ret_col).encode()).hexdigest()[:10]
    cache = f"/tmp/l2_seal_model_{key}.joblib"
    if os.path.exists(cache):
        import joblib
        print(f"[model] load cache {cache}", flush=True)
        return joblib.load(cache)
    X, meta = m.build(train_days, cal, inst)
    label_col = "touch_120" if label_mode in ("touch120", "touch_120") else "sealed"
    y = meta[label_col].astype(int).to_numpy()
    mask = meta[ret_col].notna().to_numpy()
    if family == "xgb":
        from xgboost import XGBClassifier, XGBRegressor
        pos = int(y.sum()); neg = len(y) - pos
        print("[model] XGBoost", flush=True)
        clf = XGBClassifier(n_estimators=300, max_depth=6, learning_rate=0.05,
                            subsample=0.8, colsample_bytree=0.8,
                            scale_pos_weight=max(1.0, neg / max(pos, 1)),
                            tree_method="hist", n_jobs=4,
                            eval_metric="logloss", random_state=7)
        clf.fit(X, y)
        reg = XGBRegressor(n_estimators=300, max_depth=6, learning_rate=0.05,
                           subsample=0.8, colsample_bytree=0.8,
                           tree_method="hist", n_jobs=4,
                           objective="reg:absoluteerror", random_state=7)
        reg.fit(X[mask], meta.loc[mask, ret_col].to_numpy())
    elif family == "cat":
        from catboost import CatBoostClassifier, CatBoostRegressor
        print("[model] CatBoost", flush=True)
        clf = CatBoostClassifier(iterations=300, depth=6, learning_rate=0.05,
                                 auto_class_weights="Balanced", random_seed=7,
                                 verbose=False, thread_count=4)
        clf.fit(X, y)
        reg = CatBoostRegressor(iterations=300, depth=6, learning_rate=0.05,
                                loss_function="MAE", random_seed=7, verbose=False,
                                thread_count=4)
        reg.fit(X[mask], meta.loc[mask, ret_col].to_numpy())
    else:
        pos = int(y.sum()); neg = len(y) - pos
        clf = LGBMClassifier(n_estimators=300, learning_rate=0.05, num_leaves=15,
                             min_child_samples=200, subsample=0.8, colsample_bytree=0.8,
                             scale_pos_weight=max(1.0, neg / max(pos, 1)), random_state=7, n_jobs=4)
        clf.fit(X, y)
        reg = LGBMRegressor(n_estimators=300, learning_rate=0.05, num_leaves=15,
                            min_child_samples=200, subsample=0.8, colsample_bytree=0.8,
                            objective="huber", random_state=7, n_jobs=4)
        reg.fit(X[mask], meta.loc[mask, ret_col].to_numpy())
    import joblib
    joblib.dump((clf, reg), cache)
    print(f"[model] saved {cache}", flush=True)
    return clf, reg


def day_prices(day_df):
    """symbol -> arrays (minute_i, open, high, close, vwap, day_open, cummax_high)."""
    out = {}
    for s, g in day_df.groupby("symbol", sort=False):
        g = g.sort_values("minute_i")
        out[s] = {
            "mi": g.minute_i.to_numpy(), "open": g.open.to_numpy(),
            "high": g.high.to_numpy(), "close": g.close.to_numpy(),
            "vwap": g.vwap.to_numpy(), "limit": float(g.limit_px.iloc[0]),
            "day_open": float(g.open.iloc[0]),
            "cummax": np.maximum.accumulate(g.high.to_numpy()),
        }
    return out


def price_at(arr, minute_i, field):
    idx = np.searchsorted(arr["mi"], minute_i, side="right") - 1
    if idx < 0 or idx >= len(arr["mi"]):
        return np.nan
    return float(arr[field][idx])


def next_open(arr, minute_i):
    idx = np.searchsorted(arr["mi"], minute_i, side="right")
    if idx < 0 or idx >= len(arr["mi"]):
        return np.nan
    return float(arr["open"][idx])


def weak(arr, minute_i, mode):
    px = price_at(arr, minute_i, "close")
    vw = price_at(arr, minute_i, "vwap")
    hi = price_at(arr, minute_i, "cummax")
    op = arr["day_open"]
    if not np.isfinite(px):
        return False, px
    if mode == "loose":
        return (px < vw) or (px < op), px
    if mode == "tight":
        return (px < vw) or (px < op) or (px / hi - 1 < -0.02) or (px / op - 1 < -0.02), px
    if mode == "vwap":
        return px < vw, px
    return False, px


def simulate(day_list, scores_by_day, cal, exit_mode="weak", buy_mode="mix",
             p_min=0.5, max_per_slot=2, verbose=True):
    cash = INIT_CAP
    positions = {}  # symbol -> dict(qty, entry, buy_day, sell_day)
    equity_curve = []
    trades = []
    for di, day in enumerate(day_list):
        day_df = scores_by_day[day]["day_df"]
        prices = day_prices(day_df)
        cand = scores_by_day[day]["cand"]  # DataFrame with slot, symbol, p, pred_ret
        cand_groups = {int(k): v for k, v in cand.groupby("slot")} if not cand.empty else {}
        # sell phase: positions with sell_day <= day
        to_sell = [s for s, p in positions.items() if p["sell_day"] <= day]
        sold = set()
        for slot in SLOTS:
            mi = int(slot)
            # sells
            for s in list(to_sell):
                if s in sold: continue
                arr = prices.get(s)
                if arr is None: continue
                px = price_at(arr, mi, "close")
                if not np.isfinite(px): continue
                # cannot sell at limit-up
                if px >= arr["limit"] - 0.005:
                    continue
                if exit_mode == "fixed1030" and mi >= 1030:
                    sell_px = px
                elif exit_mode in ("weak", "tight", "vwap"):
                    hit, px2 = weak(arr, mi, exit_mode)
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
                cash += pos["qty"] * sell_px * (1 - COST / 2)
                trades.append({"day": day, "symbol": s, "side": "SELL",
                               "px": sell_px, "qty": pos["qty"],
                               "ret": sell_px / pos["entry"] - 1 - COST,
                               "hold_days": di - pos["buy_di"] + 1})
                sold.add(s)
            # buys (only if slot has signals)
            sub = cand_groups.get(mi)
            if sub is None or sub.empty:
                continue
            if buy_mode == "seal":
                sub = sub.sort_values("p", ascending=False)
            elif buy_mode == "ev":
                sub = sub.sort_values("pred_ret", ascending=False)
            else:  # mix: seal filter then expected return
                sub = sub[sub.p >= p_min].sort_values("pred_ret", ascending=False)
            n_buy = 0
            for _, x in sub.iterrows():
                if n_buy >= max_per_slot: break
                if len(positions) >= MAX_POS: break
                s = x.symbol
                if s in positions: continue
                arr = prices.get(s)
                if arr is None: continue
                px = next_open(arr, mi)
                if not np.isfinite(px) or px <= 0: continue
                budget = min(cash, INIT_CAP * POS_PCT)
                if budget < 10000: continue
                qty = budget / px
                cash -= qty * px * (1 + COST / 2)
                positions[s] = {"qty": qty, "entry": px, "buy_day": day,
                                "sell_day": (day_list[di + 1] if di + 1 < len(day_list) else ""),
                                "buy_di": di}
                trades.append({"day": day, "symbol": s, "side": "BUY", "px": px,
                               "qty": qty, "ret": np.nan, "hold_days": np.nan})
                n_buy += 1
        # mark to market at close (last bar)
        mv = 0.0
        for s, p in positions.items():
            arr = prices.get(s)
            if arr is None: continue
            mv += p["qty"] * float(arr["close"][-1])
        eq = cash + mv
        equity_curve.append({"day": day, "equity": eq, "cash": cash, "n_pos": len(positions)})
        if verbose:
            print(f"[{day}] equity={eq:,.0f} cash={cash:,.0f} pos={len(positions)}", flush=True)
    return pd.DataFrame(equity_curve), pd.DataFrame(trades)


def main():
    import sys as _s
    train_days = _s.argv[1].split(",") if len(_s.argv) > 1 else m.TRAIN_DAYS
    test_days = _s.argv[2].split(",") if len(_s.argv) > 2 else m.TEST_DAYS
    family = _s.argv[3] if len(_s.argv) > 3 else "lgb"
    label_mode = _s.argv[4] if len(_s.argv) > 4 else "sealed"
    ret_col = _s.argv[5] if len(_s.argv) > 5 else "ret_1030"
    p_min = float(_s.argv[6]) if len(_s.argv) > 6 else 0.5
    cal = m.cal_days()
    inst = pd.read_parquet(m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]).set_index("Symbol")
    print(f"[run] family={family} label={label_mode} ret={ret_col} p_min={p_min} train={len(train_days)}d test={len(test_days)}d", flush=True)
    clf, reg = train_model(train_days, cal, inst, family=family, label_mode=label_mode, ret_col=ret_col)
    global SLOTS
    SLOTS = MIN_SLOTS
    scores = {}
    for day in test_days:
        print(f"[prep] {day}", flush=True)
        day_df, cand = test_day_data(cal, inst, day)
        if cand.empty:
            scores[day] = {"day_df": day_df, "cand": cand}
            continue
        X = cand[m.FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        cand = cand.copy()
        cand["p"] = clf.predict_proba(X)[:, 1]
        cand["pred_ret"] = reg.predict(X)
        scores[day] = {"day_df": day_df, "cand": cand}
    print("\n=== portfolio variants ===")
    for exit_mode in ("fixed1030", "weak", "tight", "close"):
        for buy_mode in ("seal", "mix", "ev"):
            eq, tr = simulate(test_days, scores, cal, exit_mode=exit_mode, buy_mode=buy_mode, p_min=p_min, max_per_slot=1)
            if eq.empty: continue
            rets = eq.equity.pct_change().dropna()
            cum = eq.equity.iloc[-1] / INIT_CAP - 1
            dd = (eq.equity / eq.equity.cummax() - 1).min()
            sells = tr[tr.side == "SELL"]
            win = (sells.ret > 0).mean() if len(sells) else np.nan
            print(f"{exit_mode:10s} {buy_mode:4s}: cum={cum:+.2%} dd={dd:.2%} "
                  f"trades={len(tr)//2} win={win:.2%} avg_ret={sells.ret.mean():+.3%} "
                  f"avg_hold={sells.hold_days.mean():.1f}d end_pos={eq.n_pos.iloc[-1]}")
    # detailed for the default
    eq, tr = simulate(test_days, scores, cal, exit_mode="weak", buy_mode="mix", p_min=p_min, max_per_slot=1, verbose=True)
    print("\n=== weak/mix daily ===")
    print(eq.to_string(index=False))
    print("\n=== weak/mix trade stats ===")
    sells = tr[tr.side == "SELL"]
    print(f"trades={len(sells)} win={ (sells.ret>0).mean():.2%} mean={sells.ret.mean():+.3%} "
          f"median={sells.ret.median():+.3%} avg_hold={sells.hold_days.mean():.1f}d")
    print(sells.groupby("hold_days").ret.agg(["size","mean"]).round(4).to_string())


if __name__ == "__main__":
    main()
