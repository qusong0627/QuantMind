"""补齐 2010-2014 各年 Q4（年报）——原回填窗口按公告日截断，所有年报都缺。

东财 Q4 为 YTD（=全年）；income 需转成单季（FY − 当年 Q1-Q3 单季之和），
cashflow 保持 YTD（与 QuantDB 口径一致），balance 直接取。

用法：
  python -m backend.scripts.qmt_api.fill_q4_all_years --limit 300 --workers 15
"""

from __future__ import annotations

import argparse
import os

import pandas as pd

from backend.scripts.qmt_api.backfill_financials import (
    FIN_DIR,
    align_to_quantdb,
    merge_into_quantdb,
)
from backend.scripts.qmt_api.financial_sources import fetch_em_fast

DATES = ["20101231", "20111231", "20121231", "20131231", "20141231"]
SHEETS = ("balance", "income", "cashflow")


def q4_rows(symbol: str, sheet: str) -> pd.DataFrame:
    frame = fetch_em_fast(symbol, sheet, DATES[0], DATES[-1])
    if frame is None or not len(frame) or "report_date" not in frame.columns:
        return pd.DataFrame()
    return frame[frame["report_date"].isin(DATES)]


def convert_income_q4(symbol: str, rows: pd.DataFrame) -> pd.DataFrame:
    """income 的 Q4 由 YTD 转单季：FY − (Q1+Q2+Q3 单季之和)。"""
    if not len(rows):
        return rows
    path = os.path.join(FIN_DIR, "income", f"{symbol}.parquet")
    if not os.path.exists(path):
        return rows.iloc[0:0]
    existing = pd.read_parquet(path)
    existing["m_timetag"] = existing["m_timetag"].astype(str).str[:8]
    value_cols = [c for c in existing.columns if c not in ("m_timetag", "m_anntime", "Symbol")
                  and pd.api.types.is_numeric_dtype(existing[c])]
    out = rows.copy()
    for idx, row in out.iterrows():
        year = str(row["report_date"])[:4]
        q123 = existing[existing["m_timetag"].isin([f"{year}0331", f"{year}0630", f"{year}0930"])]
        if len(q123) < 3:
            out.loc[idx, value_cols] = float("nan")
            continue
        for col in value_cols:
            if col in out.columns and pd.notna(row[col]):
                out.loc[idx, col] = float(row[col]) - float(q123[col].fillna(0).sum())
    return out


def needs_years(symbol: str) -> bool:
    path = os.path.join(FIN_DIR, "income", f"{symbol}.parquet")
    if not os.path.exists(path):
        return False
    tags = set(pd.read_parquet(path, columns=["m_timetag"]).m_timetag.astype(str))
    return any(d not in tags for d in DATES)


def main() -> None:
    parser = argparse.ArgumentParser(description="补齐 2010-2014 年报")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--workers", type=int, default=15)
    args = parser.parse_args()

    symbols = sorted(n[:-8] for n in os.listdir(os.path.join(FIN_DIR, "income")) if n.endswith(".parquet"))
    panel = set(pd.read_parquet(
        "/data/quantdb/1_kline_data/daily_unadjusted/dt=20151231/data.parquet", columns=["symbol"]
    ).symbol.astype(str))
    panel |= set(pd.read_parquet("/data/quantdb_backfill/refdata/delisted.parquet").symbol.astype(str))
    symbols = [s for s in symbols if s in panel and needs_years(s)]
    symbols = symbols[args.offset:]
    if args.limit:
        symbols = symbols[: args.limit]
    print("symbols", len(symbols), flush=True)

    from concurrent.futures import ThreadPoolExecutor

    def process(symbol: str) -> tuple[str, int]:
        added = 0
        for sheet in SHEETS:
            try:
                rows = q4_rows(symbol, sheet)
                if not len(rows):
                    continue
                if sheet == "income":
                    rows = convert_income_q4(symbol, rows)
                    if not len(rows):
                        continue
                path = os.path.join(FIN_DIR, sheet, f"{symbol}.parquet")
                if not os.path.exists(path):
                    continue
                cols = list(pd.read_parquet(path).columns)
                for column in ("m_timetag", "m_anntime"):
                    if column in rows.columns:
                        rows[column] = rows[column].astype(str).str[:8]
                added += merge_into_quantdb(sheet, symbol, align_to_quantdb(rows, cols, symbol))
            except Exception as exc:  # noqa: BLE001 - 单票单表失败不拖垮整批
                print(symbol, sheet, "failed", str(exc)[:100], flush=True)
        return symbol, added

    total = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for index, (_symbol, added) in enumerate(pool.map(process, symbols), start=1):
            total += added
            if index % 100 == 0:
                print(f"{index}/{len(symbols)} added={total}", flush=True)
    print("done added", total)


if __name__ == "__main__":
    main()
