#!/usr/bin/env python3
"""LGBM T+5 forward-return model: multi-anchor walk-forward decay study.

T+5 = buy at next-minute open on signal day, sell at close of the 5th trading
day later, net of 0.3% round-trip cost. Signal at 10:00 each day.
For each anchor: train 20 trading days ending 5 days before anchor (so all
training labels are realized before the test window), test the next 10 days.
Report daily rank IC / ICIR, Top20 T+5 return vs all candidates/random.
"""
from __future__ import annotations
import importlib.util
import os
import sys
import numpy as np
import pandas as pd

def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod

m = load_mod("sealmod", "/app/backend/scripts/stock_classifier/l2_seal_model_validate.py")
sim = load_mod("sim", "/app/backend/scripts/stock_classifier/l2_portfolio_sim.py")
from lightgbm import LGBMRegressor

BASE = "/data/quantdb"
L2 = f"{BASE}/1_kline_data/l2_min1"
DAILY = f"{BASE}/1_kline_data/daily_unadjusted"
CACHE = "/tmp/t5_cache"
os.makedirs(CACHE, exist_ok=True)
COST = 0.003
SIGNAL = "1000"
HORIZON = 5

ANCHORS = ["20260625", "20260710", "20260724", "20260807", "20260821",
           "20260904", "20260918", "20261009", "20261023"]


def cal_days():
    return m.cal_days()


def exit_day(cal, day):
    i = cal.index(day)
    return cal[i + HORIZON] if i + HORIZON < len(cal) else ""


def daily_close(day):
    p = f"{DAILY}/dt={day}/data.parquet"
    if not os.path.exists(p):
        return {}
    df = pd.read_parquet(p, columns=["symbol", "close"])
    return df.set_index("symbol")["close"].to_dict()


def build_cache(cal, inst, days):
    for day in days:
        out = f"{CACHE}/{day}.parquet"
        if os.path.exists(out):
            continue
        ed = exit_day(cal, day)
        if not ed or not os.path.exists(f"{DAILY}/dt={ed}/data.parquet"):
            continue
        print(f"[cache] {day} -> exit {ed}", flush=True)
        base = m.build_base(cal, day)
        day_df = m.load_day(cal, day, inst, base)
        cands = m.day_candidates(day_df, day)
        if cands.empty:
            continue
        c = cands[cands.slot == int(SIGNAL)].copy()
        if c.empty:
            continue
        prices = sim.day_prices(day_df)
        close_exit = daily_close(ed)
        c["entry"] = [sim.next_open(prices.get(s, {"mi": np.array([])}), int(SIGNAL))
                      if s in prices else np.nan for s in c.symbol]
        c["exit_px"] = c.symbol.map(close_exit)
        c = c[(c.entry > 0) & (c.exit_px > 0)].copy()
        if c.empty:
            continue
        c["ret_t5"] = c.exit_px / c.entry - 1 - COST
        c["day"] = day
        c[["day", "symbol", "entry", "exit_px", "ret_t5"] + m.FEATURES].to_parquet(out, index=False)


def load_days(days):
    frames = []
    for day in days:
        p = f"{CACHE}/{day}.parquet"
        if os.path.exists(p):
            frames.append(pd.read_parquet(p))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def nearest_anchor(cal, d):
    i = cal.index(d) if d in cal else np.searchsorted(cal, d)
    return cal[min(i, len(cal) - 1)]


def run_anchor(cal, A, inst):
    i = cal.index(A)
    if i < 25:
        print(f"[{A}] not enough history"); return None
    tr_end = i - HORIZON
    tr_days = cal[tr_end - 20:tr_end]
    te_days = cal[i:i + 10]
    tr = load_days(tr_days)
    te = load_days(te_days)
    if tr.empty or te.empty:
        print(f"[{A}] empty train/test cache"); return None
    tr = tr.dropna(subset=["ret_t5"])
    te = te.dropna(subset=["ret_t5"])
    if len(tr) < 1000 or te.empty:
        print(f"[{A}] insufficient rows train={len(tr)} test={len(te)}"); return None
    model = LGBMRegressor(n_estimators=300, learning_rate=0.05, num_leaves=15,
                          min_child_samples=200, subsample=0.8, colsample_bytree=0.8,
                          objective="huber", random_state=7, n_jobs=4)
    model.fit(tr[m.FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0), tr.ret_t5)
    te = te.copy()
    te["pred"] = model.predict(te[m.FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0))
    ics = []; top_rets = []; all_rets = []; rand_rets = []
    rng = np.random.default_rng(20261110)
    for day, g in te.groupby("day"):
        if len(g) < 20: continue
        ics.append(g[["pred", "ret_t5"]].corr(method="spearman").iloc[0, 1])
        top = g.nlargest(20, "pred")
        top_rets.append(top.ret_t5.mean())
        all_rets.append(g.ret_t5.mean())
        ridx = rng.choice(g.index.to_numpy(), size=min(20, len(g)), replace=False)
        rand_rets.append(g.loc[ridx, "ret_t5"].mean())
    if not ics:
        print(f"[{A}] no test days"); return None
    ic = float(np.mean(ics)); ic_std = float(np.std(ics, ddof=1)) if len(ics) > 1 else np.nan
    res = {"anchor": A, "train": f"{tr_days[0]}~{tr_days[-1]}", "test": f"{te_days[0]}~{te_days[-1]}",
           "n_train": len(tr), "n_test": len(te), "days": len(ics),
           "ic": round(ic, 4), "icir": round(ic / ic_std, 2) if ic_std and ic_std > 0 else np.nan,
           "top20_t5": round(float(np.mean(top_rets)), 4),
           "all_t5": round(float(np.mean(all_rets)), 4),
           "rand20_t5": round(float(np.mean(rand_rets)), 4),
           "excess": round(float(np.mean(top_rets) - np.mean(all_rets)), 4),
           "hit": round(float(np.mean([r > 0 for r in top_rets])), 3)}
    print(f"[{A}] IC={res['ic']:+.3f} ICIR={res['icir']} top20={res['top20_t5']:+.2%} "
          f"all={res['all_t5']:+.2%} excess={res['excess']:+.2%} hit={res['hit']:.0%}", flush=True)
    return res


def main():
    cal = cal_days()
    inst = pd.read_parquet(m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]).set_index("Symbol")
    # cache all days needed by anchors: 20 train + 10 test, plus 5-day label horizon
    needed = set()
    for A in ANCHORS:
        i = cal.index(A)
        needed.update(cal[max(0, i - 25):i + 10])
    days = sorted(needed)
    print(f"[cache] {len(days)} days", flush=True)
    build_cache(cal, inst, days)
    rows = []
    for A in ANCHORS:
        r = run_anchor(cal, A, inst)
        if r: rows.append(r)
    df = pd.DataFrame(rows)
    print("\n=== T+5 decay across anchors ===")
    if not df.empty:
        print(df.to_string(index=False))
        df.to_csv("/tmp/t5_decay_results.csv", index=False)
        print("\n6月底/7月 vs 9/10月:")
        early = df[df.anchor <= "20260731"]
        late = df[df.anchor >= "20260901"]
        for name, g in (("early", early), ("late", late)):
            if not g.empty:
                print(f"{name}: n={len(g)} IC={g.ic.mean():+.3f} top20={g.top20_t5.mean():+.2%} "
                      f"excess={g.excess.mean():+.2%} hit={g.hit.mean():.0%}")


if __name__ == "__main__":
    main()
