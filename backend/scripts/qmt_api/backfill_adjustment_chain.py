"""把复权因子链延伸到 2016 之前，并据此重算 QuantDB 的前/后复权序列（staging 输出）。

背景
----
QuantDB 的 ``dividend_factors`` 只从 2016 年起有累计因子（更早是 NaN），所以现有
``daily_backward`` 是「以 2016-01-04 为 1.0 基准」的复权；``daily_forward`` 只折算了
2016 年后的分红。本脚本用 QMT 的逐次除权因子把链往前接到上市，重算：

    累计因子  cum(t) = Π_{e: ex_date(e) <= t} f_e          （基准 1.0 在首个事件之前）
    后复权    backward_new(t) = unadj(t) × cum(t)
    前复权    forward_new(t)  = backward_new(t) / cum(latest)
              = unadj(t) × cum(t) / (pre_total × adj_q_latest)

其中 ``pre_total = cum(2015-12-31)``，``adj_q_latest`` 是 QuantDB 因子表最后一个非空值。

性质（可验证）：

* 2016 年之后：``backward_new = backward_old × pre_total``，``forward_new = forward_old``
* 2016 之前：forward/backward 都变成「含 2010-2015 分红」的真复权值
* 跨 2016-01-04 连续（比值仍是当日真实涨跌）

用法（容器内，分年跑）：

    python -m backend.scripts.qmt_api.backfill_adjustment_chain --build-factors
    python -m backend.scripts.qmt_api.backfill_adjustment_chain --years 2015
    python -m backend.scripts.qmt_api.backfill_adjustment_chain --years 2016-2026

产物写到 ``--stage``（默认 /data/quantdb_backfill/qmt_adj_ext）；验证后再复制回 QuantDB。
"""

from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from .client import QmtError, client
from .models import as_float

QUANTDB_ROOT = "/data/quantdb"
KLINE = os.path.join(QUANTDB_ROOT, "1_kline_data")
FACTORS = os.path.join(QUANTDB_ROOT, "3_financial_data", "dividend_factors")
DEFAULT_STAGE = "/data/quantdb_backfill/qmt_adj_ext"
PRE2016_END = "20151231"


def trading_partitions() -> list[str]:
    path = os.path.join(KLINE, "daily_unadjusted")
    return sorted(name[3:] for name in os.listdir(path) if name.startswith("dt="))


def universe() -> list[str]:
    files = [n[:-8] for n in os.listdir(FACTORS) if n.endswith(".parquet")]
    return sorted(files)


def fetch_events(rpc, symbol: str) -> list[tuple[str, float]]:
    try:
        payload = rpc.call("get_divid_factors", {"stock_code": symbol})
    except QmtError:
        return []
    if not isinstance(payload, dict):
        return []
    from datetime import datetime, timedelta, timezone

    beijing = timezone(timedelta(hours=8))
    events = []
    for stamp, values in payload.items():
        try:
            ex_date = datetime.fromtimestamp(int(stamp) / 1000, tz=beijing).strftime("%Y%m%d")
        except (TypeError, ValueError, OSError):
            continue
        factor = as_float(values[6]) if isinstance(values, (list, tuple)) and len(values) > 6 else None
        if factor and factor > 0:
            events.append((ex_date, factor))
    return sorted(events)


def quantdb_latest(symbol: str) -> float:
    path = os.path.join(FACTORS, f"{symbol}.parquet")
    if not os.path.exists(path):
        return 1.0
    try:
        df = pd.read_parquet(path)
    except Exception:  # noqa: BLE001 - 坏文件按无因子处理
        return 1.0
    if "adj_factor" not in df.columns or "time" not in df.columns:
        return 1.0
    df = df[df["adj_factor"].notna()]
    if not len(df):
        return 1.0
    return as_float(df.sort_values("time")["adj_factor"].iloc[-1]) or 1.0


def build_factors(stage: str, workers: int) -> str:
    rpc = client("rpc")
    symbols = universe()
    print(f"symbols={len(symbols)} workers={workers}", flush=True)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        events_by_symbol = dict(zip(symbols, pool.map(lambda s: fetch_events(rpc, s), symbols)))
    rows = []
    for symbol in symbols:
        events = events_by_symbol[symbol]
        latest_q = quantdb_latest(symbol)
        cum = 1.0
        pre_total = 1.0
        for ex_date, factor in events:
            cum *= factor
            if ex_date <= PRE2016_END:
                pre_total = cum
            rows.append(
                {
                    "symbol": symbol,
                    "ex_date": ex_date,
                    "factor": factor,
                    "cum": cum,
                    "latest_q": latest_q,
                    "pre_total": pre_total,
                }
            )
    os.makedirs(stage, exist_ok=True)
    path = os.path.join(stage, "factors.parquet")
    pd.DataFrame(rows).to_parquet(path, index=False)
    print(f"factors rows={len(rows)} -> {path}")
    return path


