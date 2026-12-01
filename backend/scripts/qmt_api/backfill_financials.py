"""把 QMT 财务数据补齐到 QuantDB 的 2016 之前（按公告/报告期对齐）。

产物：直接合并进 ``/data/quantdb/3_financial_data/{table}/{symbol}.parquet``
（只追加 2016 之前的行；已存在的 2016+ 行原样保留，按 ``m_timetag`` 去重）。

对齐规则：

* 只写 QMT 与 QuantDB **同名字段**；QuantDB 独有的派生字段在 2010-2015 行留空。
* 行键 = 报告期 ``m_timetag``（季度末），``m_anntime`` 取 QMT 的公告日（PIT 用）。
* QMT 表名映射：balance→ASHAREBALANCESHEET / income→ASHAREINCOME /
  cashflow→ASHARECASHFLOW / pershare_index→PERSHAREINDEX。

用法（容器内，可断点续跑）：

    python -m backend.scripts.qmt_api.backfill_financials --tables balance --limit 50
    python -m backend.scripts.qmt_api.backfill_financials --offset 0 --limit 300
"""

from __future__ import annotations

import argparse
import os
from typing import Iterable

import pandas as pd

from .client import QmtError, client
from .models import split_batches

QUANTDB_ROOT = "/data/quantdb"
FIN_DIR = os.path.join(QUANTDB_ROOT, "3_financial_data")
TABLE_TO_QMT = {
    "balance": "ASHAREBALANCESHEET",
    "income": "ASHAREINCOME",
    "cashflow": "ASHARECASHFLOW",
    "pershare_index": "PERSHAREINDEX",
}
KEY_COLS = ("m_timetag", "m_anntime")


def parse_column(column) -> tuple[str, str]:
    """RPC 把 ``(股票, 字段)`` 序列化成字符串列名。"""
    if isinstance(column, tuple):
        return (str(column[0]), str(column[1]) if len(column) > 1 else "")
    text = str(column).strip()
    if text.startswith("(") and text.endswith(")"):
        parts = [p.strip().strip("'\"") for p in text[1:-1].split(",")]
        if len(parts) == 2:
            return parts[0], parts[1]
    return "", text


def split_codes(df: pd.DataFrame, codes: Iterable[str]) -> dict[str, pd.DataFrame]:
    parsed = {column: parse_column(column) for column in df.columns}
    if not any(owner for owner, _field in parsed.values()):
        # 单标的查询时 RPC 返回扁平列（不带代码前缀）
        only = list(codes)
        return {only[0]: df.copy()} if len(only) == 1 else {}
    out: dict[str, pd.DataFrame] = {}
    for code in codes:
        columns = [c for c, (owner, _f) in parsed.items() if owner == code]
        if not columns:
            continue
        sub = df[columns].copy()
        sub.columns = [parsed[c][1] for c in columns]
        out[code] = sub
    return out


def to_date_str(value) -> str | None:
    """QMT 的 m_timetag/m_anntime 是毫秒时间戳；QuantDB 存 'YYYYMMDD' 字符串。"""
    number = pd.to_numeric(value, errors="coerce")
    if pd.isna(number):
        return None
    number = float(number)
    if number > 1e10:  # 毫秒时间戳（北京时间零点 = 前一日 16:00 UTC）
        from datetime import datetime, timedelta, timezone

        beijing = timezone(timedelta(hours=8))
        return datetime.fromtimestamp(number / 1000, tz=beijing).strftime("%Y%m%d")
    text = str(int(number))
    return text[:8] if len(text) >= 8 else None


def collapse_reports(frame: pd.DataFrame) -> pd.DataFrame:
    """逐日展开 → 每个报告期一行（取 m_timetag 当天那行）。"""
    if "m_timetag" not in frame.columns:
        return frame.iloc[0:0]
    frame = frame.copy()
    frame["m_timetag"] = frame["m_timetag"].map(to_date_str)
    if "m_anntime" in frame.columns:
        frame["m_anntime"] = frame["m_anntime"].map(to_date_str)
    frame = frame.dropna(subset=["m_timetag"])
    grouped = frame.groupby("m_timetag", as_index=False).first()
    return grouped


def align_to_quantdb(frame: pd.DataFrame, qdb_columns: list[str], symbol: str) -> pd.DataFrame:
    """只保留 QDB 同名字段，缺列补 NaN，加 Symbol。"""
    out = pd.DataFrame(index=frame.index)
    for column in qdb_columns:
        if column == "Symbol":
            out["Symbol"] = symbol
        elif column in frame.columns:
            out[column] = frame[column]
        else:
            out[column] = float("nan")
    ordered = [c for c in qdb_columns if c in out.columns]
    return out[ordered]


