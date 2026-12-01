"""全市场行情导出：QMT（桥/RPC）或 TDX 源，统一口径落 CSV/parquet。

用法（容器内）：

    python -m backend.scripts.qmt_api.export_market --source qmt --count 6 --tag qmt_week
    python -m backend.scripts.qmt_api.export_market --source tdx --start 20261110 --end 20261117
    python -m backend.scripts.qmt_api.export_market --source qmt --count 6 --check-tdx

口径：价格元、量手、额元；``volume<=0`` 或 ``close<=0`` 的占位行一律丢弃。
"""

from __future__ import annotations

import argparse
import os
from typing import Any

import pandas as pd

from .client import QmtError, client
from .models import (
    Bar,
    as_float,
    coverage_by_date,
    dividend_warning,
    qmt_bars,
    split_batches,
    tdx_bars,
    validate_dividend_type,
)

DEFAULT_BATCH = {"qmt": 500, "tdx": 100}
OUT_DIR = "/data/exports"


def fetch_universe(http) -> list[tuple[str, str]]:
    """全 A 清单（代码 + 名称），走 HTTP 桥的 TDX 源。"""
    result = http.call("get_stock_list", {"market": 5, "list_type": 1}, source="tdx")
    value = result.get("Value") if isinstance(result, dict) else result
    items = value or []
    return [(str(item["Code"]), str(item.get("Name") or "")) for item in items]


def fetch_bars(transport_client, source: str, transport_name: str, codes: list[str],
               period: str, count: int, start: str, end: str, dividend: str) -> dict:
    params: dict[str, Any] = {
        "stock_list": codes,
        "period": period,
        "dividend_type": dividend,
    }
    if count > 0:
        params["count"] = count
    else:
        params["count"] = -1
        if start:
            params["start_time"] = start
        if end:
            params["end_time"] = end
    if source == "qmt":
        # RPC 通道的 get_market_data 返回空表，必须走 _ex（实测 2026-11-17）
        method = "get_market_data_ex" if transport_name == "rpc" else "get_market_data"
        return transport_client.call(method, params) or {}
    result = transport_client.call("get_market_data", params) or {}
    return result.get("Value") if isinstance(result, dict) else result


def collect(transport_client, source: str, transport_name: str,
            universe: list[tuple[str, str]], args) -> tuple[list[Bar], list[str]]:
    batch_size = args.batch or DEFAULT_BATCH[source]
    bars: list[Bar] = []
    failed: list[str] = []
    for index, batch in enumerate(split_batches([c for c, _ in universe], batch_size), start=1):
        name_of = dict(universe)
        try:
            payload = fetch_bars(transport_client, source, transport_name, batch, args.period,
                                 args.count, args.start, args.end, args.dividend)
        except QmtError as exc:
            failed.extend(batch)
            print(f"batch {index} failed: {exc.code} {str(exc)[:120]}", flush=True)
            continue
        for code in batch:
            if source == "qmt":
                item = payload.get(code) or {}
                if hasattr(item, "to_dict"):  # RPC 返回 DataFrame
                    records = item.to_dict("list")
                else:
                    records = item.get("records") or {}
                for i in range(len(records.get("stime") or [])):
                    bar = qmt_bars(code, name_of[code], records, i)
                    if bar:
                        bars.append(bar)
            else:
                row = payload.get(code) or {}
                for i in range(len(row.get("Date") or [])):
                    bar = tdx_bars(code, name_of[code], row, i)
                    if bar:
                        bars.append(bar)
        print(f"{min(index * batch_size, len(universe))}/{len(universe)} bars={len(bars)}", flush=True)
    return bars, failed