def load_factors(stage: str) -> pd.DataFrame:
    path = os.path.join(stage, "factors.parquet")
    if not os.path.exists(path):
        raise SystemExit(f"缺少 {path}，先跑 --build-factors")
    return pd.read_parquet(path)


def apply_cum(frame: pd.DataFrame, factors: pd.DataFrame) -> pd.Series:
    """按 (symbol, trade_date) 取 cum(t)；无事件记 1.0（向量化 merge_asof）。"""
    if factors is None or not len(factors):
        return pd.Series(1.0, index=frame.index)
    left = frame.reset_index().rename(columns={"index": "_idx"})
    left["d"] = left["time"].dt.strftime("%Y%m%d").astype("int64")
    left = left.sort_values("d")
    right = factors[["symbol", "ex_date", "cum"]].copy()
    right["ex_date"] = right["ex_date"].astype("int64")
    right = right.sort_values("ex_date")
    merged = pd.merge_asof(left, right, left_on="d", right_on="ex_date", by="symbol", direction="backward")
    return merged.set_index("_idx")["cum"].fillna(1.0).reindex(frame.index)


def process_year(stage: str, factors: pd.DataFrame, year: str) -> dict:
    # 因子可能 <1（缩股），cum 非单调 → 取按 ex_date 排序后的最后一行，不能用 max
    ordered = factors.sort_values("ex_date")
    latest = ordered.groupby("symbol").agg(pre_total=("pre_total", "last"), latest_q=("latest_q", "last"))
    latest["cum_latest"] = latest["pre_total"] * latest["latest_q"]
    parts = [d for d in trading_partitions() if d.startswith(year)]
    stats = {"year": year, "partitions": len(parts), "fwd_rows": 0, "bwd_rows": 0}
    for day in parts:
        unadj = pd.read_parquet(os.path.join(KLINE, "daily_unadjusted", f"dt={day}", "data.parquet"))
        unadj["time"] = pd.to_datetime(unadj["time"])
        if day > PRE2016_END:
            # 2016 之后：前复权保持 QuantDB 原链（不重算，避免把 QMT 与 QDB 的因子差带进来）
            forward = pd.read_parquet(os.path.join(KLINE, "daily_forward", f"dt={day}", "data.parquet"))
            write_partition(stage, "daily_forward", day, forward)
            stats["fwd_rows"] += len(forward)
        else:
            cum = apply_cum(unadj, factors)
            cum_latest = unadj["symbol"].map(latest["cum_latest"]).fillna(1.0)
            forward = unadj.copy()
            for field in ("open", "high", "low", "close"):
                forward[field] = unadj[field] * cum / cum_latest
            write_partition(stage, "daily_forward", day, forward)
            stats["fwd_rows"] += len(forward)

        backward = pd.read_parquet(os.path.join(KLINE, "daily_backward", f"dt={day}", "data.parquet"))
        if day > PRE2016_END:
            scale = backward["symbol"].map(latest["pre_total"]).fillna(1.0)
            for field in ("open", "high", "low", "close"):
                backward[field] = backward[field] * scale
            stats["bwd_rows"] += len(backward)
        else:
            backward = unadj.copy()
            for field in ("open", "high", "low", "close"):
                backward[field] = unadj[field] * cum
            stats["bwd_rows"] += len(backward)
        write_partition(stage, "daily_backward", day, backward)
    print(stats, flush=True)
    return stats


def write_partition(stage: str, kind: str, day: str, frame: pd.DataFrame) -> None:
    target = os.path.join(stage, kind, f"dt={day}")
    os.makedirs(target, exist_ok=True)
    frame.to_parquet(os.path.join(target, "data.parquet"), index=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="复权因子链延伸 + 前/后复权重算（staging）")
    parser.add_argument("--stage", default=DEFAULT_STAGE)
    parser.add_argument("--build-factors", action="store_true")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--years", default="", help="如 2015 或 2016-2026；空=只建因子")
    args = parser.parse_args()

    if args.build_factors or not os.path.exists(os.path.join(args.stage, "factors.parquet")):
        build_factors(args.stage, args.workers)
    if not args.years:
        return

    factors = load_factors(args.stage)
    if "-" in args.years:
        start, end = args.years.split("-")
        years = [str(y) for y in range(int(start), int(end) + 1)]
    else:
        years = [args.years]
    for year in years:
        process_year(args.stage, factors, year)


if __name__ == "__main__":
    main()
