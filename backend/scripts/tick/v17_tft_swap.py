#!/usr/bin/env python3
"""Swap the model block to the 273-feature nativetft and run Oct/Nov.

Caveat that shapes the design: the TFT predicts only 593 names market-wide and
just 126 of them are in the tradeable L2 panel. Feeding it into the daily score
unchanged would leave 86% of candidates with a neutral model block, which
measures nothing. So the model defines the universe here:

  universe = names that HAVE a TFT score that day AND are tradeable

and the same universe is used for both models, so the only difference is which
model ranks them.

Scores are PIT-shifted by one trading day before use (a score computed from
day T's close can only be acted on at T+1).
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess

import pandas as pd
import psycopg2

MODEL_ID = "mdl_cust_train_20260917064612_33659b62_754461be"
OUT = "/data/l2_study/rolling"
PANEL10 = "/data/l2_study/panel_2026"
PANEL11 = "/data/l2_study/panel_202611"
BASE = ["--capital", "500000", "--day-filter", "0.45", "--buy-dip", "-0.015",
        "--entry-pct-max", "1.01", "--stop", "1.0", "--sell-rise", "0.010",
        "--hold-days", "3", "--passive-buy", "--vol-size", "--exit-breadth", "0.45",
        "--max-vol-pace", "1.0", "--max-fall-score", "0.95",
        "--strict-fill", "--fill-start", "1",
        "--fall-table", "/data/l2_study/fall_model_pit.parquet"]


def pull_tft() -> pd.DataFrame:
    c = psycopg2.connect(host="db", port=5432, dbname="quantmind",
                         user="quantmind", password="quantmind2026")
    d = pd.read_sql(
        "select trade_date::text as d, symbol, rank_pct from engine_signal_scores "
        "where model_version=%s", c, params=(MODEL_ID,))
    d = d.drop_duplicates(["d", "symbol"], keep="last")
    d["day"] = d.d.str.replace("-", "")
    return d[["day", "symbol", "rank_pct"]]


def pit_shift(d, calendar):
    days = sorted(calendar)
    nxt = {days[i]: days[i + 1] for i in range(len(days) - 1)}
    d = d.copy()
    d["day"] = d.day.map(nxt)
    return d.dropna(subset=["day"])


def build_score(start, end, model, out):
    cmd = ["python", "backend/scripts/tick/v2_daily_score.py",
           "--start", start, "--end", end, "--top", "0",
           "--breadth", "/data/l2_study/panel_2026/stock_breadth.parquet",
           "--model", model, "--model-weight", "4", "--out", out]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-600:])
    return pd.read_parquet(out)


def restrict_to_tft(ds, tft_days):
    """Keep only (day, symbol) rows the TFT actually scored, then re-rank."""
    m = ds.merge(tft_days, on=["day", "symbol"], how="inner")
    m["rank"] = m.groupby("day").score.rank(ascending=False, method="first").astype(int) - 1
    return m


def run(panel, score, a, b):
    cmd = (["python", "backend/scripts/tick/v2_cycle_sim.py"] + BASE
           + ["--panel", panel, "--score", score, "--start", a, "--end", b])
    o = subprocess.run(cmd, capture_output=True, text=True).stdout
    m = re.search(r"\[result\] final=([\d,]+) ret=([+-][\d.]+)% mdd=([+-][\d.]+)% trades=(\d+)", o)
    if not m:
        return None
    try:
        ex = pd.read_csv(f"{panel}/cyc_daily.csv").mv_ratio.mean()
    except Exception:  # noqa: BLE001
        ex = float("nan")
    return {"ret": float(m.group(2)), "mdd": float(m.group(3)), "n": int(m.group(4)), "exp": ex}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20260920")
    ap.add_argument("--end", default="20261110")
    args = ap.parse_args()

    cal = sorted(os.path.basename(p)[5:13]
                 for p in __import__("glob").glob(f"{PANEL11}/date=*.parquet"))
    cal += sorted(os.path.basename(p)[5:13]
                  for p in __import__("glob").glob(f"{PANEL10}/date=*.parquet"))
    cal = sorted(set(cal))

    t = pull_tft()
    print(f"[tft] rows={len(t)} days={t.day.nunique()} {t.day.min()}~{t.day.max()}",
          flush=True)
    t = pit_shift(t, cal)
    t = t.rename(columns={"rank_pct": "m_score"})
    p = f"{OUT}/m_score_tft273_pit.parquet"
    t[["day", "symbol", "m_score"]].to_parquet(p, index=False)
    print(f"[tft] pit rows={len(t)} days={t.day.nunique()} {t.day.min()}~{t.day.max()}",
          flush=True)

    ds_tft = build_score(args.start, args.end, p, f"{PANEL10}/ds_tft273.parquet")
    ds_roll = build_score(args.start, args.end, f"{OUT}/m_score_2026_pit.parquet",
                          f"{PANEL10}/ds_roll_x.parquet")
    keep = t[["day", "symbol"]].drop_duplicates()
    a = restrict_to_tft(ds_tft, keep)
    b = restrict_to_tft(ds_roll, keep)
    fa, fb = f"{PANEL10}/ds_tft273_u.parquet", f"{PANEL10}/ds_roll_u.parquet"
    a.to_parquet(fa, index=False)
    b.to_parquet(fb, index=False)
    print(f"[universe] TFT 受限池: 每日 {int(a.groupby('day').size().median())} 只 "
          f"(滚动分同池 {int(b.groupby('day').size().median())} 只)", flush=True)

    WIN = [("2026-10", PANEL10, "20261008", "20261021"),
           ("2026-11", PANEL11, "20261022", "20261110")]
    for name, panel, s, e in WIN:
        r1 = run(panel, fa, s, e)
        r2 = run(panel, fb, s, e)
        r3 = run(panel, f"{PANEL10}/ds_tft273.parquet", s, e)
        for lbl, r in (("TFT273(同池)", r1), ("滚动分(同池)", r2), ("TFT273(全池)", r3)):
            if r:
                print(f"  {name} {lbl:14s} 收益{r['ret']:+6.2f}% 回撤{r['mdd']:+6.2f}% "
                      f"笔数{r['n']:3d} 敞口{r['exp']:.2f} 收益/敞口{r['ret']/r['exp']:5.1f}",
                      flush=True)
            else:
                print(f"  {name} {lbl:14s} no trades", flush=True)


if __name__ == "__main__":
    main()
