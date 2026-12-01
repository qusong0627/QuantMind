#!/usr/bin/env python3
"""Audit: is a 5% next-day move more likely in (a) CSI300 and (b) strong /
persistently-inflow sectors? No model, just base rates.

Sector strength is causal at the day's close (next-day trade):
- industry flow = mean flow_net_ratio across stocks in the industry;
- flow_5d_sum / flow_pos_days = rolling 5-day sum / positive-day count;
- strong-flow sector = flow_5d_sum > 0 and flow_pos_days >= 4;
- strong-return sector = top 20% of ind_ret_5 each day;
- both = strong flow and strong return.

Universe/label: A-share, price>=2, amount>0, non-ST (current flag), next-day
high / close - 1 >= 5%. CSI300 uses current weights (no PIT membership locally;
this is a caveat). Large-cap proxy = top 300 by 20-day average amount each day
(PIT).
"""
from __future__ import annotations

import importlib.util
import os

import numpy as np
import pandas as pd

spec = importlib.util.spec_from_file_location(
    "tech", "/app/backend/scripts/stock_classifier/l2_technical_feature_study.py")
tech = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tech)
m = tech.m

START, END = "20240101", "20261106"
FACT = "/data/quantdb/6_ml_datasets/l1_l2_factors"
COLS = ["symbol", "date", "open", "high", "low", "close", "amount",
        "flow_net_ratio", "flow_large_net", "ind_ret_5", "ind_ret_20",
        "ind_strength_20", "ind_breadth_up_20", "ind_netflow_rank_20"]


def load_factors(cal):
    frames = []
    for d in cal:
        if not (START <= d <= END):
            continue
        p = f"{FACT}/dt={d}/data.parquet"
        if not os.path.exists(p):
            continue
        df = pd.read_parquet(p, columns=COLS)
        df["date"] = d
        frames.append(df)
    df = pd.concat(frames, ignore_index=True)
    df = df.sort_values(["symbol", "date"], kind="mergesort")
    return df


def main():
    cal = m.cal_days()
    inst = pd.read_parquet(
        m.INST, columns=["Symbol", "rs_hyname", "J_start", "IsSTGP"]
    ).set_index("Symbol")
    hs300 = set(pd.read_parquet(
        "/data/quantdb/2_base_sector/index_weights/000300.SH.parquet")["Symbol"])

    print("[load] factors ...", flush=True)
    df = load_factors(cal)
    print(f"[load] rows={len(df):,} days={df.date.nunique()}", flush=True)
    df["industry"] = df.symbol.map(inst["rs_hyname"])
    df["is_st"] = df.symbol.map(inst["IsSTGP"]).astype(str).eq("1")
    g = df.groupby("symbol", sort=False)
    df["next_high"] = g["high"].shift(-1)
    df["next_high_ret"] = df.next_high / df.close - 1
    df["label5"] = (df.next_high_ret >= 0.05).astype(float)
    df.loc[df.next_high_ret.isna(), "label5"] = np.nan
    df["amt20"] = g["amount"].transform(
        lambda s: s.rolling(20, min_periods=10).mean())
    df["amt_rank"] = df.groupby("date")["amt20"].rank(pct=True)
    df["is_large_proxy"] = df.amt_rank >= (1 - 300 / df.groupby("date")["symbol"].transform("size"))
    df["is_hs300"] = df.symbol.isin(hs300)

    # industry-day aggregates
    ind = df.groupby(["date", "industry"], sort=False).agg(
        ind_flow=("flow_net_ratio", "mean"),
        ind_ret5=("ind_ret_5", "mean"),
        ind_breadth=("ind_breadth_up_20", "mean"),
        n=("symbol", "size"),
    ).reset_index()
    ind = ind.sort_values(["industry", "date"], kind="mergesort")
    gi = ind.groupby("industry", sort=False)
    ind["flow_5d_sum"] = gi["ind_flow"].transform(
        lambda s: s.rolling(5, min_periods=5).sum())
    ind["flow_pos_days"] = gi["ind_flow"].transform(
        lambda s: (s > 0).astype(int).rolling(5, min_periods=5).sum())
    ind["ret_rank"] = ind.groupby("date")["ind_ret5"].rank(pct=True)
    ind["flow_strong"] = (ind.flow_5d_sum > 0) & (ind.flow_pos_days >= 4)
    ind["ret_strong"] = ind.ret_rank >= 0.8
    df = df.merge(
        ind[["date", "industry", "flow_strong", "ret_strong", "ret_rank",
             "flow_5d_sum", "flow_pos_days"]],
        on=["date", "industry"], how="left")
    df = df[(df.close >= 2) & (df.amount > 0) & (~df.is_st) &
            df.label5.notna() & df.industry.notna()].copy()
    print(f"[sample] rows={len(df):,} days={df.date.nunique()} "
          f"sectors={df.industry.nunique()}", flush=True)

    groups = {
        "all": df,
        "flow_strong": df[df.flow_strong == True],
        "ret_strong": df[df.ret_strong == True],
        "both": df[(df.flow_strong == True) & (df.ret_strong == True)],
        "hs300_now": df[df.is_hs300],
        "large_proxy": df[df.is_large_proxy],
    }
    print("\n=== next-day high >=5% base rate ===")
    for name, sub in groups.items():
        if len(sub) == 0:
            print(name, "empty"); continue
        print(f"{name:14s} rows={len(sub):>9,} days={sub.date.nunique():>4} "
              f"stocks={sub.symbol.nunique():>5} base={sub.label5.mean():.2%}")

    print("\n=== by year ===")
    for y in ("2024", "2025", "2026"):
        print(f"\n{y}")
        for name, sub in groups.items():
            s = sub[sub.date.str.startswith(y)]
            if len(s):
                print(f"  {name:14s} base={s.label5.mean():.2%} rows={len(s):,}")


if __name__ == "__main__":
    main()
