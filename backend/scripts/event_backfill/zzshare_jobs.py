"""zzshare 事件类回填：涨停明细/原因（2019-04+）、板块排名（2023+）、情绪序列。

源边界（实测 2026-12-03）：
- ``uplimit_stocks`` / ``review_uplimit_reason``：2019-01 空、2019-04 起有。
- ``plates_rank``：2022 空、2023 起有。
- ``market_sentiment`` 2020-01 起、``sentiment_market_hot_day`` 2019-09 起、
  ``market_style`` 2014 起。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pandas as pd

from . import store

MIN_INTERVAL = 0.7
_last_call = [0.0]


def _throttle() -> None:
    wait = MIN_INTERVAL - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()


def _api():
    from zzshare.client import DataApi

    token = (
        os.environ.get("ZZSHARE_TOKEN")
        or Path(os.path.expanduser("~/.config/zzshare/token"))
        .read_text(encoding="utf-8")
        .strip()
    )
    return DataApi(token=token, timeout=(5, 30), max_retries=1)


def _to_frame(items: list[dict], date: int) -> pd.DataFrame:
    if not items:
        return pd.DataFrame()
    df = pd.DataFrame(items)
    df["date"] = date
    df["raw_json"] = [json.dumps(x, ensure_ascii=False, default=str) for x in items]
    return df


def run_limit_up_vendor(
    start: int = 20190401, end: int = 20991231, resume: bool = True
) -> dict:
    """涨停明细 + 涨停原因（按日分区）。"""
    api = _api()
    cp = store.Checkpoint()
    days = [d for d in store.trading_days(start, end) if d >= 20190401]
    done = skipped = empty = failed = rows_ev = rows_reason = 0
    try:
        for day in days:
            key = str(day)
            if resume and cp.status("zz_limit_up_day", key) in ("done", "empty"):
                skipped += 1
                continue
            iso = store.iso(day)
            try:
                _throttle()
                ev = _to_frame(api.uplimit_stocks(date1=iso) or [], day)
                _throttle()
                groups = api.review_uplimit_reason(date1=iso) or []
                reason_rows: list[dict] = []
                for g in groups:
                    base = {
                        "plate_code": g.get("plate_code"),
                        "plate_name": g.get("plate_name"),
                        "plate_score": g.get("plate_score"),
                    }
                    for s in g.get("stocks") or []:
                        reason_rows.append({**base, **s})
                reasons = _to_frame(reason_rows, day)
                if ev.empty and reasons.empty:
                    empty += 1
                    cp.mark("zz_limit_up_day", key, "empty")
                    continue
                if not ev.empty:
                    store.write_partition("limit_up_vendor", day, ev)
                    rows_ev += len(ev)
                if not reasons.empty:
                    store.write_partition("limit_up_reason", day, reasons)
                    rows_reason += len(reasons)
                done += 1
                cp.mark(
                    "zz_limit_up_day",
                    key,
                    "done",
                    f"ev={len(ev)},reason={len(reasons)}",
                )
                if done % 100 == 0:
                    print(
                        f"[zz-limit] {iso} done={done} ev={rows_ev} reason={rows_reason}",
                        flush=True,
                    )
            except Exception as exc:  # noqa: BLE001 — 单日失败继续
                failed += 1
                cp.mark("zz_limit_up_day", key, "error", str(exc)[:400])
    finally:
        try:
            api.close()
        finally:
            cp.close()

    stats = {
        "job": "zz_limit_up",
        "days_total": len(days),
        "days_done": done,
        "days_skipped": skipped,
        "days_empty": empty,
        "days_failed": failed,
        "rows_uplimit": rows_ev,
        "rows_reason": rows_reason,
        "first_day": days[0] if days else None,
        "last_day": days[-1] if days else None,
    }
    store.update_manifest(
        "limit_up_vendor",
        {
            "source": "zzshare uplimit_stocks + review_uplimit_reason",
            "start": stats["first_day"],
            "end": stats["last_day"],
            "caveats": [
                "源端 2019-04 起；2019-04 之前请用日线派生 limit_up_events",
                "uplimit_stocks 一票多行（按板块展开），统计家数先按 stock_code 去重",
            ],
            "stats": stats,
        },
    )
    return stats


def run_plates_rank(
    start: int = 20230103, end: int = 20991231, resume: bool = True
) -> dict:
    """开盘啦板块排名（17 题材/15 概念/14 行业）。"""
    api = _api()
    cp = store.Checkpoint()
    days = [d for d in store.trading_days(start, end) if d >= 20230103]
    done = skipped = empty = failed = rows_total = 0
    try:
        for day in days:
            key = str(day)
            if resume and cp.status("zz_plates_day", key) in ("done", "empty"):
                skipped += 1
                continue
            iso = store.iso(day)
            frames = []
            try:
                for ptype in (17, 15, 14):
                    _throttle()
                    items = (
                        api.plates_rank(plate_type=ptype, date1=iso, limit=1000) or []
                    )
                    if items:
                        frames.append(pd.DataFrame(items))
                df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
                if df.empty:
                    empty += 1
                    cp.mark("zz_plates_day", key, "empty")
                    continue
                df["date"] = day
                store.write_partition("plates_rank_vendor", day, df)
                rows_total += len(df)
                done += 1
                cp.mark("zz_plates_day", key, "done", f"rows={len(df)}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                cp.mark("zz_plates_day", key, "error", str(exc)[:400])
    finally:
        try:
            api.close()
        finally:
            cp.close()

    stats = {
        "job": "zz_plates_rank",
        "days_total": len(days),
        "days_done": done,
        "days_skipped": skipped,
        "days_empty": empty,
        "days_failed": failed,
        "rows": rows_total,
    }
    store.update_manifest(
        "plates_rank_vendor",
        {
            "source": "zzshare plates_rank",
            "start": days[0] if days else None,
            "end": days[-1] if days else None,
            "caveats": ["源端 2023 起；更早只能做代理指标（派生）"],
            "stats": stats,
        },
    )
    return stats


def run_sentiment() -> dict:
    """情绪序列（整段返回，单文件落盘）。"""
    api = _api()
    out: dict[str, int] = {}
    try:
        _throttle()
        style = api.market_style(date1="2014-01-01") or []
        if style:
            store.write_table("sentiment/market_style.parquet", pd.DataFrame(style))
            out["market_style"] = len(style)

        _throttle()
        hot = api.sentiment_market_hot_day(date="2019-09-02") or []
        if hot:
            store.write_table("sentiment/market_hot_day.parquet", pd.DataFrame(hot))
            out["market_hot_day"] = len(hot)

        _throttle()
        senti = api.market_sentiment(date1="2019-01-01") or []
        if senti:
            df = pd.DataFrame(senti)
            df["date"] = df["date"].astype(str)
            store.write_table("sentiment/market_sentiment.parquet", df)
            out["market_sentiment"] = len(senti)
    finally:
        api.close()

    store.update_manifest(
        "sentiment",
        {
            "source": "zzshare market_style / sentiment_market_hot_day / market_sentiment",
            "series": out,
            "caveats": [
                "market_style 2014-01 起；hot_day 2019-09 起；market_sentiment 2020-01 起",
                "2016 前情绪指数无源，只能用日线派生宽度（breadth）",
            ],
        },
    )
    return {"job": "sentiment", **out}
