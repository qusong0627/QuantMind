#!/usr/bin/env python3
"""10-day + 15-day touch_120 ensemble portfolio simulation."""
from __future__ import annotations
import importlib.util
import numpy as np
import pandas as pd

def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod

sim = load_mod("sim", "/app/backend/scripts/stock_classifier/l2_portfolio_sim.py")
m = sim.m

UP_10 = ["20261016","20261019","20261020","20261021","20261022","20261023","20261026","20261027","20261028","20261029"]
UP_15 = ["20261009","20261012","20261013","20261014","20261015","20261016","20261019","20261020","20261021","20261022","20261023","20261026","20261027","20261028","20261029"]
DOWN_10 = ["20261012","20261013","20261014","20261015","20261016","20261019","20261020","20261021","20261022","20261023"]
DOWN_15 = ["20260924","20260928","20260929","20260930","20261008","20261009","20261012","20261013","20261014","20261015","20261016","20261019","20261020","20261021","20261022"]
UP_TEST = ["20261102","20261103","20261104","20261105","20261106"]
DOWN_TEST = ["20261026","20261027","20261028","20261029","20261030"]


def ensemble_scores(test_days, train_a, train_b, cal, inst):
    print("[model] load/train 10d+15d ...", flush=True)
    a_clf, a_reg = sim.train_model(train_a, cal, inst, family="lgb", label_mode="touch120", ret_col="ret_1450")
    b_clf, b_reg = sim.train_model(train_b, cal, inst, family="lgb", label_mode="touch120", ret_col="ret_1450")
    scores = {}
    for day in test_days:
        print(f"[prep] {day}", flush=True)
        day_df, cand = sim.test_day_data(cal, inst, day)
        if cand.empty:
            scores[day] = {"day_df": day_df, "cand": cand}
            continue
        X = cand[m.FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0)
        c = cand.copy()
        p_a = a_clf.predict_proba(X)[:, 1]; r_a = a_reg.predict(X)
        p_b = b_clf.predict_proba(X)[:, 1]; r_b = b_reg.predict(X)
        c["p"] = (p_a + p_b) / 2.0
        c["pred_ret"] = (r_a + r_b) / 2.0
        scores[day] = {"day_df": day_df, "cand": c}
    return scores


def run(label, test_days, scores, cal):
    print(f"\n=== ensemble {label} ===")
    for exit_mode in ("fixed1030", "weak"):
        for buy_mode in ("seal", "mix", "ev"):
            eq, tr = sim.simulate(test_days, scores, cal, exit_mode=exit_mode,
                                  buy_mode=buy_mode, p_min=0.3, max_per_slot=1, verbose=False)
            if eq.empty: continue
            cum = eq.equity.iloc[-1] / 1_000_000 - 1
            dd = (eq.equity / eq.equity.cummax() - 1).min()
            sells = tr[tr.side == "SELL"]
            win = (sells.ret > 0).mean() if len(sells) else np.nan
            print(f"{exit_mode:10s} {buy_mode:4s}: cum={cum:+.2%} dd={dd:.2%} "
                  f"trades={len(tr)//2} win={win:.2%} avg={sells.ret.mean():+.3%}", flush=True)


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(m.INST, columns=["Symbol","rs_hyname","J_start","IsSTGP"]).set_index("Symbol")
    s_up = ensemble_scores(UP_TEST, UP_10, UP_15, cal, inst)
    run("UP 10d+15d", UP_TEST, s_up, cal)
    s_dn = ensemble_scores(DOWN_TEST, DOWN_10, DOWN_15, cal, inst)
    run("DOWN 10d+15d", DOWN_TEST, s_dn, cal)


if __name__ == "__main__":
    main()
