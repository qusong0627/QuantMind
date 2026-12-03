"""东财龙虎榜回填（2007+，实测 2007-01-04 起；2006 及更早为空）。

接口：``datacenter-web.eastmoney.com`` 的 ``RPT_DAILYBILLBOARD_DETAILSNEW``。
每天一次请求（pageSize=500，通常单页），1.05s 节流防封。
"""

from __future__ import annotations

import json
import random
import time
from datetime import datetime, timezone

import pandas as pd
import requests

from . import store

URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
MIN_INTERVAL = 1.05
_last_call = [0.0]


def _throttle() -> None:
    wait = MIN_INTERVAL - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait + random.uniform(0.05, 0.25))
    _last_call[0] = time.time()


def fetch_day(date_iso: str, retries: int = 3) -> list[dict]:
    """拉取某交易日全部龙虎榜记录（含分页）。"""
    rows: list[dict] = []
    page = 1
    while True:
        params = {
            "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW",
            "columns": "ALL",
            "filter": f"(TRADE_DATE>='{date_iso}')(TRADE_DATE<='{date_iso}')",
            "pageNumber": str(page),
            "pageSize": "500",
            "sortColumns": "BILLBOARD_NET_AMT",
            "sortTypes": "-1",
            "source": "WEB",
            "client": "WEB",
        }
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            try:
                _throttle()
                resp = requests.get(
                    URL, params=params, headers={"User-Agent": UA}, timeout=20
                )
                resp.raise_for_status()
                data = resp.json()
                result = data.get("result") or {}
                batch = result.get("data") or []
                rows.extend(batch)
                pages = int(result.get("pages") or 1)
                if page >= pages or not batch:
                    return rows
                page += 1
                break
            except Exception as exc:  # noqa: BLE001 — 网络/解析异常统一重试
                last_err = exc
                if attempt >= retries:
                    raise
                time.sleep(2.0 * (attempt + 1))
        if last_err and not rows:
            raise last_err
    return rows


def map_rows(rows: list[dict]) -> pd.DataFrame:
    """原始字段 → 分析友好列（金额统一为万元）。"""
    out = []
    for r in rows:
        out.append(
            {
                "trade_date": str(r.get("TRADE_DATE") or "")[:10].replace("-", ""),
                "symbol": r.get("SECUCODE") or "",
                "code": r.get("SECURITY_CODE") or "",
                "name": r.get("SECURITY_NAME_ABBR") or "",
                "close": r.get("CLOSE_PRICE"),
                "change_pct": r.get("CHANGE_RATE"),
                "net_buy_wan": _wan(r.get("BILLBOARD_NET_AMT")),
                "buy_wan": _wan(r.get("BILLBOARD_BUY_AMT")),
                "sell_wan": _wan(r.get("BILLBOARD_SELL_AMT")),
                "deal_wan": _wan(r.get("BILLBOARD_DEAL_AMT")),
                "turnover_rate": r.get("TURNOVERRATE"),
                "explanation": r.get("EXPLANATION") or "",
                "explain_short": r.get("EXPLAIN") or "",
                "trade_market": r.get("TRADE_MARKET") or "",
                "buy_seat": r.get("BUY_SEAT_NEW") or r.get("BUY_SEAT"),
                "sell_seat": r.get("SELL_SEAT_NEW") or r.get("SELL_SEAT"),
                "trade_id": r.get("TRADE_ID"),
                "d1_pct": r.get("D1_CLOSE_ADJCHRATE"),
                "d5_pct": r.get("D5_CLOSE_ADJCHRATE"),
                "d10_pct": r.get("D10_CLOSE_ADJCHRATE"),
                "raw_json": json.dumps(r, ensure_ascii=False, default=str),
            }
        )
    return pd.DataFrame(out)


def _wan(v: object) -> float | None:
    try:
        return round(float(v) / 10000.0, 4)
    except (TypeError, ValueError):
        return None


def run_lhb(start: int = 20100101, end: int = 20991231, resume: bool = True) -> dict:
    cp = store.Checkpoint()
    days = store.trading_days(start, end)
    done = skipped = empty = rows_total = 0
    try:
        for day in days:
            key = str(day)
            if resume and cp.status("lhb_day", key) in ("done", "empty"):
                skipped += 1
                continue
            iso = store.iso(day)
            try:
                rows = fetch_day(iso)
            except Exception as exc:  # noqa: BLE001 — 单日失败不阻塞全量
                cp.mark("lhb_day", key, "error", str(exc)[:500])
                continue
            df = map_rows(rows)
            if df.empty:
                empty += 1
                cp.mark("lhb_day", key, "empty")
                continue
            store.write_partition("lhb", day, df)
            rows_total += len(df)
            done += 1
            cp.mark("lhb_day", key, "done", f"rows={len(df)}")
            if done % 100 == 0:
                print(
                    f"[lhb] {iso} done={done} rows={rows_total} skipped={skipped}",
                    flush=True,
                )
    finally:
        cp.close()

    stats = {
        "job": "lhb",
        "days_total": len(days),
        "days_done": done,
        "days_skipped": skipped,
        "days_empty": empty,
        "rows": rows_total,
        "first_day": days[0] if days else None,
        "last_day": days[-1] if days else None,
    }
    store.update_manifest(
        "lhb",
        {
            "source": "eastmoney RPT_DAILYBILLBOARD_DETAILSNEW",
            "start": stats["first_day"],
            "end": stats["last_day"],
            "caveats": [
                "2006 及更早实测无数据；2010 起为本次回填范围",
                "金额字段已转万元；原始行保留 raw_json",
                "同一股票可能因多条上榜原因出现多行，统计时按需去重",
            ],
            "stats": stats,
        },
    )
    return stats
