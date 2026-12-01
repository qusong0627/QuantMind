"""用 baostock 拉参考数据：退市名单、逐日 ST 标记（QMT 无这两类数据）。

用法（容器内）：

    python -m backend.scripts.qmt_api.refdata_baostock --delisted
    python -m backend.scripts.qmt_api.refdata_baostock --st-history --delisted-only
    python -m backend.scripts.qmt_api.refdata_baostock --st-history --limit 300 --offset 0

产物（默认 /data/quantdb_backfill/refdata）：

* ``delisted.parquet``   symbol, code, name, ipo_date, out_date
* ``st_history.parquet`` symbol, date, is_st（逐日，可断点续跑/合并去重）
"""

from __future__ import annotations

import argparse
import os
import time

import pandas as pd

OUT_DIR = "/data/quantdb_backfill/refdata"


def baostock_symbol(code: str) -> str:
    """``sh.600005`` → ``600005.SH``。"""
    prefix, _, number = str(code).partition(".")
    return f"{number}.{prefix.upper()}"


def _login():
    import baostock as bs

    lg = bs.login()
    if lg.error_code != "0":
        raise SystemExit(f"baostock 登录失败: {lg.error_msg}")
    return bs


def _out_path(name: str, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    return os.path.join(out_dir, name)


def fetch_delisted(out_dir: str) -> pd.DataFrame:
    bs = _login()
    try:
        rs = bs.query_stock_basic()
        rows = []
        while rs.error_code == "0" and rs.next():
            rows.append(rs.get_row_data())
        df = pd.DataFrame(rows, columns=rs.fields)
    finally:
        bs.logout()
    stocks = df[df["type"].astype(str) == "1"].copy()
    out = pd.to_datetime(stocks["outDate"], errors="coerce")
    stocks = stocks[out.notna()].copy()
    stocks["out_date"] = out[out.notna()].dt.strftime("%Y-%m-%d")
    stocks["ipo_date"] = pd.to_datetime(stocks["ipoDate"], errors="coerce").dt.strftime("%Y-%m-%d")
    stocks["symbol"] = stocks["code"].map(baostock_symbol)
    result = stocks[["symbol", "code", "code_name", "ipo_date", "out_date"]].rename(columns={"code_name": "name"})
    result = result.sort_values("out_date", ignore_index=True)
    path = _out_path("delisted.parquet", out_dir)
    result.to_parquet(path, index=False)
    print(f"delisted rows={len(result)} -> {path}")
    return result


def fetch_st_one(bs, symbol: str, start: str, end: str) -> pd.DataFrame:
    code = ("sh." if symbol.endswith(".SH") else "sz.") + symbol.split(".")[0]
    for attempt in range(3):
        try:
            rs = bs.query_history_k_data_plus(code, "date,isST", start, end, frequency="d", adjustflag="3")
            rows = []
            while rs.error_code == "0" and rs.next():
                rows.append(rs.get_row_data())
            if rows:
                frame = pd.DataFrame(rows, columns=["date", "is_st"])
                frame["symbol"] = symbol
                return frame
            return pd.DataFrame(columns=["date", "is_st", "symbol"])
        except Exception:  # noqa: BLE001 - 网络抖动重试
            time.sleep(1.0 * (attempt + 1))
    return pd.DataFrame(columns=["date", "is_st", "symbol"])


def fetch_st_history(out_dir: str, symbols: list[str], start: str, end: str) -> None:
    bs = _login()
    frames = []
    try:
        for index, symbol in enumerate(symbols, start=1):
            frames.append(fetch_st_one(bs, symbol, start, end))
            if index % 100 == 0:
                print(f"{index}/{len(symbols)}", flush=True)
    finally:
        bs.logout()
    new = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=["date", "is_st", "symbol"])
    path = _out_path("st_history.parquet", out_dir)
    if os.path.exists(path):
        old = pd.read_parquet(path)
        new = pd.concat([old, new], ignore_index=True)
    new = new.drop_duplicates(subset=["symbol", "date"], keep="last").sort_values(["symbol", "date"], ignore_index=True)
    new.to_parquet(path, index=False)
    print(f"st_history rows={len(new)} symbols={new['symbol'].nunique()} -> {path}")


def universe_symbols(out_dir: str, delisted_only: bool, start: str, end: str) -> list[str]:
    path = _out_path("delisted.parquet", out_dir)
    if not os.path.exists(path):
        fetch_delisted(out_dir)
    delisted = pd.read_parquet(path)
    symbols = set(delisted["symbol"].astype(str))
    if not delisted_only:
        kline = "/data/quantdb/1_kline_data/daily_unadjusted"
        for day in ("20151231", "20201231", end.replace("-", "")):
            part = os.path.join(kline, f"dt={day}", "data.parquet")
            if os.path.exists(part):
                symbols |= set(pd.read_parquet(part, columns=["symbol"])["symbol"].astype(str))
    return sorted(symbols)


def main() -> None:
    parser = argparse.ArgumentParser(description="baostock 参考数据：退市名单 / 逐日 ST")
    parser.add_argument("--out-dir", default=OUT_DIR)
    parser.add_argument("--delisted", action="store_true")
    parser.add_argument("--st-history", action="store_true")
    parser.add_argument("--delisted-only", action="store_true", help="只拉退市股的 ST 历史")
    parser.add_argument("--start", default="2010-01-01")
    parser.add_argument("--end", default="2026-11-17")
    parser.add_argument("--codes", default="", help="逗号分隔标的；缺省按清单+快照推导")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    if args.delisted:
        fetch_delisted(args.out_dir)
    if args.st_history:
        if args.codes:
            symbols = sorted({c.strip() for c in args.codes.split(",") if c.strip()})
        else:
            symbols = universe_symbols(args.out_dir, args.delisted_only, args.start, args.end)
        symbols = symbols[args.offset :]
        if args.limit:
            symbols = symbols[: args.limit]
        print(f"st-history symbols={len(symbols)}")
        fetch_st_history(args.out_dir, symbols, args.start, args.end)


if __name__ == "__main__":
    main()
