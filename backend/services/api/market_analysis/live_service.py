"""在线版实时市场数据大屏服务（数据源：quantmindai.cn Redis DB5 snapshot:full）。

设计要点：
- 主数据源：直读远端行情 Redis DB5 中的 `qm:cache:{sha1('snapshot:full')}` 紧凑数组
  `[symbol, price, preClose, open, high, low, volume, amount, ts, stale]`，
  单次 GET 即可拿到全市场 7700+ 只股票实时快照，进程内带 2s 短缓存。
- 指数快照：`snapshot:full` 不包含指数，由同一 Redis 实例的 DB3
  `market:index:snapshot:*` pipeline 读取 6 大核心指数（毫秒级、零外网依赖）。
- 行业成分：读取内置 `data/ths-l2-industry-constituents.json`（同花顺二级 90 类）
  与 `data/a-share-names.json`，按成交额加权聚合行业涨跌、宽度与领涨股。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import redis

from backend.shared.quote_redis_config import (
    remote_quote_redis_host,
    remote_quote_redis_password,
    remote_quote_redis_port,
)

logger = logging.getLogger(__name__)

_DATA_DIR = Path(__file__).resolve().parent / "data"
_CONSTITUENTS_FILE = _DATA_DIR / "ths-l2-industry-constituents.json"
_NAMES_FILE = _DATA_DIR / "a-share-names.json"

_SNAPSHOT_KEY = "qm:cache:" + hashlib.sha1(b"snapshot:full").hexdigest()
_CACHE_TTL_SEC = 2.0
_INDEX_CACHE_TTL_SEC = 5.0
_STALE_SEC = 300

_INDEX_META: tuple[tuple[str, str], ...] = (
    ("000001.SH", "上证指数"),
    ("399001.SZ", "深证成指"),
    ("399006.SZ", "创业板指"),
    ("000300.SH", "沪深300"),
    ("000905.SH", "中证500"),
    ("000016.SH", "上证50"),
)

_lock = threading.Lock()
_redis_db5: redis.Redis | None = None
_redis_db3: redis.Redis | None = None
_snap_cache: tuple[float, dict[str, Any]] | None = None
_idx_cache: tuple[float, list[dict[str, Any]]] | None = None
_constituents_cache: tuple[float, list[dict[str, Any]]] | None = None
_names_cache: tuple[float, dict[str, str]] | None = None


def _get_redis_db5() -> redis.Redis:
    global _redis_db5
    if _redis_db5 is None:
        db = int(os.getenv("REMOTE_CACHE_REDIS_DB", "5") or "5")
        _redis_db5 = redis.Redis(
            host=remote_quote_redis_host(),
            port=remote_quote_redis_port(),
            password=remote_quote_redis_password(),
            db=db,
            decode_responses=True,
            socket_connect_timeout=4,
            socket_timeout=8,
        )
    return _redis_db5


def _get_redis_db3() -> redis.Redis:
    global _redis_db3
    if _redis_db3 is None:
        _redis_db3 = redis.Redis(
            host=remote_quote_redis_host(),
            port=remote_quote_redis_port(),
            password=remote_quote_redis_password(),
            db=3,
            decode_responses=True,
            socket_connect_timeout=4,
            socket_timeout=5,
        )
    return _redis_db3


def _is_ashare_symbol(symbol: str) -> bool:
    """剔除 ETF/LOF 基金，仅统计 A 股股票。"""
    code = str(symbol or "").strip().split(".")[0]
    if len(code) != 6 or not code.isdigit():
        return False
    prefix = code[:2]
    return prefix in ("60", "68", "00", "30", "92") or code[0] in ("4", "8")


def _load_constituents() -> list[dict[str, Any]]:
    global _constituents_cache
    stat = _CONSTITUENTS_FILE.stat()
    if _constituents_cache and _constituents_cache[0] == stat.st_mtime:
        return _constituents_cache[1]
    raw = json.loads(_CONSTITUENTS_FILE.read_text(encoding="utf-8"))
    items = raw.get("items") or []
    _constituents_cache = (stat.st_mtime, items)
    return items


def _load_names() -> dict[str, str]:
    global _names_cache
    try:
        stat = _NAMES_FILE.stat()
        if _names_cache and _names_cache[0] == stat.st_mtime:
            return _names_cache[1]
        raw = json.loads(_NAMES_FILE.read_text(encoding="utf-8"))
        mapping = {
            str(x.get("symbol") or ""): str(x.get("name") or "")
            for x in (raw.get("items") or [])
            if x.get("symbol")
        }
        _names_cache = (stat.st_mtime, mapping)
        return mapping
    except Exception as exc:  # noqa: BLE001
        logger.warning("[market-live] load names failed: %s", exc)
        return _names_cache[1] if _names_cache else {}


def _pct_of(price: float, pre_close: float) -> float:
    return (price / pre_close - 1.0) * 100.0 if pre_close > 0 else 0.0


def _read_db5_snapshot() -> dict[str, Any]:
    """从 DB5 读取 snapshot:full（紧凑数组）。"""
    global _snap_cache
    now = time.monotonic()
    with _lock:
        if _snap_cache and now - _snap_cache[0] < _CACHE_TTL_SEC:
            return _snap_cache[1]

    raw = _get_redis_db5().get(_SNAPSHOT_KEY)
    if not raw:
        with _lock:
            if _snap_cache:
                return _snap_cache[1]
        return {"source": "redis_db5", "provider_ts": 0, "quotes": []}

    envelope = json.loads(raw)
    payload = envelope.get("v") if isinstance(envelope, dict) else None
    rows = (payload or {}).get("q") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {"source": "redis_db5", "provider_ts": 0, "quotes": []}

    quotes: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, list) or len(r) < 9:
            continue
        sym = str(r[0] or "").strip().upper()
        if not sym:
            continue
        try:
            price = float(r[1] or 0.0)
            pre_close = float(r[2] or 0.0)
            volume = int(float(r[6] or 0.0))
            amount = float(r[7] or 0.0)
            ts = int(float(r[8] or 0))
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        quotes.append(
            {
                "symbol": sym,
                "price": price,
                "pre_close": pre_close,
                "volume": volume,
                "amount": amount,
                "ts": ts,
            }
        )

    result = {
        "source": "redis_db5",
        "provider_ts": int((payload or {}).get("p") or 0),
        "quotes": quotes,
    }
    with _lock:
        _snap_cache = (time.monotonic(), result)
    return result


def _read_indices() -> list[dict[str, Any]]:
    """从同一 Redis 实例的 DB3 读取 6 大核心指数实时快照。"""
    global _idx_cache
    now = time.monotonic()
    with _lock:
        if _idx_cache and now - _idx_cache[0] < _INDEX_CACHE_TTL_SEC:
            return _idx_cache[1]

    try:
        client = _get_redis_db3()
        with client.pipeline(transaction=False) as pipe:
            for code, _name in _INDEX_META:
                pipe.hgetall(f"market:index:snapshot:{code}")
            results = pipe.execute()

        indices: list[dict[str, Any]] = []
        for (code, default_name), data in zip(_INDEX_META, results, strict=False):
            if not data:
                continue
            try:
                price = float(data.get("Now") or 0.0)
                pre_close = float(data.get("PreClose") or 0.0)
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            change = round(price - pre_close, 2) if pre_close > 0 else 0.0
            pct = round(_pct_of(price, pre_close), 2)
            amount_yuan = data.get("AmountYuan")
            if amount_yuan is not None and amount_yuan != "":
                turnover_yi = round(float(amount_yuan) / 1e8, 2)
            else:
                turnover_yi = round(float(data.get("Amount") or 0.0) / 1e4, 2)
            indices.append(
                {
                    "code": code,
                    "name": default_name,
                    "price": round(price, 2),
                    "change": change,
                    "pct": pct,
                    "turnover_yi": turnover_yi,
                }
            )
        with _lock:
            _idx_cache = (time.monotonic(), indices)
        return indices
    except Exception as exc:  # noqa: BLE001
        logger.warning("[market-live] read indices failed: %s", exc)
        with _lock:
            return _idx_cache[1] if _idx_cache else []


def get_live_industries() -> dict[str, Any]:
    """聚合 90 类同花顺二级行业实时热力与全市场概况。"""
    snap = _read_db5_snapshot()
    quotes: list[dict[str, Any]] = snap["quotes"]
    provider_ts = int(snap["provider_ts"] or 0)
    now_sec = int(time.time())

    if not quotes:
        return {
            "ok": False,
            "error": "DB5 行情快照为空（非交易时段缓存已过期或采集端未刷新）",
            "source": "redis_db5",
            "trade_ts": provider_ts,
            "updated_at": now_sec,
            "stale": True,
            "indices": _read_indices(),
            "market": {"stocks": 0, "up": 0, "down": 0, "flat": 0, "turnover_yi": 0.0},
            "industries": [],
        }

    latest_ts = max((q["ts"] for q in quotes if q["ts"] > 0), default=0)
    fresh = (
        [q for q in quotes if q["ts"] > 0 and latest_ts - q["ts"] <= _STALE_SEC]
        if latest_ts > 0
        else quotes
    )
    by_symbol = {q["symbol"]: q for q in fresh}
    names = _load_names()

    a_share_count = 0
    up = 0
    down = 0
    flat = 0
    turnover = 0.0
    for q in fresh:
        if not _is_ashare_symbol(q["symbol"]):
            continue
        a_share_count += 1
        p = _pct_of(q["price"], q["pre_close"])
        if p > 0.0001:
            up += 1
        elif p < -0.0001:
            down += 1
        else:
            flat += 1
        turnover += q["amount"]

    industries: list[dict[str, Any]] = []
    for sector in _load_constituents():
        symbols = sector.get("symbols") or []
        amount = 0.0
        weighted = 0.0
        s_up = 0
        s_down = 0
        s_flat = 0
        covered = 0
        leader: dict[str, Any] | None = None
        top_rows: list[dict[str, Any]] = []

        for sym in symbols:
            q = by_symbol.get(str(sym).upper())
            if not q:
                continue
            covered += 1
            p = _pct_of(q["price"], q["pre_close"])
            amt = q["amount"]
            amount += amt
            weighted += p * amt
            if p > 0.0001:
                s_up += 1
            elif p < -0.0001:
                s_down += 1
            else:
                s_flat += 1
            if amt > 0:
                top_rows.append({"symbol": q["symbol"], "pct": p, "amount": amt})
                if amt >= 1e7 and (leader is None or p > leader["pct"]):
                    leader = {"symbol": q["symbol"], "pct": p}

        if covered == 0:
            continue
        pct = weighted / amount if amount > 0 else 0.0
        top_rows.sort(key=lambda r: r["amount"], reverse=True)
        industries.append(
            {
                "code": sector["code"],
                "name": sector["name"],
                "members": int(sector.get("members") or len(symbols)),
                "covered": covered,
                "turnover_yi": round(amount / 1e8, 2),
                "pct": round(pct, 2),
                "up": s_up,
                "down": s_down,
                "flat": s_flat,
                "leader": (
                    {
                        "symbol": leader["symbol"],
                        "name": names.get(leader["symbol"]) or leader["symbol"],
                        "pct": round(leader["pct"], 2),
                    }
                    if leader
                    else None
                ),
                "top": [
                    {
                        "symbol": r["symbol"],
                        "name": names.get(r["symbol"]) or r["symbol"],
                        "pct": round(r["pct"], 2),
                        "amount_yi": round(r["amount"] / 1e8, 2),
                    }
                    for r in top_rows[:3]
                ],
            }
        )

    industries.sort(key=lambda x: x["turnover_yi"], reverse=True)

    return {
        "ok": True,
        "source": "redis_db5",
        "trade_ts": provider_ts or latest_ts,
        "updated_at": now_sec,
        "stale": (provider_ts > 0 and now_sec - provider_ts > _STALE_SEC),
        "indices": _read_indices(),
        "market": {
            "stocks": a_share_count,
            "up": up,
            "down": down,
            "flat": flat,
            "turnover_yi": round(turnover / 1e8, 2),
        },
        "industries": industries,
    }


def get_live_industry_detail(code: str) -> dict[str, Any] | None:
    """单行业成分股实时明细（按成交额降序）。"""
    target = str(code or "").strip()
    sector = next(
        (
            x
            for x in _load_constituents()
            if x.get("code") == target or x.get("index_code") == target
        ),
        None,
    )
    if sector is None:
        return None

    snap = _read_db5_snapshot()
    quotes: list[dict[str, Any]] = snap["quotes"]
    provider_ts = int(snap["provider_ts"] or 0)
    by_symbol = {q["symbol"]: q for q in quotes}
    names = _load_names()

    stocks: list[dict[str, Any]] = []
    for sym in sector.get("symbols") or []:
        q = by_symbol.get(str(sym).upper())
        if not q:
            continue
        stocks.append(
            {
                "symbol": q["symbol"],
                "name": names.get(q["symbol"]) or q["symbol"],
                "price": q["price"],
                "pct": round(_pct_of(q["price"], q["pre_close"]), 2),
                "amount_yi": round(q["amount"] / 1e8, 2),
                "volume": q["volume"],
            }
        )
    stocks.sort(key=lambda r: r["amount_yi"], reverse=True)
    now_sec = int(time.time())
    return {
        "ok": True,
        "source": "redis_db5",
        "trade_ts": provider_ts,
        "stale": (provider_ts > 0 and now_sec - provider_ts > _STALE_SEC),
        "code": sector["code"],
        "name": sector["name"],
        "members": int(sector.get("members") or len(sector.get("symbols") or [])),
        "stocks": stocks,
    }
