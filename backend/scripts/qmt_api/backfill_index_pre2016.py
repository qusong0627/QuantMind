#!/usr/bin/env python3
"""指数日线 2016 前回填：QMT RPC → QuantDB ``1_kline_data/index_daily``。

背景
----
本地 ``index_daily`` 只从 2016-01-04 起分区；2010-2015 的基准指数（000300.SH /
000905.SH / 000001.SH 等）缺失，导致价格类因子库在回填窗口内基准帧全 NaN。

数据源
------
QMT RPC ``get_market_data_ex``（HTTP 桥只覆盖 2021-08 之后，不能用）：

* 指数代码用后缀式（``000300.SH``），返回 2010-01-04 起逐日 bar；
* **单位换算（2016-01-04 重叠日实测）**：
  - ``volume``：QMT 手 → index_daily 股，×100
  - ``amount``：QMT 元 → index_daily 万元，÷1e4
  - open/high/low/close 直接可用

写法
----
逐日分区 ``dt=YYYYMMDD/data.parquet``，列 = ``symbol,time,open,high,low,close,
volume,amount,Category``；已存在的分区**绝不覆盖**（2016+ 现有数据不动）。
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pandas as pd

from .client import QmtError, client

log = logging.getLogger("backfill_index")

INDEX_DIR = Path("/data/quantdb/1_kline_data/index_daily")
VOLUME_LOT_TO_SHARE = 100.0
AMOUNT_YUAN_TO_WAN = 1e4
COLUMNS = ["symbol", "time", "open", "high", "low", "close", "volume", "amount", "Category"]


def existing_categories() -> dict[str, str]:
    """现有分区的 symbol → Category 映射（取最近分区，静态口径）。"""
    parts = sorted(INDEX_DIR.glob("dt=*"))
    if not parts:
        return {}
    df = pd.read_parquet(parts[-1] / "data.parquet", columns=["symbol", "Category"])
    return dict(zip(df["symbol"], df["Category"]))


def existing_symbols() -> list[str]:
    parts = sorted(INDEX_DIR.glob("dt=*"))
    if not parts:
        return []
    df = pd.read_parquet(parts[-1] / "data.parquet", columns=["symbol"])
    return sorted(df["symbol"].unique().tolist())


def fetch_bars(codes: list[str], start: str, end: str) -> dict[str, pd.DataFrame]:
    rpc = client("rpc")
    try:
        out = rpc.call(
            "get_market_data_ex",
            {
                "stock_list": codes,
                "period": "1d",
                "count": -1,
                "start_time": start,
                "end_time": end,
                "dividend_type": "none",
            },
        )
    except QmtError as exc:
        raise SystemExit(f"QMT 取数失败: {exc.code} {str(exc)[:200]}") from exc
    return {code: df for code, df in (out or {}).items() if hasattr(df, "shape") and len(df)}


def to_rows(code: str, df: pd.DataFrame, category: str) -> list[dict]:
    keep = df[["stime", "open", "high", "low", "close", "volume", "amount"]].copy()
    keep["stime"] = pd.to_datetime(keep["stime"].astype(str), format="%Y%m%d", errors="coerce")
    keep = keep.dropna(subset=["stime"])
    keep = keep[pd.to_numeric(keep["close"], errors="coerce") > 0]
    rows = []
    for rec in keep.itertuples(index=False):
        rows.append(
            {
                "symbol": code,
                "time": rec.stime,
                "open": float(rec.open),
                "high": float(rec.high),
                "low": float(rec.low),
                "close": float(rec.close),
                "volume": float(rec.volume) * VOLUME_LOT_TO_SHARE,
                "amount": float(rec.amount) / AMOUNT_YUAN_TO_WAN,
                "Category": category,
            }
        )
    return rows


def write_partitions(rows: list[dict], overwrite: bool = False) -> tuple[int, int]:
    if not rows:
        return 0, 0
    frame = pd.DataFrame(rows, columns=COLUMNS)
    written = skipped = 0
    for day, chunk in frame.groupby(frame["time"].dt.strftime("%Y%m%d")):
        part = INDEX_DIR / f"dt={day}"
        target = part / "data.parquet"
        if target.exists() and not overwrite:
            skipped += 1
            continue
        part.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".parquet.tmp")
        chunk.sort_values("symbol").to_parquet(tmp, index=False)
        tmp.replace(target)
        written += 1
    return written, skipped


def main() -> None:
    ap = argparse.ArgumentParser(description="指数日线 2016 前回填（QMT RPC）")
    ap.add_argument("--start", default="20100101")
    ap.add_argument("--end", default="20151231")
    ap.add_argument("--codes", default="", help="逗号分隔；默认=现有 index_daily 全部指数")
    ap.add_argument("--overwrite", action="store_true", help="覆盖已存在分区（默认不覆盖）")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cats = existing_categories()
    codes = [c for c in args.codes.split(",") if c] or existing_symbols()
    if not codes:
        raise SystemExit(f"{INDEX_DIR} 没有可参考的指数清单")
    log.info("指数 %d 只：%s", len(codes), ",".join(codes[:8]))

    payload = fetch_bars(codes, args.start, args.end)
    missing = sorted(set(codes) - set(payload))
    if missing:
        log.warning("无数据 %d 只：%s", len(missing), ",".join(missing[:10]))

    rows: list[dict] = []
    for code, df in payload.items():
        rows.extend(to_rows(code, df, cats.get(code, "宽基")))
    written, skipped = write_partitions(rows, overwrite=args.overwrite)
    days = sorted({r["time"].strftime("%Y%m%d") for r in rows})
    if days:
        log.info("区间 %s ~ %s", days[0], days[-1])
    log.info("指数 %d 只 / %d 行 → 写 %d 分区，跳过已存在 %d 分区",
             len(payload), len(rows), written, skipped)


if __name__ == "__main__":
    main()
