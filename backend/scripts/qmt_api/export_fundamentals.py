"""财务四表全市场导出（Redis RPC）。

用法（容器内）：

    python -m backend.scripts.qmt_api.export_fundamentals --tag qmt_fin_2025_2026
    python -m backend.scripts.qmt_api.export_fundamentals --tables ASHAREINCOME --mode daily
    python -m backend.scripts.qmt_api.export_fundamentals --limit 50 --start 20250101 --end 20261231

模式：

* ``snapshot``（默认）：按 ``m_anntime`` 折叠成公告点，一行 = 一次财报公告，
  附 ``effective_from/effective_to``（该公告在日频时间轴上的生效区间）。
* ``daily``：保留 QMT 的逐日展开（m_timetag 每日一行），体量大。

口径：返回列名与 QMT 一致（如 ``total_equity``、``revenue``、``s_fa_eps_basic``）。
"""

from __future__ import annotations

import argparse
import os
from datetime import date

import pandas as pd

from .client import QmtError, client
from .models import split_batches

DEFAULT_TABLES = ("ASHAREBALANCESHEET", "ASHAREINCOME", "ASHARECASHFLOW", "PERSHAREINDEX")
OUT_DIR = "/data/exports"
DATE_COLS = ("m_timetag", "m_anntime", "m_quarter")


def fetch_universe(http, limit: int = 0) -> list[str]:
    result = http.call("get_stock_list", {"market": 5, "list_type": 1}, source="tdx")
    value = result.get("Value") if isinstance(result, dict) else result
    codes = [str(item["Code"]) for item in (value or [])]
    return codes[:limit] if limit else codes


def fetch_table(rpc, table: str, codes: list[str], start: str, end: str, report_type: str) -> pd.DataFrame:
    return rpc.call(
        "get_financial_data",
        {
            "stock_list": codes,
            "table_list": [table],
            "start_time": start,
            "end_time": end,
            "report_type": report_type,
        },
    )


def parse_column(column) -> tuple[str, str]:
    """RPC 会把 ``(股票, 字段)`` 元组序列化成字符串 ``"('600519.SH', 'revenue')"``。"""
    if isinstance(column, tuple):
        return (str(column[0]), str(column[1]) if len(column) > 1 else "")
    text = str(column).strip()
    if text.startswith("(") and text.endswith(")"):
        parts = [p.strip().strip("'\"") for p in text[1:-1].split(",")]
        if len(parts) == 2:
            return parts[0], parts[1]
    return "", text


def long_frame(df: pd.DataFrame, codes: list[str]) -> pd.DataFrame:
    """把 ``(股票, 字段)`` 多级列宽表拆成带 ``stock_code`` 的长表。"""
    if df is None or len(df.columns) == 0:
        return pd.DataFrame()
    parsed = {column: parse_column(column) for column in df.columns}
    frames = []
    for code in codes:
        columns = [c for c, (owner, _field) in parsed.items() if owner == code]
        if not columns:
            continue
        sub = df[columns].copy()
        sub.columns = [parsed[c][1] for c in columns]
        sub = sub.loc[:, [name for name in sub.columns if name]]
        if not len(sub):
            continue
        sub.insert(0, "stock_code", code)
        frames.append(sub.reset_index(drop=True))
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def collapse_by_anntime(df: pd.DataFrame) -> pd.DataFrame:
    """按 ``m_anntime`` 折叠：一行 = 一次财报公告，附带生效区间。"""
    if not len(df) or "m_anntime" not in df.columns or "m_timetag" not in df.columns:
        return df
    ordered = df.sort_values(["stock_code", "m_anntime", "m_timetag"])
    head = ordered.drop_duplicates(subset=["stock_code", "m_anntime"], keep="first")
    span = (
        ordered.groupby(["stock_code", "m_anntime"])["m_timetag"]
        .agg(effective_from="min", effective_to="max")
        .reset_index()
    )
    return head.merge(span, on=["stock_code", "m_anntime"], how="left")


def export_tables(rpc, codes: list[str], tables: tuple[str, ...], args) -> dict[str, pd.DataFrame]:
    results: dict[str, pd.DataFrame] = {}
    for table in tables:
        frames = []
        done = 0
        for batch in split_batches(codes, args.batch):
            done += len(batch)
            try:
                wide = fetch_table(rpc, table, batch, args.start, args.end, args.report_type)
            except QmtError as exc:
                print(f"{table} batch failed: {exc.code} {str(exc)[:100]}", flush=True)
                continue
            long_df = long_frame(wide, batch)
            if len(long_df):
                frames.append(long_df)
            print(f"{table}: {done}/{len(codes)} rows={sum(len(f) for f in frames)}", flush=True)
        if not frames:
            results[table] = pd.DataFrame()
            continue
        df = pd.concat(frames, ignore_index=True)
        if args.mode == "snapshot":
            df = collapse_by_anntime(df)
        results[table] = df.sort_values(["stock_code", "m_timetag" if args.mode == "daily" else "m_anntime"], ignore_index=True)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="QMT 财务四表全市场导出")
    parser.add_argument("--tables", default=",".join(DEFAULT_TABLES))
    parser.add_argument("--start", default="20250101")
    parser.add_argument("--end", default=date.today().strftime("%Y%m%d"))
    parser.add_argument("--report-type", default="report_time", choices=("report_time", "announce_time"))
    parser.add_argument("--mode", default="snapshot", choices=("snapshot", "daily"))
    parser.add_argument("--batch", type=int, default=50)
    parser.add_argument("--limit", type=int, default=0, help="只导前 N 只（冒烟用）")
    parser.add_argument("--tag", default="qmt_fundamentals")
    parser.add_argument("--outdir", default=OUT_DIR)
    args = parser.parse_args()

    http = client("http")
    rpc = client("rpc")
    codes = fetch_universe(http, args.limit)
    print(f"universe={len(codes)} mode={args.mode} tables={args.tables}", flush=True)

    tables = tuple(t.strip().upper() for t in args.tables.split(",") if t.strip())
    results = export_tables(rpc, codes, tables, args)

    os.makedirs(args.outdir, exist_ok=True)
    for table, df in results.items():
        if not len(df):
            print(f"{table}: EMPTY")
            continue
        parquet_path = os.path.join(args.outdir, f"{args.tag}_{table}.parquet")
        df.to_parquet(parquet_path, index=False)
        print(f"{table}: rows={len(df)} codes={df['stock_code'].nunique()} cols={len(df.columns)} -> {parquet_path}")
        if args.mode == "snapshot":
            csv_path = os.path.join(args.outdir, f"{args.tag}_{table}.csv")
            df.to_csv(csv_path, index=False, encoding="utf-8-sig")


if __name__ == "__main__":
    main()
