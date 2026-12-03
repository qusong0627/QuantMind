#!/usr/bin/env python3
"""事件回填验收：派生涨停家数 vs zzshare 情绪快照/涨停明细，龙虎榜抽样。

用法::

    python backend/scripts/validate_event_backfill.py
    python backend/scripts/validate_event_backfill.py --start 20190901 --end 20261202
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
EVENTS = Path(
    __import__("os").environ.get("QM_EVENT_STORE_DIR", ROOT / "data/quantcustom/events")
)


def _breadth(start: int, end: int) -> pd.DataFrame:
    p = EVENTS / "breadth" / "dt=*" / "data.parquet"
    if not list(EVENTS.glob("breadth/dt=*")):
        return pd.DataFrame()
    return (
        duckdb.connect()
        .execute(
            f"""
        SELECT CAST(date AS BIGINT) AS date, limit_up_count, max_streak
        FROM read_parquet('{p}', hive_partitioning=1, union_by_name=true)
        WHERE CAST(date AS BIGINT) BETWEEN ? AND ?
        QUALIFY row_number() OVER (PARTITION BY date ORDER BY date) = 1
        ORDER BY date
        """,
            [start, end],
        )
        .fetchdf()
    )


def _vendor_daily(start: int, end: int) -> pd.DataFrame:
    """vendor 涨停明细 ∪ 涨停原因（uplimit_stocks 覆盖不全，单用会低估）。"""
    p = EVENTS / "limit_up_vendor" / "dt=*" / "data.parquet"
    if not list(EVENTS.glob("limit_up_vendor/dt=*")):
        return pd.DataFrame()
    union_sql = f"""
        SELECT CAST(dt AS BIGINT) AS date, stock_code
        FROM read_parquet('{p}', hive_partitioning=1, union_by_name=true)
        WHERE CAST(dt AS BIGINT) BETWEEN ? AND ?
    """
    rp = EVENTS / "limit_up_reason" / "dt=*" / "data.parquet"
    if list(EVENTS.glob("limit_up_reason/dt=*")):
        union_sql += f"""
        UNION
        SELECT CAST(dt AS BIGINT) AS date, stock_code
        FROM read_parquet('{rp}', hive_partitioning=1, union_by_name=true)
        WHERE CAST(dt AS BIGINT) BETWEEN ? AND ?
        """
        params = [start, end, start, end]
    else:
        params = [start, end]
    return (
        duckdb.connect()
        .execute(
            f"SELECT date, count(DISTINCT stock_code) AS vendor_unique FROM ({union_sql}) GROUP BY 1 ORDER BY 1",
            params,
        )
        .fetchdf()
    )


def _nonst_daily(start: int, end: int) -> pd.DataFrame:
    p = EVENTS / "limit_up_events" / "dt=*" / "data.parquet"
    if not list(EVENTS.glob("limit_up_events/dt=*")):
        return pd.DataFrame()
    return (
        duckdb.connect()
        .execute(
            f"""
        SELECT CAST(dt AS BIGINT) AS date,
               count(*) FILTER (WHERE coalesce(is_st_guess, false) = false) AS limit_up_nonst
        FROM read_parquet('{p}', hive_partitioning=1, union_by_name=true)
        WHERE CAST(dt AS BIGINT) BETWEEN ? AND ?
        GROUP BY 1 ORDER BY 1
        """,
            [start, end],
        )
        .fetchdf()
    )


def _hot_day() -> pd.DataFrame:
    f = EVENTS / "sentiment" / "market_hot_day.parquet"
    if not f.is_file():
        return pd.DataFrame()
    df = pd.read_parquet(f)
    if "date" in df.columns:
        df["date"] = pd.to_numeric(
            df["date"].astype(str).str.replace("-", "", regex=False)
        )
    return df


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=20190901)
    ap.add_argument("--end", type=int, default=20991231)
    args = ap.parse_args()

    out: dict[str, object] = {"range": [args.start, args.end]}
    breadth = _breadth(args.start, args.end)
    if breadth.empty:
        out["breadth"] = "missing"
    else:
        out["breadth"] = {
            "days": int(len(breadth)),
            "first": int(breadth["date"].min()),
            "last": int(breadth["date"].max()),
            "limit_up_mean": round(float(breadth["limit_up_count"].mean()), 2),
            "max_streak": int(breadth["max_streak"].max()),
        }

    hot = _hot_day()
    if not breadth.empty and not hot.empty and "zt_num" in hot.columns:
        m = breadth.merge(hot[["date", "zt_num"]], on="date", how="inner")
        if len(m):
            diff = (
                m["limit_up_count"] - pd.to_numeric(m["zt_num"], errors="coerce")
            ).abs()
            out["vs_hot_day"] = {
                "days": int(len(m)),
                "corr": round(float(m["limit_up_count"].corr(m["zt_num"])), 4),
                "mean_abs_diff": round(float(diff.mean()), 2),
                "p90_abs_diff": round(float(diff.quantile(0.9)), 2),
            }
    else:
        out["vs_hot_day"] = "missing sentiment/market_hot_day.parquet"

    nonst = _nonst_daily(args.start, args.end)
    if not nonst.empty and not hot.empty and "zt_num" in hot.columns:
        m = nonst.merge(hot[["date", "zt_num"]], on="date", how="inner")
        if len(m):
            diff = (
                m["limit_up_nonst"] - pd.to_numeric(m["zt_num"], errors="coerce")
            ).abs()
            signed = m["limit_up_nonst"] - pd.to_numeric(m["zt_num"], errors="coerce")
            out["vs_hot_day_nonst"] = {
                "days": int(len(m)),
                "corr": round(float(m["limit_up_nonst"].corr(m["zt_num"])), 4),
                "mean_signed_diff": round(float(signed.mean()), 2),
                "mean_abs_diff": round(float(diff.mean()), 2),
                "p90_abs_diff": round(float(diff.quantile(0.9)), 2),
            }
    else:
        out["vs_hot_day_nonst"] = "missing"

    vendor = _vendor_daily(args.start, args.end)
    if not breadth.empty and not vendor.empty:
        m = breadth.merge(vendor, on="date", how="inner")
        diff = (m["limit_up_count"] - m["vendor_unique"]).abs()
        out["vs_vendor_union"] = {
            "days": int(len(m)),
            "corr": round(float(m["limit_up_count"].corr(m["vendor_unique"])), 4),
            "mean_abs_diff": round(float(diff.mean()), 2),
            "p90_abs_diff": round(float(diff.quantile(0.9)), 2),
        }
    else:
        out["vs_vendor"] = "missing limit_up_vendor"

    lhb_days = sorted(EVENTS.glob("lhb/dt=*"))
    out["lhb"] = {
        "days": len(lhb_days),
        "first": lhb_days[0].name.split("=")[1] if lhb_days else None,
        "last": lhb_days[-1].name.split("=")[1] if lhb_days else None,
    }
    ths = EVENTS / "ths_members" / "intervals.parquet"
    if ths.is_file():
        df = pd.read_parquet(ths)
        out["ths_members"] = {
            "boards": int(df["plate_code"].nunique()),
            "intervals": int(len(df)),
            "earliest_in": str(df["time_in"].min()),
        }
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