def cross_check_tdx(http, bars: list[Bar], args) -> pd.DataFrame:
    """用 TDX 源对账收盘价（仅 source=qmt 时）。"""
    universe = sorted({(b.code, b.name) for b in bars})
    if not universe:
        return pd.DataFrame()
    batch_size = DEFAULT_BATCH["tdx"]
    tdx_rows: list[dict] = []
    for batch in split_batches([c for c, _ in universe], batch_size):
        payload = http.call("get_market_data", {
            "stock_list": batch, "period": args.period,
            "count": args.count if args.count > 0 else -1,
            "dividend_type": "none",
            **({"start_time": args.start, "end_time": args.end} if args.count <= 0 else {}),
        }, source="tdx")
        value = payload.get("Value") if isinstance(payload, dict) else payload
        for code in batch:
            row = (value or {}).get(code) or {}
            for i, day in enumerate(row.get("Date") or []):
                close = as_float((row.get("Close") or [None])[i])
                if close:
                    tdx_rows.append({"code": code, "trade_date": str(day), "tdx_close": close})
    df = pd.DataFrame([b.as_row() for b in bars]).merge(
        pd.DataFrame(tdx_rows), on=["code", "trade_date"], how="left")
    df["close_vs_tdx_pct"] = ((df["close"] / df["tdx_close"] - 1) * 100).round(4)
    return df


def main() -> None:
    parser = argparse.ArgumentParser(description="QMT/TDX 全市场行情导出")
    parser.add_argument("--source", default="qmt", choices=("qmt", "tdx"))
    parser.add_argument("--transport", default="http", choices=("http", "rpc"),
                        help="source=qmt 时的通道（tdx 源固定走 http）")
    parser.add_argument("--period", default="1d")
    parser.add_argument("--count", type=int, default=6, help="取最近 N 根；<=0 时用 start/end")
    parser.add_argument("--start", default="")
    parser.add_argument("--end", default="")
    parser.add_argument("--dividend", default="none")
    parser.add_argument("--batch", type=int, default=0)
    parser.add_argument("--tag", default="market_export")
    parser.add_argument("--outdir", default=OUT_DIR)
    parser.add_argument("--check-tdx", action="store_true", help="额外用 TDX 源核对收盘价")
    parser.add_argument("--limit", type=int, default=0, help="只导前 N 只（冒烟用）")
    args = parser.parse_args()

    validate_dividend_type(args.dividend)
    warning = dividend_warning(args.dividend, args.start, args.end)
    if warning:
        print(f"WARN {warning}", flush=True)

    http = client("http")
    transport_client = http if args.source == "tdx" else client(args.transport)
    transport_name = "http" if args.source == "tdx" else args.transport
    universe = fetch_universe(http)
    if args.limit:
        universe = universe[: args.limit]
    print(f"universe={len(universe)} source={args.source} transport={transport_name}", flush=True)

    bars, failed = collect(transport_client, args.source, transport_name, universe, args)
    df = cross_check_tdx(http, bars, args) if args.check_tdx and args.source == "qmt" else pd.DataFrame([b.as_row() for b in bars])
    df = df.sort_values(["trade_date", "code"], ignore_index=True)

    os.makedirs(args.outdir, exist_ok=True)
    csv_path = os.path.join(args.outdir, f"{args.tag}.csv")
    parquet_path = os.path.join(args.outdir, f"{args.tag}.parquet")
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    df.to_parquet(parquet_path, index=False)

    coverage = coverage_by_date(df.to_dict("records"))
    print(f"rows={len(df)} codes={df['code'].nunique() if len(df) else 0} days={len(coverage)}")
    print(f"per_day={coverage if len(coverage) <= 10 else dict(list(coverage.items())[-10:])}")
    if len(df) and "close_vs_tdx_pct" in df:
        mismatch = int((df["close_vs_tdx_pct"].abs() > 0.2).sum())
        print(f"tdx_mismatch_gt_0.2pct={mismatch}")
    if failed:
        print(f"failed_codes={len(failed)} sample={failed[:10]}")
    print(f"csv={csv_path} parquet={parquet_path}")


if __name__ == "__main__":
    main()
