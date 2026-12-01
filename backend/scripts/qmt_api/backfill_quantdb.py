"""把 QMT 本地日线补齐到 QuantDB 的 2016 之前（默认 2010-01-01 ~ 2015-12-31）。

对齐口径（2026-11-17 实测）：

============  ==========================  ==========================================
字段          QuantDB                      QMT → QuantDB 换算
============  ==========================  ==========================================
symbol        '600519.SH'                 原样（已是后缀式）
time          datetime64[ns]              由 stime(YYYYMMDD) 解析
open/high/low/close  元（float64）        原样
volume        股（float64）                手 × 100
amount        万元（float64）              元 ÷ 10000
============  ==========================  ==========================================

复权（QuantDB 口径，等比复权）：

* ``backward(t) = unadj(t) × adj(t)``，``adj`` 为累计复权因子，2016-01-04 处基准为 1.0
* ``forward(t)  = unadj(t) × adj(t) / adj_latest``，``adj_latest`` 取 QuantDB 因子表最后一个非空值
* **默认 ``--pre2016-factors ignore``**：QuantDB 的因子链从 2016 起算（更早是 NaN），
  所以 2016 之前的 ``adj`` 一律取边界基准（通常 1.0）——与现有 2016+ 序列无缝衔接，
  代价是 2010-2015 的分红不计入复权（与 QuantDB 现状同口径）。
* 可选 ``--pre2016-factors apply``：用 QMT 逐次除权因子反推
  ``adj(t) = adj(B) / Π_{e: t < ex_date(e) <= B} f_e``，经济上更真，
  但与 QuantDB 现有序列在 2016-01-04 处不连续（日常训练别用）。

产物写到 ``--stage`` 下的 ``daily_unadjusted`` / ``daily_forward`` / ``daily_backward``，
每个交易日一个 ``dt=YYYYMMDD/data.parquet``；加 ``--apply`` 才复制进 ``/data/quantdb``。
"""

from __future__ import annotations

import argparse
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Iterable

import pandas as pd

from .client import QmtError, client
from .models import as_float, split_batches

BOUNDARY = "20160104"          # QuantDB 复权基准日（该日 adj=1.0 起算）
QUANTDB_ROOT = "/data/quantdb"
OUT_COLUMNS = ["symbol", "time", "open", "high", "low", "close", "volume", "amount"]
KINDS = ("daily_unadjusted", "daily_forward", "daily_backward")


def trading_dates(rpc, start: str, end: str) -> list[str]:
    dates = rpc.call("get_trading_dates", {"market": "SH", "start_time": start, "end_time": end})
    return [str(d) for d in dates if start <= str(d) <= end]


def fetch_universe(http) -> list[str]:
    result = http.call("get_stock_list", {"market": 5, "list_type": 1}, source="tdx")
    value = result.get("Value") if isinstance(result, dict) else result
    return [str(item["Code"]) for item in (value or [])]


def fetch_bars(http, codes: list[str], start: str, end: str) -> dict[str, dict]:
    payload = http.call(
        "get_market_data",
        {
            "stock_list": list(codes),
            "period": "1d",
            "start_time": start,
            "end_time": end,
            "dividend_type": "none",
            "count": -1,
        },
    )
    return payload if isinstance(payload, dict) else {}


def fetch_events_one(rpc, code: str) -> list[tuple[str, float]]:
    """QMT 逐次除权因子 → [(YYYYMMDD, factor)]，失败返回空。"""
    try:
        payload = rpc.call("get_divid_factors", {"stock_code": code})
    except QmtError:
        return []
    events: list[tuple[str, float]] = []
    if not isinstance(payload, dict):
        return events
    for stamp, values in payload.items():
        try:
            ex_date = datetime.fromtimestamp(int(stamp) / 1000, tz=_beijing()).strftime("%Y%m%d")
        except (TypeError, ValueError, OSError):
            continue
        factor = as_float(values[6]) if isinstance(values, (list, tuple)) and len(values) > 6 else None
        if factor and factor > 0:
            events.append((ex_date, factor))
    return sorted(events)


def _beijing():
    from datetime import timedelta, timezone

    return timezone(timedelta(hours=8))


