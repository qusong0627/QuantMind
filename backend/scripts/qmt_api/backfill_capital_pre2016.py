"""回填 2010-2015 股本（capital）到 QuantDB（巨潮/akshare，一票一调用）。

写入：``3_financial_data/capital/{symbol}.parquet``，只新增 2016 前行，既有行保留。
字段映射（万股 → 股）：
  总股本 → total_capital；人民币普通股 → circulating_capital；
  流通受限股份 → restrict_circulating_capital；B 股/H 股 → circulating_b/h_shares。
  free_float_shares 无公开源 → 留 NaN。

用法（容器内，可断点续跑）：
  python -m backend.scripts.qmt_api.backfill_capital_pre2016 --limit 50
"""

from __future__ import annotations

import argparse
import os
import time

import pandas as pd

QUANTDB = "/data/quantdb"
FIN = os.path.join(QUANTDB, "3_financial_data")
CACHE = "/data/quantdb_backfill/refdata/cninfo_capital"
START, END = "20100101", "20151231"
QDB_COLS = ["m_timetag", "m_anntime", "total_capital", "circulating_capital",
            "restrict_circulating_capital", "Symbol", "circulating_b_shares",
            "circulating_h_shares", "free_float_shares"]


def fetch_cninfo(symbol: str) -> pd.DataFrame:
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{symbol}.parquet")
    if os.path.exists(path):
        return pd.read_parquet(path)
    import akshare as ak

    df = ak.stock_share_change_cninfo(symbol=symbol.split(".")[0])
    df.to_parquet(path, index=False)
    time.sleep(0.05)
    return df


def quarter_ends(start: str, end: str) -> list[str]:
    out = []
    for year in range(int(start[:4]), int(end[:4]) + 1):
        for md in ("0331", "0630", "0930", "1231"):
            day = f"{year}{md}"
            if start <= day <= end:
                out.append(day)
    return out


def build_rows(symbol: str, df: pd.DataFrame, anntime_map: dict[str, str]) -> pd.DataFrame:
    df = df.copy()
    df["变动日期"] = pd.to_datetime(df["变动日期"], errors="coerce")
    df["公告日期"] = pd.to_datetime(df["公告日期"], errors="coerce")
    df = df.dropna(subset=["变动日期"]).sort_values("变动日期")
    for col in ("总股本", "人民币普通股", "流通受限股份", "境内上市外资股-B股", "境外上市外资股-H股"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    def row_at(day: str) -> dict | None:
        sub = df[df["变动日期"] <= pd.Timestamp(day)]
        if not len(sub):
            return None
        last = sub.iloc[-1]
        total = float(last.get("总股本") or 0) * 1e4
        a_share = float(last.get("人民币普通股") or 0) * 1e4
        restrict = float(last.get("流通受限股份") or 0) * 1e4
        return {
            "m_timetag": int(day),
            "m_anntime": anntime_map.get(day) or (last["公告日期"].strftime("%Y%m%d") if pd.notna(last["公告日期"]) else None),
            "total_capital": total,
            "circulating_capital": a_share,
            "restrict_circulating_capital": restrict,
            "Symbol": symbol,
            "circulating_b_shares": float(last.get("境内上市外资股-B股") or 0) * 1e4,
            "circulating_h_shares": float(last.get("境外上市外资股-H股") or 0) * 1e4,
            "free_float_shares": float("nan"),
        }
    rows = []
    # 2010 之前的最后一次变动作为锚点（保证 2010 年初 as-of 有值）
    before = df[df["变动日期"] < pd.Timestamp(START)]
    if len(before):
        anchor_day = before.iloc[-1]["变动日期"].strftime("%Y%m%d")
        anchor = row_at(anchor_day)
        if anchor:
            rows.append(anchor)
    for day in quarter_ends(START, END):
        row = row_at(day)
        if row:
            rows.append(row)
    # 变动日事件行（与 QDB 现有风格一致）
    for _, event in df.iterrows():
        day = event["变动日期"].strftime("%Y%m%d")
        if START <= day <= END:
            row = row_at(day)
            if row:
                rows.append(row)
    frame = pd.DataFrame(rows, columns=QDB_COLS)
    return frame.drop_duplicates(subset=["m_timetag"], keep="last")


def merge_symbol(symbol: str, new_rows: pd.DataFrame) -> int:
    path = os.path.join(FIN, "capital", f"{symbol}.parquet")
    if not os.path.exists(path) or not len(new_rows):
        return 0
    old = pd.read_parquet(path)
    before = len(old)
    merged = pd.concat([old, new_rows], ignore_index=True)
    merged["m_timetag"] = merged["m_timetag"].astype("int64")
    merged = merged.drop_duplicates(subset=["m_timetag"], keep="first")  # 保留既有 2016+
    merged = merged.sort_values("m_timetag", ignore_index=True)
    merged.to_parquet(path, index=False)
    return len(merged) - before


def main() -> None:
    parser = argparse.ArgumentParser(description="2010-2015 股本回填")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--symbols", default="", help="逗号分隔，调试用")
    args = parser.parse_args()

    folder = os.path.join(FIN, "capital")
    symbols = sorted(n[:-8] for n in os.listdir(folder) if n.endswith(".parquet"))
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    else:
        need = []
        for symbol in symbols:
            try:
                df = pd.read_parquet(os.path.join(folder, f"{symbol}.parquet"), columns=["m_timetag"])
            except Exception:  # noqa: BLE001
                continue
            if not len(df) or int(pd.to_numeric(df.m_timetag, errors="coerce").min()) >= 20160101:
                need.append(symbol)
        symbols = need[args.offset:]
        if args.limit:
            symbols = symbols[: args.limit]
    print("symbols", len(symbols), flush=True)

    updated = rows_added = failed = 0
    for index, symbol in enumerate(symbols, start=1):
        try:
            raw = fetch_cninfo(symbol)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(symbol, "fetch failed", str(exc)[:80], flush=True)
            continue
        # 公告日：优先用已回填的 balance（同一报告期）
        anntime_map = {}
        balance = os.path.join(FIN, "balance", f"{symbol}.parquet")
        if os.path.exists(balance):
            b = pd.read_parquet(balance, columns=["m_timetag", "m_anntime"])
            b = b[b.m_timetag < "20160101"] if b.m_timetag.dtype == object else b[pd.to_numeric(b.m_timetag, errors="coerce") < 20160101]
            anntime_map = {str(int(t)): str(a) for t, a in zip(pd.to_numeric(b.m_timetag, errors="coerce"),
                                                              pd.to_numeric(b.m_anntime, errors="coerce")) if pd.notna(t) and pd.notna(a)}
        new_rows = build_rows(symbol, raw, anntime_map)
        added = merge_symbol(symbol, new_rows)
        rows_added += added
        if added:
            updated += 1
        if index % 100 == 0:
            print(f"{index}/{len(symbols)} updated={updated} rows={rows_added}", flush=True)
    print("done updated", updated, "rows", rows_added, "failed", failed)


if __name__ == "__main__":
    main()
