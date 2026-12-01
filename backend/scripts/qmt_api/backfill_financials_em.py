"""以东财三表为主源重建 2010-2015 财务（balance/income/cashflow）。

口径：
- 报告期 m_timetag = REPORT_DATE；公告日 m_anntime = NOTICE_DATE（重述取首次公告）
- income/cashflow 东财为 YTD 累计 → 转单季（Q1 不变，Q2-Q4 减上季）
- 只替换 2016 前行；2016+ 原样保留
- EM 原始响应缓存到 refdata/em_financials/{symbol}_{sheet}.parquet，支持断点续跑
"""

from __future__ import annotations

import argparse
import json
import os

import pandas as pd

from backend.scripts.qmt_api.financial_sources import fetch_em, fetch_em_fast

FIN = "/data/quantdb/3_financial_data"
CACHE = "/data/quantdb_backfill/refdata/em_financials"
DONE = "/data/quantdb_backfill/refdata/em_financials_2010_2015_done.json"
START, END = "20100101", "20151231"
SHEETS = ("balance", "income", "cashflow")


def load_done() -> set[str]:
    if os.path.exists(DONE):
        with open(DONE, encoding="utf-8") as handle:
            return set(json.load(handle))
    return set()


def save_done(done: set[str]) -> None:
    with open(DONE, "w", encoding="utf-8") as handle:
        json.dump(sorted(done), handle, ensure_ascii=False)


def fetch_cached(symbol: str, sheet: str) -> pd.DataFrame:
    """缓存只保证覆盖 2010-2015（旧缓存可能只有最近 5 期）。"""
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{symbol}_{sheet}.parquet")
    cached = pd.read_parquet(path) if os.path.exists(path) else None
    covered = (
        cached is not None
        and len(cached)
        and "report_date" in cached.columns
        and cached["report_date"].astype(str).min() <= START
    )
    if covered:
        return cached
    try:
        window = fetch_em_fast(symbol, sheet, START, END)
    except Exception:  # noqa: BLE001 - 快路径失败回退 akshare 分页版
        window = fetch_em(symbol, sheet)
        if len(window):
            window = window[(window.report_date >= START) & (window.report_date <= END)]
    if cached is not None and len(cached) and len(window):
        merged = pd.concat([cached, window], ignore_index=True)
        merged = merged.drop_duplicates(subset=["report_date"], keep="last")
        merged.to_parquet(path, index=False)
        return merged
    if len(window):
        window.to_parquet(path, index=False)
        return window
    return cached if cached is not None else window


def to_single_quarter(frame: pd.DataFrame) -> pd.DataFrame:
    """income/cashflow：YTD → 单季（按报告期季度）。"""
    frame = frame.copy()
    frame["report_date"] = frame["report_date"].astype(str)
    value_cols = [c for c in frame.columns if c not in ("report_date", "notice_date")]
    original = frame[value_cols].copy()
    for i, row in frame.iterrows():
        rd = row["report_date"]
        quarter = rd[4:8]
        if quarter == "0331":
            continue
        prev = {"0630": rd[:4] + "0331", "0930": rd[:4] + "0630", "1231": rd[:4] + "0930"}.get(quarter)
        if not prev:
            continue
        mask = frame["report_date"] == prev
        if not mask.any():
            continue
        prev_idx = frame.index[mask][0]
        for col in value_cols:
            cur = original.at[i, col]
            old = original.at[prev_idx, col]
            if pd.notna(cur) and pd.notna(old):
                frame.at[i, col] = cur - old
    return frame


def write_table(symbol: str, sheet: str, rows: pd.DataFrame, replace_pre: bool = True) -> int:
    path = os.path.join(FIN, sheet, f"{symbol}.parquet")
    if not os.path.exists(path):
        return 0
    old = pd.read_parquet(path)
    old["m_timetag"] = old["m_timetag"].astype(str).str[:8]
    keep = old[old["m_timetag"] >= "20160101"]
    if not replace_pre:
        keep = old  # Q4-only：保留既有 2010Q1-2015Q3，只在其上合并 Q4
    new = rows.copy()
    new["m_timetag"] = new["report_date"].astype(str).str[:8]
    new["m_anntime"] = new["notice_date"].astype(str).str[:8]
    new["Symbol"] = symbol
    cols = list(old.columns)
    for col in cols:
        if col not in new.columns:
            new[col] = float("nan")
    merged = pd.concat([new[cols], keep[cols]], ignore_index=True)
    merged = merged.drop_duplicates(subset=["m_timetag"], keep="first")  # new 在前：Q4 以 EM 为准
    merged = merged.sort_values("m_timetag", ignore_index=True)
    merged.to_parquet(path, index=False)
    return len(new)


def main() -> None:
    parser = argparse.ArgumentParser(description="东财财务回填（2010-2015 / Q4-only）")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--symbols", default="")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--q4-only", action="store_true", help="只补 2015Q4 年报（1 个日期/表）")
    parser.add_argument("--sheets", default=",".join(SHEETS))
    parser.add_argument("--no-convert", action="store_true", help="不做 YTD→单季转换（cashflow 用）")
    global START
    args = parser.parse_args()
    if args.q4_only:
        START = "20151201"
    sheets = tuple(s.strip() for s in args.sheets.split(",") if s.strip())

    panel = set(pd.read_parquet(
        "/data/quantdb/1_kline_data/daily_unadjusted/dt=20151231/data.parquet", columns=["symbol"]
    ).symbol.astype(str))
    panel |= set(pd.read_parquet("/data/quantdb_backfill/refdata/delisted.parquet").symbol.astype(str))
    have = {n[:-8] for n in os.listdir(os.path.join(FIN, "income")) if n.endswith(".parquet")}
    symbols = sorted(panel & have)
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    done = load_done()
    if args.q4_only:
        first = sheets[0]

        def needs_q4(symbol: str) -> bool:
            path = os.path.join(FIN, first, f"{symbol}.parquet")
            if not os.path.exists(path):
                return False
            try:
                tags = pd.read_parquet(path, columns=["m_timetag"]).m_timetag.astype(str)
            except Exception:  # noqa: BLE001
                return False
            return "20151231" not in set(tags)

        symbols = [s for s in symbols if needs_q4(s)]
        done = set()
    if not args.symbols:
        symbols = [s for s in symbols if s not in done]
    symbols = symbols[args.offset:]
    if args.limit:
        symbols = symbols[: args.limit]
    print("symbols", len(symbols), "already_done", len(done), flush=True)

    from concurrent.futures import ThreadPoolExecutor

    q4_only = args.q4_only

    def process(symbol: str) -> tuple[str, bool]:
        ok = True
        for sheet in sheets:
            try:
                frame = fetch_cached(symbol, sheet)
                if frame is None or not len(frame) or "report_date" not in frame.columns:
                    continue
                frame = frame[(frame.report_date >= START) & (frame.report_date <= END)]
                if not len(frame):
                    continue
                if sheet in ("income", "cashflow") and not args.no_convert:
                    frame = to_single_quarter(frame)
                write_table(symbol, sheet, frame, replace_pre=not q4_only)
            except Exception as exc:  # noqa: BLE001 - 单票单表失败不拖垮整批
                ok = False
                print(symbol, sheet, "failed", str(exc)[:80], flush=True)
        return symbol, ok

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for index, (symbol, ok) in enumerate(pool.map(process, symbols), start=1):
            if ok:
                done.add(symbol)
            if index % 50 == 0:
                save_done(done)
                print(f"{index}/{len(symbols)} done={len(done)}", flush=True)
    save_done(done)
    print("finished", len(done))


if __name__ == "__main__":
    main()
