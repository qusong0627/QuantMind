"""TDX risk screen validation — stage 1: SafeValue panel vs forward returns.

Data source: /data/tdx_bridge/more_info (SafeValue, 2026-10-15..2026-11-27)
             /data/quantdb/1_kline_data/daily_backward (后复权 prices)

Outputs JSON + printed table. Read-only.
"""

from __future__ import annotations

import glob
import json
import os
from collections import defaultdict

import duckdb
import numpy as np
import pandas as pd

MORE_INFO = "/data/tdx_bridge/more_info"
PRICE_GLOB = "/data/quantdb/1_kline_data/daily_backward/dt=*/data.parquet"
PRICE_DELISTED_GLOB = "/data/quantdb/1_kline_data/daily_backward_delisted/dt=*/data.parquet"
OUT_DIR = "/data/tdx_risk_screen_out"


def load_safe_panel() -> pd.DataFrame:
    rows = []
    for p in sorted(glob.glob(os.path.join(MORE_INFO, "date=*", "data.parquet"))):
        day = os.path.basename(os.path.dirname(p)).split("=")[1]
        df = pd.read_parquet(p, columns=["stock_code", "raw"])
        for code, raw in zip(df["stock_code"], df["raw"]):
            try:
                obj = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                obj = {}
            sv = obj.get("SafeValue")
            try:
                sv = float(sv)
            except (TypeError, ValueError):
                sv = np.nan
            rows.append((day, code, sv))
    out = pd.DataFrame(rows, columns=["date", "symbol", "safe_value"])
    out["date"] = pd.to_datetime(out["date"], format="%Y%m%d")
    return out


def load_prices(start: str, end: str) -> pd.DataFrame:
    con = duckdb.connect()
    q = f"""
        SELECT symbol, time, open, close
        FROM read_parquet('{PRICE_GLOB}', hive_partitioning=1)
        WHERE time BETWEEN DATE '{start}' AND DATE '{end}'
    """
    df = con.execute(q).df()
    try:
        q2 = f"""
            SELECT symbol, time, open, close
            FROM read_parquet('{PRICE_DELISTED_GLOB}', hive_partitioning=1)
            WHERE time BETWEEN DATE '{start}' AND DATE '{end}'
        """
        d2 = con.execute(q2).df()
        df = pd.concat([df, d2], ignore_index=True)
    except Exception as exc:  # noqa: BLE001
        print("delisted price load skipped:", exc)
    df["time"] = pd.to_datetime(df["time"])
    return df.sort_values(["symbol", "time"]).reset_index(drop=True)


def add_forward_returns(prices: pd.DataFrame, horizons=(5, 10, 20)) -> pd.DataFrame:
    cal = np.array(sorted(prices["time"].unique()))
    idx = {d: i for i, d in enumerate(cal)}
    by_symbol = {s: g.reset_index(drop=True) for s, g in prices.groupby("symbol")}
    out = []
    for _, row in prices.iterrows():
        g = by_symbol[row.symbol]
        # first bar strictly after signal date
        pos = int(np.searchsorted(g["time"].values, np.datetime64(row.time), side="right"))
        if pos >= len(g):
            continue
        entry = g.iloc[pos]
        rec = {
            "symbol": row.symbol,
            "signal_date": row.time,
            "entry_date": entry["time"],
            "entry_open": entry["open"],
        }
        for h in horizons:
            j = pos + h
            rec[f"r{h}"] = (g.iloc[j]["close"] / entry["open"] - 1.0) if j < len(g) else np.nan
        out.append(rec)
    return pd.DataFrame(out)


def summarize(panel: pd.DataFrame, fwd: pd.DataFrame, horizons=(5, 10, 20)) -> dict:
    df = panel.merge(fwd, left_on=["date", "symbol"], right_on=["signal_date", "symbol"], how="inner")
    df["bucket"] = np.where(df["safe_value"] < 50, "safe_lt50", "safe_ge50")
    # daily equal-weight benchmark for excess
    result = {}
    for h in horizons:
        col = f"r{h}"
        rows = []
        for d, g in df.dropna(subset=[col]).groupby("date"):
            bench = g[col].mean()
            for b, gb in g.groupby("bucket"):
                rows.append(
                    {
                        "date": d,
                        "bucket": b,
                        "n": len(gb),
                        "mean": gb[col].mean(),
                        "median": gb[col].median(),
                        "win": (gb[col] > 0).mean(),
                        "lt_minus10": (gb[col] < -0.10).mean(),
                        "lt_minus20": (gb[col] < -0.20).mean(),
                        "excess_vs_ew": gb[col].mean() - bench,
                    }
                )
        rd = pd.DataFrame(rows)
        agg = rd.groupby("bucket").agg(
            n_days=("date", "nunique"),
            avg_n=("n", "mean"),
            mean=("mean", "mean"),
            median=("median", "mean"),
            win=("win", "mean"),
            lt_minus10=("lt_minus10", "mean"),
            lt_minus20=("lt_minus20", "mean"),
            excess_vs_ew=("excess_vs_ew", "mean"),
        )
        result[f"T+{h}"] = agg.round(5).to_dict(orient="index")
    # cohort by first available signal per symbol
    first = df.sort_values("date").groupby("symbol").first().reset_index()
    cohort = {}
    for h in horizons:
        col = f"r{h}"
        g = first.dropna(subset=[col])
        for b, gb in g.groupby("bucket"):
            cohort.setdefault(f"T+{h}", {})[b] = {
                "n": int(len(gb)),
                "mean": round(float(gb[col].mean()), 5),
                "median": round(float(gb[col].median()), 5),
                "win": round(float((gb[col] > 0).mean()), 5),
                "lt_minus10": round(float((gb[col] < -0.10).mean()), 5),
            }
    result["first_signal_cohort"] = cohort
    return result


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    print("loading SafeValue panel ...")
    panel = load_safe_panel()
    print("panel", panel.shape, "dates", panel.date.min(), panel.date.max())
    print(panel.groupby("date").size().to_string())
    print("safe<50 by date:")
    print(panel.assign(flag=panel.safe_value < 50).groupby("date")["flag"].sum().to_string())

    print("loading prices ...")
    prices = load_prices("2026-09-15", "2026-12-31")
    print("prices", prices.shape, prices.time.min(), prices.time.max())

    print("computing forward returns ...")
    fwd = add_forward_returns(prices, (5, 10, 20))
    print("fwd", fwd.shape)

    panel.to_parquet(os.path.join(OUT_DIR, "safevalue_panel.parquet"), index=False)
    fwd.to_parquet(os.path.join(OUT_DIR, "forward_returns.parquet"), index=False)

    summary = summarize(panel, fwd)
    with open(os.path.join(OUT_DIR, "safevalue_forward.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2, default=str)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
