"""把 2016 前的 income/cashflow 从 YTD 累计值转成单季值（与 QuantDB 2016+ 口径一致）。

QMT 的 ASHAREINCOME/ASHARECASHFLOW 是年初至今累计；QuantDB 的 income/cashflow 是单季。
转换规则：Q1 不变；Q2/Q3/Q4 = 本季 YTD − 上季 YTD。仅改 m_timetag < 20160101 的行。
"""

from __future__ import annotations

import argparse
import os

import pandas as pd

FIN = "/data/quantdb/3_financial_data"
TABLES = ("income", "cashflow")
KEY_COLS = {"m_timetag", "m_anntime", "Symbol"}


def quarter_prev(t: int) -> int | None:
    year, md = divmod(t, 10000)
    if md == 331:
        return None
    if md == 630:
        return year * 10000 + 331
    if md == 930:
        return year * 10000 + 630
    if md == 1231:
        return year * 10000 + 930
    return None


def convert_table(table: str, symbols: list[str], apply: bool) -> dict:
    folder = os.path.join(FIN, table)
    stats = {"symbols": 0, "rows": 0, "converted": 0}
    for symbol in symbols:
        path = os.path.join(folder, f"{symbol}.parquet")
        if not os.path.exists(path):
            continue
        df = pd.read_parquet(path)
        if not len(df):
            continue
        df["m_timetag"] = df["m_timetag"].astype(str).str[:8]
        df = df.set_index("m_timetag", drop=False)
        pre = [t for t in df.index if t < "20160101"]
        if not pre:
            continue
        value_cols = [c for c in df.columns if c not in KEY_COLS and pd.api.types.is_numeric_dtype(df[c])]
        original = df[value_cols].copy()  # 必须用原始 YTD 值相减，避免链式误差
        changed = 0
        for t in pre:
            prev = quarter_prev(int(t))
            if prev is None or str(prev) not in original.index:
                continue
            for col in value_cols:
                cur_val = original.at[t, col]
                prev_val = original.at[str(prev), col]
                if pd.notna(cur_val) and pd.notna(prev_val):
                    df.at[t, col] = cur_val - prev_val
                    changed += 1
        stats["symbols"] += 1
        stats["rows"] += len(pre)
        stats["converted"] += changed
        if apply and changed:
            df.reset_index(drop=True).to_parquet(path, index=False)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="YTD → 单季（2016 前）")
    parser.add_argument("--tables", default=",".join(TABLES))
    parser.add_argument("--symbols", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    tables = [t.strip() for t in args.tables.split(",") if t.strip()]
    folder = os.path.join(FIN, "income")
    symbols = sorted(n[:-8] for n in os.listdir(folder) if n.endswith(".parquet"))
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if args.limit:
        symbols = symbols[: args.limit]
    for table in tables:
        stats = convert_table(table, symbols, args.apply)
        print(table, stats, "apply", args.apply)


if __name__ == "__main__":
    main()
