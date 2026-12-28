"""盘中实时市场快照（供决策中心手动评估使用）。

行情 Redis（quantmindai.cn db3，fuyao 源）每秒推送 ``market:snapshot:{symbol}``
全市场快照，包含 A 股，但没有指数本身。本模块：

- 用全市场快照实时统计市场宽度（上涨/下跌/涨跌停/炸板率/成交额）；
- 用腾讯财经指数实时行情（qt.gtimg.cn，与首页 A 股概览同源）取指数盘中
  点位与成交额（沪深300、中证500 等），不再用跟踪 ETF 代理合成，也不另接
  第二套外部指数源。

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

# 指数实时行情：腾讯财经（与首页 A 股概览同源）
_TENCENT_INDEX_URL = "https://qt.gtimg.cn/q={code}"
_TENCENT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://finance.qq.com/",
}
_INDEX_CACHE_TTL_SEC = 5.0
_INDEX_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}

_CACHE_TTL_SEC = 8.0
# 行情 Redis 不可达后的短暂冷却：期间直接回退日线口径，避免每个请求都重试超时。
_FAIL_COOLDOWN_SEC = 15.0
# 单次拉取全市场快照的总时限，超时即判定失败并进入冷却。
_PIPELINE_TIMEOUT_SEC = 12.0
_CACHE: dict[str, Any] = {"ts": 0.0, "rows": None, "quote_ts": 0.0, "fail_ts": 0.0}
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
    """独立行情 Redis 连接：连接超时收紧到 1.5s，读超时 10s；整批拉取另设 12s 总限时。"""
    import redis.asyncio as aioredis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff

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
        socket_connect_timeout=1.5,
        socket_timeout=10,
        retry=Retry(NoBackoff(), 0),
    )


async def _load_rows(max_age_sec: int) -> tuple[list[tuple[str, float, float, float, float, int]], int] | None:
    """扫描全市场快照并解析为 (symbol, now, pre_close, high, amount_yuan, ts)。"""
    now_ts = time.time()
    if now_ts - float(_CACHE.get("fail_ts") or 0.0) < _FAIL_COOLDOWN_SEC:
        return None, 0
    async with _LOCK:
        cached = _CACHE.get("rows")
        if cached is not None and now_ts - float(_CACHE.get("ts") or 0.0) < _CACHE_TTL_SEC:
            return cached, int(_CACHE.get("quote_ts") or 0)
        if now_ts - float(_CACHE.get("fail_ts") or 0.0) < _FAIL_COOLDOWN_SEC:
            return None, 0

        keys = await asyncio.to_thread(_snapshot_keys)
        if len(keys) < 1000:
            return None, 0
        client = await _new_client()
        try:
            pipe = client.pipeline(transaction=False)
            for key in keys:
                pipe.hgetall(key)
            rows_raw = await asyncio.wait_for(pipe.execute(), timeout=_PIPELINE_TIMEOUT_SEC)
        except Exception as exc:  # noqa: BLE001
            logger.warning("realtime snapshot pipeline failed: %s", exc)
            _CACHE["fail_ts"] = time.time()
            _CACHE["ts"] = 0.0
            _CACHE["rows"] = None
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
        _CACHE["fail_ts"] = 0.0
        return rows, max_ts


def _quote_day(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=_CN_TZ).strftime("%Y-%m-%d")


def _fmt_quote_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=_CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _tencent_index_code(symbol: str) -> str | None:
    """A 股指数代码 -> 腾讯行情代码（000300.SH -> sh000300）。"""
    m = _SYMBOL_RE.match(symbol)
    if not m:
        return None
    code, market = m.group(1), m.group(2)
    if market == "SH":
        return f"sh{code}"
    if market == "SZ":
        return f"sz{code}"
    return None


def _fetch_tencent_index(code: str) -> dict[str, Any] | None:
    """同步请求腾讯财经指数实时行情（在线程池中执行）。

    字段（~ 分隔）：1 名称 / 3 现价 / 4 昨收 / 5 今开 / 30 行情时间
    / 32 涨跌幅% / 33 最高 / 34 最低 / 37 成交额（万元）。
    """
    import requests

    resp = requests.get(
        _TENCENT_INDEX_URL.format(code=code),
        headers=_TENCENT_HEADERS,
        timeout=4,
    )
    resp.raise_for_status()
    text = resp.content.decode("gb18030", errors="ignore")
    m = re.search(r'v_' + re.escape(code) + r'="([^"]+)"', text)
    if not m:
        return None
    fields = m.group(1).split("~")
    if len(fields) <= 37:
        return None
    price = _f(fields[3])
    pre_close = _f(fields[4])
    stamp = str(fields[30] or "").strip()
    if price <= 0 or pre_close <= 0 or len(stamp) < 14 or not stamp[:14].isdigit():
        return None
    quote_ts = int(
        datetime.strptime(stamp[:14], "%Y%m%d%H%M%S").replace(tzinfo=_CN_TZ).timestamp()
    )
    return {
        "name": str(fields[1] or ""),
        "price": price,
        "pre_close": pre_close,
        "open": _f(fields[5]),
        "high": _f(fields[33]),
        "low": _f(fields[34]),
        "pct": price / pre_close - 1.0,
        "amount_wan": _f(fields[37]),
        "quote_ts": quote_ts,
    }


async def load_realtime_index(index_code: str) -> dict[str, Any] | None:
    """取指数本身的盘中实时行情（腾讯财经，与首页 A 股概览同源）。"""
    from backend.services.live_trading.services.trading_session import is_realtime_window

    if not is_realtime_window():
        return None
    symbol = str(index_code or "").strip().upper()
    code = _tencent_index_code(symbol)
    if not code:
        return None
    now_ts = time.time()
    cached = _INDEX_CACHE.get(symbol)
    if cached and now_ts - cached[0] < _INDEX_CACHE_TTL_SEC:
        raw = cached[1]
    else:
        try:
            raw = await asyncio.to_thread(_fetch_tencent_index, code)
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
        "open": float(raw.get("open") or 0.0),
        "high": float(raw.get("high") or 0.0),
        "low": float(raw.get("low") or 0.0),
        "pct": float(raw["pct"]),
        "amount_yi": round(float(raw.get("amount_wan") or 0.0) / 10000.0, 1),
        "as_of": as_of,
        "quote_ts": ts,
        "quote_time": _fmt_quote_time(ts),
        "source": "tencent_index",
    }


async def load_realtime_breadth(
    st_symbols: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """基于全市场实时快照统计盘中市场宽度。

    除涨跌家数 / 涨跌停 / 炸板率 / 成交额外，补充：
    - 涨跌幅分布（±2% / ±5% 分档家数）与涨跌中位数；
    - 成交额加权上涨占比（上涨股成交额 / 涨跌股总成交额）；
    - 大成交额股（成交额前 20%）上涨占比。
    同时输出与日线宽度快照同名的规范字段（advance / decline / limit_down /
    broken_ratio_pct 等），供环境档位的宽度降档规则直接使用。
    """
    from backend.services.live_trading.services.trading_session import is_realtime_window

    if not is_realtime_window():
        return None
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
    up_amount = 0.0
    down_amount = 0.0
    up_2pct = down_2pct = up_5pct = down_5pct = up_7pct = down_7pct = 0
    pcts: list[float] = []
    weighted: list[tuple[float, float]] = []
    for sym, now, pre, high, amount, _ts in rows:
        ok, code = _is_a_share(sym)
        if not ok:
            continue
        amount_total += amount
        pct_change = (now / pre - 1.0) * 100.0
        pcts.append(pct_change)
        weighted.append((amount, pct_change))
        if pct_change > 0:
            advance += 1
            up_amount += amount
            if pct_change >= 2.0:
                up_2pct += 1
            if pct_change >= 5.0:
                up_5pct += 1
            if pct_change >= 7.0:
                up_7pct += 1
        elif pct_change < 0:
            decline += 1
            down_amount += amount
            if pct_change <= -2.0:
                down_2pct += 1
            if pct_change <= -5.0:
                down_5pct += 1
            if pct_change <= -7.0:
                down_7pct += 1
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
    ordered = sorted(pcts)
    mid = len(ordered) // 2
    median_pct = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0
    traded = up_amount + down_amount
    amount_up_ratio = round(up_amount / traded * 100.0, 1) if traded > 0 else 0.0
    weighted.sort(key=lambda item: item[0], reverse=True)
    large_n = max(1, int(len(weighted) * 0.2))
    large = weighted[:large_n]
    large_up = sum(1 for _amt, pct in large if pct > 0)
    large_amount_up_ratio = round(large_up / len(large) * 100.0, 1) if large else 0.0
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
        "quote_ts": max_ts,
        "source": "redis_realtime",
        # 涨幅分布与中位数
        "median_change_pct": round(median_pct, 2),
        "up_2pct_count": up_2pct,
        "down_2pct_count": down_2pct,
        "up_5pct_count": up_5pct,
        "down_5pct_count": down_5pct,
        "up_7pct_count": up_7pct,
        "down_7pct_count": down_7pct,
        # 成交额加权广度（资金强度代理）
        "up_amount_yi": round(up_amount / 1e8, 1),
        "down_amount_yi": round(down_amount / 1e8, 1),
        "amount_up_ratio": amount_up_ratio,
        "large_amount_count": len(large),
        "large_amount_up_count": large_up,
        "large_amount_up_ratio": large_amount_up_ratio,
        # 与日线宽度快照同名的规范字段（供环境档位宽度规则直接消费）
        "advance": advance,
        "decline": decline,
        "flat": flat,
        "limit_up": limit_up,
        "limit_down": limit_down,
        "turnover_yi": round(amount_total / 1e8, 1),
        "broken_ratio_pct": broken_ratio,
        "profit_effect_pct": profit_effect,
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


def _trading_progress(quote_ts: int) -> float:
    """A 股连续竞价已用时间占全天 240 分钟的比例（集合竞价不计）。"""
    dt = datetime.fromtimestamp(int(quote_ts), tz=_CN_TZ)
    minutes = dt.hour * 60 + dt.minute + dt.second / 60.0
    if minutes <= 570:  # 9:30 前
        elapsed = 0.0
    elif minutes <= 690:  # 上午
        elapsed = minutes - 570.0
    elif minutes < 780:  # 午休
        elapsed = 120.0
    elif minutes <= 900:  # 下午
        elapsed = 120.0 + (minutes - 780.0)
    else:
        elapsed = 240.0
    return max(0.0, min(1.0, elapsed / 240.0))


def attach_turnover_ratio(
    breadth: dict[str, Any] | None,
    prev_breadth: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """按时间进度把盘中累计成交额换算为预估全天量能，对比上一交易日全天成交额。"""
    if not breadth:
        return breadth
    out = dict(breadth)
    prev_date = str((prev_breadth or {}).get("trade_date") or "")[:10]
    prev_yi = _f((prev_breadth or {}).get("turnover_yi"))
    if prev_yi <= 0:
        prev_yi = _f((prev_breadth or {}).get("total_turnover_yi"))
    cur_date = str(out.get("trade_date") or "")[:10]
    ts = int(_f(out.get("quote_ts")))
    if prev_yi <= 0 or not prev_date or prev_date >= cur_date or ts <= 0:
        return out
    progress = _trading_progress(ts)
    out["prev_trade_date"] = prev_date
    out["prev_turnover_yi"] = round(prev_yi, 1)
    out["turnover_progress_pct"] = round(progress * 100.0, 1)
    if progress < 0.08:  # 开盘前 20 分钟不预估，避免失真
        return out
    projected = _f(out.get("turnover_yi")) / progress
    out["projected_turnover_yi"] = round(projected, 1)
    out["turnover_ratio"] = round(projected / prev_yi, 2)
    return out
