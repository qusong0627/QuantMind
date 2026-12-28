"""盘中实时市场快照（供决策中心手动评估使用）。

行情 Redis（quantmindai.cn db3，fuyao 源）每秒推送 ``market:snapshot:{symbol}``
全市场快照，包含 A 股，但没有指数本身。本模块：

- 用全市场快照实时统计市场宽度（上涨/下跌/涨跌停/炸板率/成交额）；
- 用东方财富 push2 指数实时行情直接取指数盘中点位（沪深300、中证500 等），
  不再用跟踪 ETF 代理合成。

数据只在行情新鲜（<= max_age_sec，默认 300s）且日期为当天时才返回，
否则返回 None，由调用方回退到日线收盘口径。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

logger = logging.getLogger(__name__)

_CN_TZ = timezone(timedelta(hours=8))
_SNAPSHOT_PREFIX = "market:snapshot:"
_SYMBOL_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$")

# 指数实时行情：东方财富 push2
_EM_INDEX_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
_EM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://quote.eastmoney.com/",
}
_INDEX_CACHE_TTL_SEC = 5.0
_INDEX_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}

_CACHE_TTL_SEC = 8.0
_CACHE: dict[str, Any] = {"ts": 0.0, "rows": None, "quote_ts": 0.0}
_LOCK = asyncio.Lock()
_UNIVERSE_KEYS: list[str] | None = None


def _snapshot_keys() -> list[str]:
    """按本地 A 股证券列表构造快照键（远端 Redis 禁用 KEYS 且 SCAN 极慢）。

    本地 instrument_detail 为全市场 A 股清单（约 5500 只）。
    """
    global _UNIVERSE_KEYS
    if _UNIVERSE_KEYS is not None:
        return _UNIVERSE_KEYS
    symbols: list[str] = []
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        df = QuantDBDataHub().fetch_stock_list()
        if df is not None and not df.empty:
            col = "symbol" if "symbol" in df.columns else ("Symbol" if "Symbol" in df.columns else "")
            if col:
                symbols = [str(x or "").strip().upper() for x in df[col].astype(str).tolist()]
    except Exception as exc:  # noqa: BLE001
        logger.warning("realtime snapshot universe load failed: %s", exc)
    keys: list[str] = []
    seen: set[str] = set()
    for sym in symbols:
        if not _SYMBOL_RE.match(sym) or sym in seen:
            continue
        seen.add(sym)
        keys.append(f"{_SNAPSHOT_PREFIX}{sym}")
    if len(keys) >= 1000:
        _UNIVERSE_KEYS = keys
    return keys


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _limit_pct(symbol: str, code: str, is_st: bool) -> float:
    if symbol.endswith(".BJ"):
        return 30.0
    if code.startswith(("300", "301", "688", "689")):
        return 20.0
    if is_st:
        return 5.0
    return 10.0


def _limit_price(pre_close: float, pct: float, up: bool) -> float:
    sign = Decimal(1) + Decimal(str(pct)) / Decimal(100) if up else Decimal(1) - Decimal(str(pct)) / Decimal(100)
    return float((Decimal(str(pre_close)) * sign).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _is_a_share(symbol: str) -> tuple[bool, str]:
    m = _SYMBOL_RE.match(symbol)
    if not m:
        return False, ""
    code, market = m.group(1), m.group(2)
    if market == "SH":
        return code.startswith("6"), code
    if market == "SZ":
        return code.startswith(("00", "30")), code
    return code.startswith(("4", "8", "9")), code


def _load_st_symbols() -> frozenset[str]:
    try:
        from backend.services.simulation.services.local_market_data import (
            get_local_market_data,
        )

        return frozenset(str(s).upper() for s in get_local_market_data(market="CN").st_symbols())
    except Exception as exc:  # noqa: BLE001
        logger.debug("realtime market ST list unavailable: %s", exc)
        return frozenset()


async def _new_client():
    """独立行情 Redis 连接：SCAN 全市场键耗时可能超过 5s，放宽读超时避免误超时。"""
    import redis.asyncio as aioredis

    from backend.shared.quote_redis_config import (
        remote_quote_redis_db,
        remote_quote_redis_host,
        remote_quote_redis_password,
        remote_quote_redis_port,
    )

    return aioredis.Redis(
        host=remote_quote_redis_host(),
        port=remote_quote_redis_port(),
        password=remote_quote_redis_password(),
        db=remote_quote_redis_db(),
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=25,
    )


async def _load_rows(max_age_sec: int) -> tuple[list[tuple[str, float, float, float, float, int]], int] | None:
    """扫描全市场快照并解析为 (symbol, now, pre_close, high, amount_yuan, ts)。"""
    now_ts = time.time()
    async with _LOCK:
        cached = _CACHE.get("rows")
        if cached is not None and now_ts - float(_CACHE.get("ts") or 0.0) < _CACHE_TTL_SEC:
            return cached, int(_CACHE.get("quote_ts") or 0)

        keys = await asyncio.to_thread(_snapshot_keys)
        if len(keys) < 1000:
            return None, 0
        client = await _new_client()
        try:
            pipe = client.pipeline(transaction=False)
            for key in keys:
                pipe.hgetall(key)
            rows_raw = await pipe.execute()
        except Exception as exc:  # noqa: BLE001
            logger.warning("realtime snapshot pipeline failed: %s", exc)
            return None, 0
        finally:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass

        rows: list[tuple[str, float, float, float, float, int]] = []
        max_ts = 0
        for data in rows_raw:
            if not data:
                continue
            if str(data.get("is_stale") or "0") == "1":
                continue
            try:
                ts = int(float(data.get("timestamp") or 0))
            except (TypeError, ValueError):
                continue
            if ts <= 0 or now_ts - ts > max_age_sec:
                continue
            sym = str(data.get("symbol") or "").upper()
            if not sym:
                continue
            now = _f(data.get("Now"))
            pre = _f(data.get("PreClose") or data.get("Close"))
            if now <= 0 or pre <= 0:
                continue
            high = _f(data.get("High"), now)
            amount_yuan = _f(data.get("AmountYuan"))
            if amount_yuan <= 0:
                # 兜底：上游 Amount 单位万元
                amount_yuan = _f(data.get("Amount")) * 10000.0
            rows.append((sym, now, pre, high, amount_yuan, ts))
            if ts > max_ts:
                max_ts = ts

        if len(rows) < 1000 or max_ts <= 0 or now_ts - max_ts > max_age_sec:
            return None, 0
        _CACHE["ts"] = now_ts
        _CACHE["rows"] = rows
        _CACHE["quote_ts"] = max_ts
        return rows, max_ts


def _quote_day(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=_CN_TZ).strftime("%Y-%m-%d")


def _fmt_quote_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=_CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _eastmoney_secid(symbol: str) -> str | None:
    """A 股指数代码 -> 东财 secid（沪市 1.xxxxxx，深市 0.xxxxxx）。"""
    m = _SYMBOL_RE.match(symbol)
    if not m:
        return None
    code, market = m.group(1), m.group(2)
    if market == "SH":
        return f"1.{code}"
    if market == "SZ":
        return f"0.{code}"
    return None


def _fetch_eastmoney_index(secid: str) -> dict[str, Any] | None:
    """同步请求东方财富指数实时行情（在线程池中执行）。"""
    import requests

    resp = requests.get(
        _EM_INDEX_URL,
        params={
            "secids": secid,
            "fields": "f2,f3,f4,f12,f13,f14,f18,f124",
            "fltt": "2",
            "invt": "2",
        },
        headers=_EM_HEADERS,
        timeout=4,
    )
    resp.raise_for_status()
    payload = resp.json() or {}
    diff = (payload.get("data") or {}).get("diff") or []
    if not isinstance(diff, list) or not diff:
        return None
    row = diff[0] or {}
    price = _f(row.get("f2"))
    pre_close = _f(row.get("f18"))
    ts = int(_f(row.get("f124")))
    if price <= 0 or pre_close <= 0 or ts <= 0:
        return None
    return {
        "price": price,
        "pre_close": pre_close,
        "pct": price / pre_close - 1.0,
        "quote_ts": ts,
        "name": str(row.get("f14") or ""),
        "code": str(row.get("f12") or ""),
    }


async def load_realtime_index(index_code: str) -> dict[str, Any] | None:
    """取指数本身的盘中实时行情（东方财富指数快照，非 ETF 代理）。"""
    symbol = str(index_code or "").strip().upper()
    secid = _eastmoney_secid(symbol)
    if not secid:
        return None
    now_ts = time.time()
    cached = _INDEX_CACHE.get(symbol)
    if cached and now_ts - cached[0] < _INDEX_CACHE_TTL_SEC:
        raw = cached[1]
    else:
        try:
            raw = await asyncio.to_thread(_fetch_eastmoney_index, secid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("realtime index fetch failed (%s): %s", symbol, exc)
            raw = None
        _INDEX_CACHE[symbol] = (now_ts, raw)
    if not raw:
        return None
    try:
        from backend.shared.quote_redis_config import sim_redis_quote_max_age_sec

        max_age_sec = int(sim_redis_quote_max_age_sec())
    except Exception:  # noqa: BLE001
        max_age_sec = 300
    ts = int(raw["quote_ts"])
    if now_ts - ts > max_age_sec or ts - now_ts > 120:
        return None
    today = datetime.now(tz=_CN_TZ).strftime("%Y-%m-%d")
    as_of = _quote_day(ts)
    if as_of != today:
        return None
    return {
        "index_code": symbol,
        "name": raw["name"],
        "price": float(raw["price"]),
        "pre_close": float(raw["pre_close"]),
        "pct": float(raw["pct"]),
        "as_of": as_of,
        "quote_ts": ts,
        "quote_time": _fmt_quote_time(ts),
        "source": "eastmoney_index",
    }


async def load_realtime_breadth(
    st_symbols: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """基于全市场实时快照统计盘中市场宽度。"""
    try:
        from backend.shared.quote_redis_config import sim_redis_quote_max_age_sec

        max_age_sec = int(sim_redis_quote_max_age_sec())
    except Exception:  # noqa: BLE001
        max_age_sec = 300
    loaded = await _load_rows(max_age_sec)
    if not loaded:
        return None
    rows, max_ts = loaded
    today = datetime.now(tz=_CN_TZ).strftime("%Y-%m-%d")
    if _quote_day(max_ts) != today:
        return None
    if st_symbols is None:
        st_symbols = await asyncio.to_thread(_load_st_symbols)

    advance = decline = flat = limit_up = limit_down = touched_up = broken = 0
    amount_total = 0.0
    for sym, now, pre, high, amount, _ts in rows:
        ok, code = _is_a_share(sym)
        if not ok:
            continue
        amount_total += amount
        pct_change = (now / pre - 1.0) * 100.0
        if pct_change > 0:
            advance += 1
        elif pct_change < 0:
            decline += 1
        else:
            flat += 1
        lim = _limit_pct(sym, code, False)
        if lim == 10.0 and sym in st_symbols and abs(pct_change) <= 5.2:
            # 主板 ST 5% 限幅；若实际涨跌已超过 5% 说明名单滞后（如摘帽/退市整理），按普通 10% 处理
            lim = 5.0
        up_price = _limit_price(pre, lim, True)
        down_price = _limit_price(pre, lim, False)
        at_up = now >= up_price - 0.005
        touched = at_up or high >= up_price - 0.005
        if at_up:
            limit_up += 1
        if now <= down_price + 0.005:
            limit_down += 1
        if touched:
            touched_up += 1
            if not at_up:
                broken += 1
    total = advance + decline + flat
    if total <= 0:
        return None
    profit_effect = round(advance / total * 100.0, 1)
    broken_ratio = round(broken / touched_up * 100.0, 1) if touched_up > 0 else 0.0
    return {
        "trade_date": today,
        "advance_count": advance,
        "decline_count": decline,
        "flat_count": flat,
        "limit_up_count": limit_up,
        "limit_down_count": limit_down,
        "total_turnover_yi": round(amount_total / 1e8, 1),
        "exploded_ratio": broken_ratio,
        "limit_up_broken_ratio": broken_ratio,
        "profit_effect": profit_effect,
        "profit_effect_score": profit_effect,
        "realtime": True,
        "quote_time": _fmt_quote_time(max_ts),
        "source": "redis_realtime",
    }


async def load_realtime_market(
    *,
    index_code: str,
    st_symbols: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """同时取盘中指数实时点位与实时宽度；任一缺失返回 None。"""
    index, breadth = await asyncio.gather(
        load_realtime_index(index_code),
        load_realtime_breadth(st_symbols),
    )
    if not index or not breadth:
        return None
    if index.get("as_of") != breadth.get("trade_date"):
        return None
    return {
        "as_of": index["as_of"],
        "quote_time": index["quote_time"],
        "index": index,
        "breadth": breadth,
    }
