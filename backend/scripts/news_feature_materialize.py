#!/usr/bin/env python3
"""PG ``news_stock_daily`` → ``6_ml_datasets/news_factors`` 宽表物化。

产物::

    <market_root>/6_ml_datasets/news_factors/dt=YYYYMMDD/data.parquet
    <market_root>/6_ml_datasets/news_factors/dt=YYYYMMDD/_feature_meta.json

- ``symbol`` 后缀式（与 QuantDB / Qlib / 训练链一致）；
- 计数列写 int32，比率/情绪列写 float32；``event_tag_counts``/``payload`` 留在
  PG 审计表，不进入模型特征（避免 JSON 列污染因子轴）；
- 原子写（``.tmp`` → replace）：半写分区不会被扫描器当成成品。

用法（容器内）::

    python backend/scripts/news_feature_materialize.py --market CN --last 5
    python backend/scripts/news_feature_materialize.py --market ALL --last 5
    python backend/scripts/news_feature_materialize.py --market CN \
        --start 2026-12-01 --end 2026-12-04
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.shared.feature_source import resolve_market_root, validate_market  # noqa: E402
from backend.shared.news_feature_store import (  # noqa: E402
    load_daily,
    recent_trade_dates,
)
from backend.shared.news_features import (  # noqa: E402
    COUNT_COLUMNS,
    CUTOFF_POLICY,
    FEATURE_COLUMNS,
    FEATURE_VERSION,
)

logger = logging.getLogger("news_feature_materialize")


def _out_root(market: str, override: str | None = None) -> Path:
    if override:
        return Path(override) / "6_ml_datasets" / "news_factors"
    return resolve_market_root(market) / "6_ml_datasets" / "news_factors"


def _write_partition(rows: list[dict[str, Any]], out_dir: Path, market: str) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    symbols = [str(r["symbol"]) for r in rows]
    columns: dict[str, Any] = {"symbol": pa.array(symbols, type=pa.string())}
    for col in FEATURE_COLUMNS:
        if col in COUNT_COLUMNS:
            values = [None if r.get(col) is None else int(r[col]) for r in rows]
            columns[col] = pa.array(values, type=pa.int32())
        else:
            values = [None if r.get(col) is None else float(r[col]) for r in rows]
            columns[col] = pa.array(values, type=pa.float32())
    table = pa.table(columns)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / ".tmp-data.parquet"
    target = out_dir / "data.parquet"
    try:
        pq.write_table(table, tmp)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    meta = {
        "feature_version": FEATURE_VERSION,
        "cutoff_policy": CUTOFF_POLICY,
        "market": market,
        "trade_date": str(rows[0]["trade_date"]),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rows": len(rows),
        "columns": ["symbol", *FEATURE_COLUMNS],
        "source": "news_stock_daily",
    }
    meta_tmp = out_dir / ".tmp-feature-meta.json"
    meta_tmp.write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    os.replace(meta_tmp, out_dir / "_feature_meta.json")


def materialize(
    market: str,
    *,
    start: date | None = None,
    end: date | None = None,
    last: int | None = None,
    out_override: str | None = None,
) -> dict[str, Any]:
    mk = validate_market(market)
    if last is not None:
        dates = recent_trade_dates(mk, last)
        if not dates:
            return {"market": mk, "dates": 0, "rows": 0, "status": "no_data"}
        start, end = min(dates), max(dates)
    rows = load_daily(mk, start, end)
    if not rows:
        return {"market": mk, "dates": 0, "rows": 0, "status": "no_data"}
    by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_day[row["trade_date"]].append(row)
    root = _out_root(mk, out_override)
    written = 0
    for trade_day in sorted(by_day):
        day_rows = by_day[trade_day]
        out_dir = root / f"dt={trade_day.strftime('%Y%m%d')}"
        _write_partition(day_rows, out_dir, mk)
        written += len(day_rows)
        logger.info("[%s] %s 物化 %d 行 → %s", mk, trade_day, len(day_rows), out_dir)
    return {
        "market": mk,
        "dates": len(by_day),
        "rows": written,
        "status": "ok",
        "out": str(root),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="新闻特征 PG → parquet 物化")
    parser.add_argument("--market", default="CN", help="CN/HK/US/FUTURES 或 ALL")
    parser.add_argument("--start", default=None, help="起（YYYY-MM-DD）")
    parser.add_argument("--end", default=None, help="止（YYYY-MM-DD）")
    parser.add_argument("--last", type=int, default=None, help="最新 N 个交易日")
    parser.add_argument("--out", default=None, help="输出根（默认各市场 data 根）")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    def _day(v: str | None) -> date | None:
        if not v:
            return None
        return datetime.strptime(str(v).replace("-", ""), "%Y%m%d").date()

    markets = (
        ["CN", "HK", "US", "FUTURES"]
        if str(args.market).strip().upper() == "ALL"
        else [args.market]
    )
    for market in markets:
        try:
            info = materialize(
                market,
                start=_day(args.start),
                end=_day(args.end),
                last=args.last,
                out_override=args.out,
            )
            print(
                f"[{info['market']}] {info['status']} · "
                f"{info.get('dates', 0)} 个交易日 · {info.get('rows', 0)} 行"
                + (f" → {info['out']}" if info.get("out") else "")
            )
        except Exception as exc:  # noqa: BLE001 - 单市场失败不阻断其他
            logger.exception("[%s] 物化失败", market)
            print(f"[{market}] failed: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
