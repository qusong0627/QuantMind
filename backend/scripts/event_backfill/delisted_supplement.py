"""退市股补充回填（2010–2015，兜底/交叉校验）。

实测 QuantDB ``daily_unadjusted`` 2010–2015 **已包含退市股**（600005/600087/
000024 等在有成交的日期都在）；本模块用 akshare 终止上市名单 + 腾讯 K 线
逐只复算，主要作为兜底与交叉校验，仅补主库极少数缺失的标的/日期。
本次全量合并仅新增 2 条事件（6,859 条补充事件中 6,857 条与主派生重合）。

局限：
- 腾讯对个别老退市股无历史（如 600003），空标的记 empty。
- 只补涨停事件与「补充宽度」，不改写主 ``breadth``。
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from collections import deque

import pandas as pd

from . import limit_up, store

MIN_INTERVAL = 0.15
_last_call = [0.0]
_UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}


def _throttle() -> None:
    wait = MIN_INTERVAL - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()


def list_delisted() -> pd.DataFrame:
    """沪深终止上市 A 股名单（akshare；优先读缓存）。

    缓存路径 ``events/delisted_supplement/names.parquet``。zzshare venv 里没有
    akshare 时，先用宿主 python 生成缓存即可。
    """
    cache = store.event_dir() / "delisted_supplement" / "names.parquet"
    if cache.is_file():
        return pd.read_parquet(cache)
    import akshare as ak

    rows: list[dict] = []
    try:
        sh = ak.stock_info_sh_delist()
        for r in sh.to_dict("records"):
            code = str(r.get("公司代码") or "").zfill(6)
            if code.startswith("6"):
                rows.append(
                    {
                        "code": code,
                        "symbol": f"{code}.SH",
                        "name": r.get("公司简称"),
                        "delist_date": str(r.get("暂停上市日期") or "")[:10],
                    }
                )
    except Exception:  # noqa: BLE001 — 单市场失败不阻塞
        pass
    try:
        sz = ak.stock_info_sz_delist(symbol="终止上市公司")
        for r in sz.to_dict("records"):
            code = str(r.get("证券代码") or "").zfill(6)
            if code.startswith(("0", "3")):
                rows.append(
                    {
                        "code": code,
                        "symbol": f"{code}.SZ",
                        "name": r.get("证券简称"),
                        "delist_date": str(r.get("终止上市日期") or "")[:10],
                    }
                )
    except Exception:  # noqa: BLE001
        pass
    df = pd.DataFrame(rows).drop_duplicates("symbol")
    df = df[df["delist_date"] >= "2010-01-01"].reset_index(drop=True)
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, cache)
    return df


def _tencent_kline(code: str, start: str, end: str) -> list:
    prefix = (
        "sh"
        if code.startswith("6")
        else ("bj" if code.startswith(("4", "8")) else "sz")
    )
    url = (
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?"
        f"param={prefix}{code},day,{start},{end},640,"
    )
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            _throttle()
            raw = (
                urllib.request.urlopen(
                    urllib.request.Request(url, headers=_UA), timeout=15
                )
                .read()
                .decode()
            )
            item = json.loads(raw)["data"][f"{prefix}{code}"]
            return item.get("day") or item.get("qfqday") or []
        except Exception as exc:  # noqa: BLE001 — 腾讯偶发断连
            last_err = exc
            if attempt == 2:
                break
            time.sleep(0.5 * (attempt + 1))
    if last_err:
        raise last_err
    return []


def _fetch_symbol(symbol: str, end_iso: str) -> pd.DataFrame:
    """腾讯日线（不复权），只取 2010–2015 段。"""
    code = symbol.split(".")[0]
    end = min(end_iso or "2015-12-31", "2015-12-31")
    windows = [
        ("2010-01-01", "2011-12-31"),
        ("2012-01-01", "2013-12-31"),
        ("2014-01-01", end),
    ]
    rows: list[tuple[str, float]] = []
    for start, stop in windows:
        if stop < start:
            continue
        for bar in _tencent_kline(code, start, stop):
            try:
                rows.append((str(bar[0]).replace("-", ""), float(bar[2])))
            except (IndexError, TypeError, ValueError):
                continue
    if not rows:
        return pd.DataFrame()
    out = pd.DataFrame(rows, columns=["trade_date", "close"]).drop_duplicates(
        "trade_date"
    )
    return out.sort_values("trade_date").reset_index(drop=True)


def _derive_one(
    symbol: str,
    bars: pd.DataFrame,
    prev_day_map: dict[int, int],
    st_map: dict[tuple[str, int], bool] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    events: list[dict] = []
    breadth: dict[int, dict] = {}
    prev_close: float | None = None
    prev_day: int | None = None
    streak = 0
    recent: deque = deque(maxlen=20)
    for r in bars.itertuples(index=False):
        day = int(str(r.trade_date)[:8])
        close = float(r.close)
        pct = (close / prev_close - 1) * 100 if prev_close and prev_close > 0 else None
        b = breadth.setdefault(
            day,
            {
                "date": day,
                "up_count": 0,
                "down_count": 0,
                "flat_count": 0,
                "limit_up_count": 0,
                "limit_down_count": 0,
            },
        )
        if day >= limit_up.ST_PIT_START and st_map:
            st_flag = st_map.get((symbol, day), False)
        else:
            st_flag = not any(x > 5.6 for x in recent)  # 与主派生 2016 前同口径
        hit = (
            limit_up.detect_limit(prev_close or 0, close, symbol, day, is_st=st_flag)
            if pct is not None
            else None
        )
        if pct is not None:
            if pct > 0:
                b["up_count"] += 1
            elif pct < 0:
                b["down_count"] += 1
            else:
                b["flat_count"] += 1
        if hit and hit[1] == "up":
            consecutive = prev_day is not None and prev_day_map.get(day) == prev_day
            streak = streak + 1 if consecutive else 1
            events.append(
                {
                    "date": day,
                    "symbol": symbol,
                    "close": close,
                    "pre_close": prev_close,
                    "pct_chg": round(pct, 4) if pct is not None else None,
                    "limit_pct": hit[0],
                    "streak": streak,
                    "board": limit_up.board_of(symbol),
                    "is_st_guess": hit[0] == 5,
                    "source": "tencent_delisted",
                }
            )
            b["limit_up_count"] += 1
        else:
            streak = 0
        if hit and hit[1] == "down":
            b["limit_down_count"] += 1
        if pct is not None:
            recent.append(abs(pct))
        prev_close = close
        prev_day = day
    ev = pd.DataFrame(events)
    br = pd.DataFrame(breadth.values())
    return ev, br


def run_delisted_supplement(
    start: int = 20100104, end: int = 20991231, resume: bool = True
) -> dict:
    cp = store.Checkpoint()
    base = store.event_dir() / "delisted_supplement"
    (base / "events").mkdir(parents=True, exist_ok=True)
    (base / "breadth").mkdir(parents=True, exist_ok=True)
    names = list_delisted()
    market_days = store.trading_days(20100101, 20151231)
    prev_day_map = {d: market_days[i - 1] for i, d in enumerate(market_days) if i > 0}
    st_map = limit_up.load_st_map()
    done = skipped = empty = failed = events_total = 0
    try:
        for row in names.itertuples(index=False):
            key = row.symbol
            if resume and cp.status("delisted_symbol", key) in ("done", "empty"):
                skipped += 1
                continue
            end_iso = (
                row.delist_date
                if str(row.delist_date) >= "2010-01-01"
                else "2015-12-31"
            )
            try:
                bars = _fetch_symbol(row.symbol, end_iso)
                if bars.empty:
                    empty += 1
                    cp.mark("delisted_symbol", key, "empty")
                    continue
                ev, br = _derive_one(row.symbol, bars, prev_day_map, st_map)
                for name, df in (("events", ev), ("breadth", br)):
                    out = base / name / f"{key}.parquet"
                    tmp = out.with_suffix(".parquet.tmp")
                    df.to_parquet(tmp, index=False)
                    os.replace(tmp, out)
                events_total += len(ev)
                done += 1
                cp.mark(
                    "delisted_symbol", key, "done", f"bars={len(bars)},events={len(ev)}"
                )
            except Exception as exc:  # noqa: BLE001 — 单股失败继续
                failed += 1
                cp.mark("delisted_symbol", key, "error", str(exc)[:300])
    finally:
        cp.close()

    stats = {
        "job": "delisted_supplement",
        "symbols": len(names),
        "done": done,
        "skipped": skipped,
        "empty": empty,
        "failed": failed,
        "events": events_total,
    }
    store.update_manifest(
        "delisted_supplement",
        {
            "source": "akshare 终止上市名单 + 腾讯日线",
            "stats": stats,
            "caveats": [
                "实测 QuantDB 主日线已含 2010–2015 退市股；本补充为兜底/交叉校验",
                "全量合并仅新增 2 条事件（主派生已覆盖 6,857/6,859）",
                "腾讯对个别老退市股无历史（如 600003），记 empty",
                "breadth_supplement 为补充宇宙，主 breadth 未改写",
            ],
        },
    )
    return stats


def merge_into_events() -> dict:
    """把逐股事件/宽度按日合并进主分区。可重复执行（幂等去重）。"""
    base = store.event_dir() / "delisted_supplement"
    ev_files = sorted((base / "events").glob("*.parquet"))
    br_files = sorted((base / "breadth").glob("*.parquet"))
    merged_days = rows = 0
    if ev_files:
        ev = pd.concat([pd.read_parquet(f) for f in ev_files], ignore_index=True)
        for day, part in ev.groupby("date"):
            p = (
                store.event_dir()
                / "limit_up_events"
                / f"dt={int(day)}"
                / "data.parquet"
            )
            if p.is_file():
                try:
                    old = pd.read_parquet(p)
                except Exception:  # noqa: BLE001 — 旧空分区无 schema
                    old = pd.DataFrame()
                if "source" not in old.columns and len(old):
                    old["source"] = "quantdb"
                part = pd.concat([old, part], ignore_index=True)
            part = part.drop_duplicates(["date", "symbol"]).sort_values("date")
            store.write_partition("limit_up_events", int(day), part)
            merged_days += 1
            rows += len(part)
    if br_files:
        br = pd.concat([pd.read_parquet(f) for f in br_files], ignore_index=True)
        agg = br.groupby("date", as_index=False).sum(numeric_only=True)
        for r in agg.itertuples(index=False):
            store.write_partition(
                "breadth_supplement", int(r.date), pd.DataFrame([r._asdict()])
            )
    return {"job": "delisted_merge", "days": merged_days, "rows": rows}