def load_quantdb_factors(symbol: str) -> tuple[float, float]:
    """返回 (B 日基准因子 adj(B), 最新因子 adj_latest)；缺表按 1.0。"""
    path = os.path.join(QUANTDB_ROOT, "3_financial_data", "dividend_factors", f"{symbol}.parquet")
    if not os.path.exists(path):
        return 1.0, 1.0
    df = pd.read_parquet(path)
    if "adj_factor" not in df.columns or "time" not in df.columns:
        return 1.0, 1.0
    df = df[df["adj_factor"].notna()].sort_values("time")
    if not len(df):
        return 1.0, 1.0
    latest = as_float(df["adj_factor"].iloc[-1]) or 1.0
    boundary_rows = df[df["time"] <= pd.Timestamp(BOUNDARY)]
    base = as_float(boundary_rows["adj_factor"].iloc[-1]) if len(boundary_rows) else 1.0
    return base or 1.0, latest or 1.0


def adjusted_prices(
    bars: list[dict],
    events: list[tuple[str, float]],
    base: float,
    latest: float,
    apply_pre_boundary: bool = False,
):
    """按 QuantDB 口径给每根 bar 加 ``adj``/``fw_*``/``bw_*``（等比复权）。

    ``apply_pre_boundary=False``（默认，与 QuantDB 现状一致）：
    QuantDB 的因子链从 2016-01-04 起算（更早的 adj_factor 是 NaN），
    所以 2016 之前的 ``adj`` 一律取边界基准 ``base``（通常 1.0），
    等价于「前复权只含 2016 年以后的分红」。这样与现有 2016+ 数据无缝衔接。

    ``apply_pre_boundary=True``：用 QMT 逐次因子把 2010-2015 的分红也计入
    （经济上更真，但与 QuantDB 现有序列在 2016-01-04 处不连续，慎用）。
    """
    pending = [(date, factor) for date, factor in sorted(events) if date <= BOUNDARY]
    out = []
    divisor = 1.0
    index = len(pending) - 1
    for bar in sorted(bars, key=lambda b: b["trade_date"]):
        date = bar["trade_date"]
        if apply_pre_boundary:
            while index >= 0 and pending[index][0] > date:
                divisor *= pending[index][1]
                index -= 1
        adj = base / divisor if divisor else base
        row = dict(bar)
        row["adj"] = adj
        for field in ("open", "high", "low", "close"):
            value = bar[field]
            row[f"fw_{field}"] = value * adj / latest if value is not None and latest else value
            row[f"bw_{field}"] = value * adj if value is not None else value
        out.append(row)
    return out


def to_quantdb_rows(bars: Iterable[dict], kind: str) -> pd.DataFrame:
    rows = []
    for bar in bars:
        prefix = "" if kind == "daily_unadjusted" else ("fw_" if kind == "daily_forward" else "bw_")
        rows.append(
            {
                "symbol": bar["code"],
                "time": pd.Timestamp(bar["trade_date"]),
                "open": bar[f"{prefix}open"],
                "high": bar[f"{prefix}high"],
                "low": bar[f"{prefix}low"],
                "close": bar[f"{prefix}close"],
                "volume": bar["volume_shares"],
                "amount": bar["amount_wan"],
            }
        )
    return pd.DataFrame(rows, columns=OUT_COLUMNS)


def parse_bars(records: dict, code: str) -> list[dict]:
    """QMT records → QuantDB 单位（股/万元）的 bar 列表，占位行丢弃。"""
    bars = []
    dates = records.get("stime") or []
    for i, day in enumerate(dates):
        volume_hand = as_float((records.get("volume") or [None] * len(dates))[i])
        close = as_float((records.get("close") or [None] * len(dates))[i])
        if not volume_hand or not close or volume_hand <= 0 or close <= 0:
            continue
        bars.append(
            {
                "code": code,
                "trade_date": str(day),
                "open": as_float((records.get("open") or [None] * len(dates))[i]),
                "high": as_float((records.get("high") or [None] * len(dates))[i]),
                "low": as_float((records.get("low") or [None] * len(dates))[i]),
                "close": close,
                "volume_shares": volume_hand * 100.0,
                "amount_wan": round((as_float((records.get("amount") or [None] * len(dates))[i]) or 0.0) / 10000.0, 2),
            }
        )
    return bars