def merge_into_quantdb(table: str, symbol: str, new_rows: pd.DataFrame, stage_dir: str = "") -> int:
    """把新行并入 QuantDB 单票文件；返回新增行数。``stage_dir`` 非空时只写 staging。"""
    src = os.path.join(FIN_DIR, table, f"{symbol}.parquet")
    if stage_dir:
        path = os.path.join(stage_dir, table, f"{symbol}.parquet")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if not os.path.exists(path):
            if not os.path.exists(src):
                return 0
            pd.read_parquet(src).to_parquet(path, index=False)
    else:
        path = src
    if not os.path.exists(path):
        return 0
    old = pd.read_parquet(path)
    before = len(old)
    for frame in (old, new_rows):
        for column in KEY_COLS:
            if column in frame.columns:
                frame[column] = frame[column].map(to_date_str)
    merged = pd.concat([old, new_rows], ignore_index=True)
    merged = merged.drop_duplicates(subset=["m_timetag"], keep="first")  # 保留已有（2016+）
    merged = merged.sort_values("m_timetag", ignore_index=True)
    if len(merged) != before:
        merged.to_parquet(path, index=False)
    return len(merged) - before


def needs_backfill(table: str, symbol: str, cutoff: int = 20160101) -> bool:
    """该票该表是否还缺 2016 之前的数据（断点续跑判据）。"""
    path = os.path.join(FIN_DIR, table, f"{symbol}.parquet")
    if not os.path.exists(path):
        return False
    try:
        df = pd.read_parquet(path, columns=["m_timetag"])
    except Exception:  # noqa: BLE001 - 坏文件跳过
        return False
    if not len(df):
        return True
    return int(pd.to_numeric(df["m_timetag"].min(), errors="coerce") or 0) >= cutoff


def symbols_needing_backfill(tables: list[str], cutoff: int = 20160101) -> list[str]:
    symbols: set[str] = set()
    for table in tables:
        folder = os.path.join(FIN_DIR, table)
        if not os.path.isdir(folder):
            continue
        for name in os.listdir(folder):
            if name.endswith(".parquet") and needs_backfill(table, name[:-8], cutoff):
                symbols.add(name[:-8])
    return sorted(symbols)


def traded_symbols(day: str = "20151231") -> set[str]:
    """2015 年末仍在交易的标的（来自回填后的 kline 分区），用于跳过 2016 后才上市的票。"""
    path = os.path.join(
        QUANTDB_ROOT, "1_kline_data", "daily_unadjusted", f"dt={day}", "data.parquet"
    )
    if not os.path.exists(path):
        return set()
    return set(pd.read_parquet(path, columns=["symbol"])["symbol"].astype(str))


def backfill_table(rpc, table: str, symbols: list[str], args) -> dict:
    qdb_path = os.path.join(FIN_DIR, table, f"{symbols[0]}.parquet")
    qdb_columns = list(pd.read_parquet(qdb_path).columns)
    qmt_table = TABLE_TO_QMT[table]
    stats = {"table": table, "symbols": len(symbols), "rows": 0, "updated": 0, "failed": 0}
    for batch in split_batches(symbols, args.batch):
        try:
            wide = rpc.call(
                "get_financial_data",
                {
                    "stock_list": list(batch),
                    "table_list": [qmt_table],
                    "start_time": args.start,
                    "end_time": args.end,
                    "report_type": "announce_time",
                },
            )
        except QmtError as exc:
            stats["failed"] += len(batch)
            print(f"{table} batch failed: {exc.code} {str(exc)[:100]}", flush=True)
            continue
        per_code = split_codes(wide, batch)
        for symbol, frame in per_code.items():
            collapsed = collapse_reports(frame)
            if not len(collapsed):
                continue
            aligned = align_to_quantdb(collapsed, qdb_columns, symbol)
            added = merge_into_quantdb(table, symbol, aligned, args.stage_dir)
            stats["rows"] += added
            if added:
                stats["updated"] += 1
        print(f"{table}: {len(batch)} done, updated={stats['updated']} rows={stats['rows']}", flush=True)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="QMT 财务数据回填 QuantDB（2016 之前）")
    parser.add_argument("--tables", default="balance,income,cashflow,pershare_index")
    parser.add_argument("--start", default="20100101")
    parser.add_argument("--end", default="20151231")
    parser.add_argument("--batch", type=int, default=30)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true", help="只统计待回填标的，不写盘")
    parser.add_argument("--stage-dir", default="", help="只写 staging（验证后再合并），空=原地写")
    parser.add_argument("--listed-on", default="20151231", help="以该交易日仍交易的标的为准")
    parser.add_argument("--all-symbols", action="store_true", help="不按 2015 年末在交易过滤")
    args = parser.parse_args()

    tables = [t.strip() for t in args.tables.split(",") if t.strip()]
    rpc = client("rpc")
    needing = set(symbols_needing_backfill(tables))
    traded = set() if args.all_symbols else traded_symbols(args.listed_on)
    # 用稳定的总体（2015 年末在交易的票）切片，避免回填进展改变 offset 语义
    population = sorted(traded) if traded else sorted(needing)
    population = population[args.offset :]
    if args.limit:
        population = population[: args.limit]
    symbols = [s for s in population if s in needing]
    print(f"tables={tables} population={len(population)} todo={len(symbols)} batch={args.batch}", flush=True)
    if args.dry_run:
        return

    for table in tables:
        table_symbols = [
            s
            for s in symbols
            if needs_backfill(table, s)
            and os.path.exists(os.path.join(FIN_DIR, table, f"{s}.parquet"))
        ]
        if not table_symbols:
            continue
        stats = backfill_table(rpc, table, table_symbols, args)
        print(stats, flush=True)


if __name__ == "__main__":
    main()
