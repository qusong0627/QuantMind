"""用 zzshare（同花顺行业历史归属）构建 PIT 行业表。

只写 ``2_base_sector/industry_pit/industry_pit.parquet``，不修改 QuantDB 上游
l1_factors / instrument_detail。数据来源：zzshare `ths_boards` +
`ths_board_members(history=True)`（time_in/time_out 左闭右开）。
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import duckdb
import pandas as pd

REPO = Path(__file__).resolve().parents[2]


def _suffix(bare: str) -> str:
    s = str(bare).strip()
    if "." in s:
        return s
    if s.startswith(("6", "9")):
        return f"{s}.SH"
    if s.startswith(("0", "2", "3")):
        return f"{s}.SZ"
    if s.startswith(("4", "8")) or s.startswith("920"):
        return f"{s}.BJ"
    return s


def fetch_intervals(asof: str) -> pd.DataFrame:
    token = os.environ.get("ZZSHARE_TOKEN") or Path(
        os.path.expanduser("~/.config/zzshare/token")
    ).read_text().strip()
    from zzshare.client import DataApi

    api = DataApi(token=token, timeout=(10, 60), max_retries=2)
    rows: list[dict] = []
    try:
        boards = api.ths_boards(kind="industry", date=asof)
        items = boards.get("items") if isinstance(boards, dict) else []
        # level=2 + 881xxx = 同花顺细分行业；level=1 是门类，太粗
        # 只用 level2 细分行业（881xxx）；level1 的 board_members 历史不完整，
        # 强加 fallback 会把覆盖率从 78% 拉到 16%，不可取。
        picked = [
            b for b in items
            if int(b.get("industry_level") or 0) == 2
            and str(b.get("plate_code") or "").startswith("881")
        ]
        print(f"industry boards level2: {len(picked)}")
        for i, board in enumerate(picked, 1):
            code = str(board["plate_code"])
            # 50 req/min 硬限流：先节拍，再对限流做一次退避重试
            time.sleep(1.35)
            try:
                try:
                    resp = api.ths_board_members(
                        kind="industry", code=code, date=asof, history=True
                    )
                except Exception as _exc:
                    if "Rate limit" in str(_exc):
                        time.sleep(10)
                        resp = api.ths_board_members(
                            kind="industry", code=code, date=asof, history=True
                        )
                    else:
                        raise
                for item in (resp.get("items") if isinstance(resp, dict) else []) or []:
                    rows.append({
                        "symbol": _suffix(item.get("stock_code")),
                        "industry_code": code,
                        "industry_name": str(item.get("plate_name") or ""),
                        "industry_level": int(board.get("industry_level") or 0),
                        "time_in": item.get("time_in"),
                        "time_out": item.get("time_out"),
                    })
            except Exception as exc:  # noqa: BLE001
                print(f"  board {code} failed: {exc}")
            if i % 20 == 0:
                print(f"  {i}/{len(picked)} boards, intervals={len(rows)}")
    finally:
        api.close()
    df = pd.DataFrame(rows).dropna(subset=["symbol", "industry_code", "time_in"])
    df["time_in"] = pd.to_datetime(df["time_in"], errors="coerce")
    df["time_out"] = pd.to_datetime(df["time_out"], errors="coerce")
    return df.dropna(subset=["time_in"]).drop_duplicates(
        ["symbol", "industry_code", "time_in", "time_out"]
    )


def materialize(intervals: pd.DataFrame, pit_universe: Path, out: Path) -> dict:
    out.parent.mkdir(parents=True, exist_ok=True)
    raw = out.parent / "_intervals.parquet"
    # 行业编码数值化：881xxx 保留；T01 门类映射到 90000+序号，稳定且非负
    _t_codes = {
        code: 90000 + i
        for i, code in enumerate(sorted(
            str(c) for c in intervals["industry_code"].dropna().unique()
            if not str(c).isdigit()
        ))
    }
    intervals["industry_code_num"] = intervals["industry_code"].map(
        lambda c: int(c) if str(c).isdigit() else _t_codes.get(str(c), 99999)
    )
    intervals.to_parquet(raw, index=False)
    con = duckdb.connect()
    try:
        con.execute(
            """
            CREATE TEMP TABLE u AS
            SELECT DISTINCT symbol, CAST(trade_date AS DATE) AS trade_date
            FROM read_parquet(?)
            """,
            [str(pit_universe)],
        )
        con.execute(
            """
            CREATE TEMP TABLE i AS
            SELECT symbol, industry_code_num, industry_name, industry_level,
                   CAST(time_in AS DATE) AS time_in,
                   CAST(time_out AS DATE) AS time_out
            FROM read_parquet(?)
            """,
            [str(raw)],
        )
        con.execute(
            """
            CREATE TEMP TABLE joined AS
            SELECT u.symbol, u.trade_date, i.industry_code_num AS industry_code,
                   i.industry_name, i.industry_level
            FROM u LEFT JOIN i
              ON u.symbol = i.symbol
             AND u.trade_date >= i.time_in
             AND (i.time_out IS NULL OR u.trade_date < i.time_out)
            QUALIFY row_number() OVER (
                PARTITION BY u.symbol, u.trade_date
                ORDER BY i.industry_level DESC, i.time_in DESC NULLS LAST
            ) = 1
            """
        )
        con.execute(
            "COPY (SELECT * FROM joined ORDER BY trade_date, symbol) "
            "TO '" + str(out) + "' WITH (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        summary = con.execute(
            """
            SELECT count(*) AS rows, count(DISTINCT symbol) AS symbols,
                   sum(CASE WHEN industry_code IS NULL THEN 1 ELSE 0 END) AS missing_rows,
                   min(trade_date), max(trade_date)
            FROM joined
            """
        ).fetchone()
        yearly = con.execute(
            "SELECT year(trade_date) y, count(*) n, "
            "sum(CASE WHEN industry_code IS NULL THEN 1 ELSE 0 END) miss "
            "FROM joined GROUP BY 1 ORDER BY 1"
        ).fetchall()
    finally:
        con.close()
    audit = {
        "path": str(out),
        "intervals": int(len(intervals)),
        "rows": int(summary[0]),
        "symbols": int(summary[1]),
        "missing_rows": int(summary[2] or 0),
        "coverage_pct": round(100.0 * (1 - (summary[2] or 0) / max(1, summary[0])), 2),
        "ready_for_training": bool((summary[2] or 0) / max(1, summary[0]) <= 0.05),
        "min_date": str(summary[3]),
        "max_date": str(summary[4]),
        "yearly": [{"year": int(y), "rows": int(n), "missing": int(m or 0)} for y, n, m in yearly],
    }
    (out.parent / "industry_pit_audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return audit


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quantdb", default="/data/quantdb")
    ap.add_argument("--asof", default="2026-12-04")
    ap.add_argument("--pit-universe", default="")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    root = Path(args.quantdb)
    pit = Path(args.pit_universe) if args.pit_universe else root / "5_technical_derived" / "pit_universe" / "pit_universe.parquet"
    out = Path(args.out) if args.out else root / "2_base_sector" / "industry_pit" / "industry_pit.parquet"
    intervals = fetch_intervals(args.asof)
    print(f"intervals: {len(intervals)} symbols={intervals['symbol'].nunique()}")
    audit = materialize(intervals, pit, out)
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