def write_partitions(stage: str, kind: str, frames: list[pd.DataFrame]) -> int:
    if not frames:
        return 0
    df = pd.concat(frames, ignore_index=True)
    written = 0
    for day, part in df.groupby(df["time"].dt.strftime("%Y%m%d")):
        target = os.path.join(stage, kind, f"dt={day}")
        os.makedirs(target, exist_ok=True)
        path = os.path.join(target, "data.parquet")
        if os.path.exists(path):  # 分块跑时合并，符号级去重（后写覆盖）
            old = pd.read_parquet(path)
            part = pd.concat([old, part], ignore_index=True).drop_duplicates("symbol", keep="last")
        part.sort_values("symbol", ignore_index=True).to_parquet(path, index=False)
        written += 1
    return written


def backfill(args) -> None:
    http = client("http")
    rpc = client("rpc")
    codes = fetch_universe(http)
    if args.offset:
        codes = codes[args.offset :]
    if args.limit:
        codes = codes[: args.limit]
    dates = trading_dates(rpc, args.start, args.end)
    print(f"universe={len(codes)} trading_days={len(dates)} range={dates[0]}~{dates[-1]}", flush=True)

    print("拉取除权因子…", flush=True)
    apply_pre = args.pre2016_factors == "apply"
    if apply_pre:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            events_by_code = dict(zip(codes, pool.map(lambda c: fetch_events_one(rpc, c), codes)))
    else:
        events_by_code = {code: [] for code in codes}

    frames = {kind: [] for kind in KINDS}
    coverage: dict[str, int] = {}
    symbols_with_data = 0
    done = 0
    for batch in split_batches(codes, args.batch):
        done += len(batch)
        try:
            payloads = fetch_bars(http, batch, args.start, args.end)
        except QmtError as exc:
            print(f"batch failed: {exc.code} {str(exc)[:100]}", flush=True)
            continue
        for code in batch:
            records = (payloads.get(code) or {}).get("records") or {}
            bars = parse_bars(records, code)
            if not bars:
                continue
            symbols_with_data += 1
            base, latest = load_quantdb_factors(code)
            enriched = adjusted_prices(
                bars, events_by_code.get(code, []), base, latest, apply_pre_boundary=apply_pre
            )
            for kind in KINDS:
                frames[kind].append(to_quantdb_rows(enriched, kind))
            coverage[code] = len(bars)
        print(f"bars {done}/{len(codes)} symbols_with_data={symbols_with_data}", flush=True)

    os.makedirs(args.stage, exist_ok=True)
    for kind in KINDS:
        parts = write_partitions(args.stage, kind, frames[kind])
        print(f"{kind}: partitions={parts} rows={sum(len(f) for f in frames[kind])}")

    report = {
        "range": [args.start, args.end],
        "universe": len(codes),
        "symbols_with_data": symbols_with_data,
        "trading_days": len(dates),
        "coverage_top": sorted(coverage.items(), key=lambda kv: kv[1], reverse=True)[:5],
        "coverage_bottom": sorted(coverage.items(), key=lambda kv: kv[1])[:5],
        "stage": args.stage,
    }
    print(report)
    if args.apply:
        apply_stage(args.stage, KINDS)
        print("applied to /data/quantdb")


def apply_stage(stage: str, kinds: Iterable[str]) -> None:
    """把 staging 里的 dt=* 分区复制进 /data/quantdb（不覆盖已有分区）。"""
    for kind in kinds:
        src_kind = os.path.join(stage, kind)
        dst_kind = os.path.join(QUANTDB_ROOT, "1_kline_data", kind)
        for name in sorted(os.listdir(src_kind)):
            src = os.path.join(src_kind, name)
            dst = os.path.join(dst_kind, name)
            if os.path.exists(dst):
                continue
            shutil.copytree(src, dst)


def main() -> None:
    parser = argparse.ArgumentParser(description="QMT 日线回填 QuantDB（2016 之前）")
    parser.add_argument("--start", default="20100101")
    parser.add_argument("--end", default="20151231")
    parser.add_argument("--stage", default="/data/quantdb_backfill/qmt_kline_2010_2015")
    parser.add_argument("--batch", type=int, default=500)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 只（冒烟用）")
    parser.add_argument("--offset", type=int, default=0, help="从第 N 只开始（分块跑用）")
    parser.add_argument(
        "--pre2016-factors",
        default="ignore",
        choices=("ignore", "apply"),
        help="ignore=与 QuantDB 现状一致（2016 前不分红调整）；apply=把 2010-2015 分红也计入（与 2016+ 不连续）",
    )
    parser.add_argument("--apply", action="store_true", help="验证后复制进 /data/quantdb")
    args = parser.parse_args()
    backfill(args)


if __name__ == "__main__":
    main()
