"""板块热度代理指标（2010+ 派生）。

开盘啦板块排名源端只有 2023+；这里用「同花顺成员历史 + QuantDB 日线」按日计算
等权代理分：成员等权涨幅、中位涨幅、成交额、涨停家数，并在同类型内排名。

**不是开盘啦原 score**，字段以 ``proxy`` 语义命名，仅用于相对排序/回测。
"""

from __future__ import annotations

import duckdb
import pandas as pd

from . import store


def _load_day(con: duckdb.DuckDBPyConnection, day: int) -> pd.DataFrame:
    path = (
        store.QUANTDB_DIR
        / "1_kline_data"
        / "daily_unadjusted"
        / f"dt={day}"
        / "data.parquet"
    )
    if not path.is_file():
        return pd.DataFrame()
    return con.execute(
        f"SELECT symbol, close, amount FROM read_parquet('{path}')"
    ).fetchdf()


def run_plates_proxy(
    start: int = 20100104, end: int = 20991231, resume: bool = True
) -> dict:
    intervals_path = store.event_dir() / "ths_members" / "intervals.parquet"
    if not intervals_path.is_file():
        raise FileNotFoundError(
            "缺少 ths_members/intervals.parquet，先运行 backfill_market_events.py ths"
        )
    intervals = pd.read_parquet(intervals_path)[
        ["plate_code", "plate_name", "kind", "symbol", "time_in", "time_out"]
    ]
    intervals["time_in"] = intervals["time_in"].astype(str)
    intervals["time_out"] = (
        intervals["time_out"].astype(str).replace("None", None).replace("nan", None)
    )

    cp = store.Checkpoint()
    con = duckdb.connect()
    con.register("intervals", intervals)
    days = store.trading_days(start, end)
    prev_close: dict[str, float] = {}
    done = skipped = empty = rows_total = 0

    try:
        for day in days:
            key = str(day)
            df = _load_day(con, day)
            if resume and cp.status("plates_proxy_day", key) == "done":
                for sym, close in zip(df["symbol"], df["close"], strict=False):
                    prev_close[sym] = float(close)
                skipped += 1
                continue
            if df.empty:
                cp.mark("plates_proxy_day", key, "missing")
                continue

            df["pct"] = [
                (float(c) / prev_close[s] - 1) * 100 if prev_close.get(s) else None
                for s, c in zip(df["symbol"], df["close"], strict=False)
            ]
            df["amount_wan"] = pd.to_numeric(df["amount"], errors="coerce")
            ev_path = (
                store.event_dir() / "limit_up_events" / f"dt={day}" / "data.parquet"
            )
            ev = pd.read_parquet(ev_path) if ev_path.is_file() else pd.DataFrame()
            limit_syms = set(ev["symbol"]) if "symbol" in ev.columns else set()
            df["is_limit"] = df["symbol"].isin(limit_syms).astype(int)
            bars = df[["symbol", "pct", "amount_wan", "is_limit"]].dropna(
                subset=["pct"]
            )
            con.register("bars", bars)
            iso = store.iso(day)
            out = con.execute(
                """
                SELECT i.plate_code,
                       any_value(i.plate_name) AS plate_name,
                       any_value(i.kind) AS kind,
                       count(*) AS member_count,
                       avg(b.pct) AS mean_pct,
                       median(b.pct) AS median_pct,
                       sum(b.amount_wan) AS amount_wan,
                       sum(b.is_limit) AS limit_up_count
                FROM intervals i
                JOIN bars b ON b.symbol = i.symbol
                WHERE i.time_in <= ? AND (i.time_out IS NULL OR i.time_out > ?)
                GROUP BY i.plate_code
                """,
                [iso, iso],
            ).fetchdf()
            con.unregister("bars")
            if out.empty:
                empty += 1
                cp.mark("plates_proxy_day", key, "empty")
                for sym, close in zip(df["symbol"], df["close"], strict=False):
                    prev_close[sym] = float(close)
                continue
            out.insert(0, "date", day)
            out["rank_ret"] = (
                out.groupby("kind")["mean_pct"]
                .rank(method="dense", ascending=False)
                .astype("Int64")
            )
            out["rank_amount"] = (
                out.groupby("kind")["amount_wan"]
                .rank(method="dense", ascending=False)
                .astype("Int64")
            )
            store.write_partition("plates_rank_proxy", day, out)
            rows_total += len(out)
            done += 1
            cp.mark("plates_proxy_day", key, "done", f"rows={len(out)}")
            for sym, close in zip(df["symbol"], df["close"], strict=False):
                prev_close[sym] = float(close)
            if done % 200 == 0:
                print(f"[plates-proxy] {iso} done={done} rows={rows_total}", flush=True)
    finally:
        con.close()
        cp.close()

    stats = {
        "job": "plates_proxy",
        "days_total": len(days),
        "days_done": done,
        "days_skipped": skipped,
        "days_empty": empty,
        "rows": rows_total,
        "first_day": days[0] if days else None,
        "last_day": days[-1] if days else None,
    }
    store.update_manifest(
        "plates_rank_proxy",
        {
            "source": "derived: THS membership intervals + QuantDB daily_unadjusted",
            "start": stats["first_day"],
            "end": stats["last_day"],
            "caveats": [
                "等权代理，不是开盘啦原 score",
                "成员按同花顺历史区间；覆盖起点之前板块不参与",
                "实测 2010-2015 日线含退市股（有成交日），无幸存者偏差",
            ],
            "stats": stats,
        },
    )
    return stats
