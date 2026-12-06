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
from backend.shared.news_event_store import load_signals_for_dates  # noqa: E402
from backend.shared.news_feature_store import (  # noqa: E402
    load_daily,
    load_industry_daily,
    load_market_daily,
    load_stock_industry_map,
    recent_trade_dates,
)
from backend.shared.news_features import (  # noqa: E402
    ALL_FEATURE_COLUMNS,
    COUNT_COLUMNS,
    CUTOFF_POLICY,
    INDUSTRY_FEATURE_COLUMNS,
    MARKET_FEATURE_COLUMNS,
    PANEL_VERSION,
)

logger = logging.getLogger("news_feature_materialize")


def _out_root(market: str, override: str | None = None) -> Path:
    if override:
        return Path(override) / "6_ml_datasets" / "news_factors"
    return resolve_market_root(market) / "6_ml_datasets" / "news_factors"


_OHLCV = ("open", "high", "low", "close", "volume", "amount")


def _load_ohlcv(market: str, trade_day: date) -> dict[str, dict[str, Any]]:
    """读同日 l1_factors 的 date/OHLCV，供训练因子源契约（REQUIRED_COLUMNS）使用。"""
    import pandas as pd

    p = (
        resolve_market_root(market)
        / "6_ml_datasets"
        / "l1_factors"
        / f"dt={trade_day.strftime('%Y%m%d')}"
        / "data.parquet"
    )
    if not p.is_file():
        return {}
    try:
        df = pd.read_parquet(p, columns=["symbol", "date", *_OHLCV])
    except Exception:  # noqa: BLE001 - 缺列/坏分区只影响 OHLCV，不阻断特征
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in df.to_dict("records"):
        out[str(row["symbol"])] = row
    return out


def _write_partition(rows: list[dict[str, Any]], out_dir: Path, market: str) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    symbols = [str(r["symbol"]) for r in rows]
    columns: dict[str, Any] = {"symbol": pa.array(symbols, type=pa.string())}
    dates = [
        r.get("date") or r.get("trade_date") for r in rows
    ]
    columns["date"] = pa.array(dates, type=pa.date32())
    for col in _OHLCV:
        values = [None if r.get(col) is None else float(r[col]) for r in rows]
        columns[col] = pa.array(values, type=pa.float64())
    for col in ALL_FEATURE_COLUMNS:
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
        "feature_version": PANEL_VERSION,
        "cutoff_policy": CUTOFF_POLICY,
        "market": market,
        "trade_date": str(rows[0]["trade_date"]),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rows": len(rows),
        "columns": ["symbol", "date", *_OHLCV, *ALL_FEATURE_COLUMNS],
        "source": "news_stock_daily+news_signal+l1_factors",
    }
    meta_tmp = out_dir / ".tmp-feature-meta.json"
    meta_tmp.write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    os.replace(meta_tmp, out_dir / "_feature_meta.json")


def attach_event_features(
    rows: list[dict[str, Any]], signals: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把 ``news_signal`` 的 T+1/T+5 与事件分解并入日频行（原地更新）。

    无信号的行：``n_events=0``（“没事件”是有效信息），其余事件列 None；
    有信号但 components 缺 events 的旧行：同样记 0，不造数。
    """
    by_key: dict[tuple[str, Any], dict[str, dict[str, Any]]] = {}
    for sig in signals:
        key = (str(sig.get("instrument") or ""), sig.get("trade_date"))
        by_key.setdefault(key, {})[str(sig.get("horizon") or "")] = sig
    for row in rows:
        key = (str(row.get("symbol") or ""), row.get("trade_date"))
        sigs = by_key.get(key, {})
        t1, t5 = sigs.get("T+1"), sigs.get("T+5")
        row["risk_t1"] = t1.get("risk_score") if t1 else None
        row["opp_t1"] = t1.get("opp_score") if t1 else None
        row["risk_t5"] = t5.get("risk_score") if t5 else None
        row["opp_t5"] = t5.get("opp_score") if t5 else None
        confs = [
            float(s.get("confidence"))
            for s in (t1, t5)
            if s and s.get("confidence") is not None
        ]
        row["signal_conf"] = max(confs) if confs else None
        comps = (t1 or t5 or {}).get("components") or {}
        events = comps.get("events") or []
        row["n_events"] = len(events)
        novelties = [
            float(e["novelty"]) for e in events if e.get("novelty") is not None
        ]
        row["novelty_mean"] = (
            round(sum(novelties) / len(novelties), 6) if novelties else None
        )
        row["novelty_max"] = round(max(novelties), 6) if novelties else None
        indep = [
            int(e["n_independent"])
            for e in events
            if e.get("n_independent") is not None
        ]
        row["n_independent_sources"] = max(indep) if indep else None
    return rows


def attach_context_features(
    rows: list[dict[str, Any]],
    industry_map: dict[str, str],
    industry_rows: list[dict[str, Any]],
    market_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把行业级/市场级日频读数并入个股行（无行业/无当日读数 → None）。"""
    by_industry = {
        (str(r.get("industry") or ""), r.get("trade_date")): r
        for r in industry_rows
    }
    by_market = {r.get("trade_date"): r for r in market_rows}
    ind_src = {
        "ind_news_n": "n_articles",
        "ind_news_sent_mean": "sentiment_mean",
        "ind_news_bullishness": "bullishness",
        "ind_news_n_risk": "n_risk",
        "ind_news_n_pos_strong": "n_pos_strong",
        "ind_news_n_sources": "n_sources",
        "ind_news_risk_ratio": "risk_ratio",
    }
    mkt_src = {
        "mkt_news_n": "n_articles",
        "mkt_news_sent_mean": "sentiment_mean",
        "mkt_news_bullishness": "bullishness",
        "mkt_news_n_risk": "n_risk",
        "mkt_news_n_pos_strong": "n_pos_strong",
        "mkt_news_n_sources": "n_sources",
    }
    for row in rows:
        symbol = str(row.get("symbol") or "")
        day = row.get("trade_date")
        ind = by_industry.get((industry_map.get(symbol, ""), day))
        for col in INDUSTRY_FEATURE_COLUMNS:
            row[col] = ind.get(ind_src[col]) if ind else None
        mkt = by_market.get(day)
        for col in MARKET_FEATURE_COLUMNS:
            row[col] = mkt.get(mkt_src[col]) if mkt else None
    return rows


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
    dates = sorted({row["trade_date"] for row in rows})
    attach_event_features(rows, load_signals_for_dates(dates))
    attach_context_features(
        rows,
        load_stock_industry_map(),
        load_industry_daily(mk, dates),
        load_market_daily(mk, dates),
    )
    by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_day[row["trade_date"]].append(row)
    root = _out_root(mk, out_override)
    written = 0
    for trade_day in sorted(by_day):
        day_rows = by_day[trade_day]
        ohlcv = _load_ohlcv(mk, trade_day)
        for row in day_rows:
            row.setdefault("date", trade_day)
            extra = ohlcv.get(str(row.get("symbol") or "")) or {}
            for col in _OHLCV:
                row[col] = extra.get(col)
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
