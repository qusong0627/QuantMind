"""TDX 桥·全市场快照循环（2026-11-30 实测方案）：每 10 秒一轮全 A pricevol → 标准键。

**为什么**（实测数据）：
- 热集轮转（tdx_hot_set_feed）592 只 × 0.18s/只 ≈ 95s 一圈，快照年龄期望 ~50s，
  风控时效门（max_age_s=5）下决策腿大量被拒，模拟撮合取价也常拿到几十秒前的价；
- QMT 全推（592 只 tick 级）会把 QMT 单线程主线程压到 92%（2026-11-30 实盘整链卡死），
  已关闭；行情不该再依赖 QMT；
- 桥端实测：get_stock_list 5,584 只 113ms、get_pricevol 全市场 ~3-5s、Redis 批量写
  600 只 17ms（全市场约 160ms）——**一轮 ~5s，10 秒周期可行**，覆盖是 QMT 全推的 9.4 倍，
  且不占任何交易通道。

**边界**：
* 只写价格量层（Now/PreClose/Volume/Zaf）到 ``market:snapshot`` / ``market:snapshot:tdx``
  与 ``market:series``；五档 bid/ask 由热集轮转维护——hset 是字段级更新，不会清掉已有盘口；
* 交易日+交易时段门（``is_trading_time``，含集合竞价；午休/收盘睡 ``OFF_HOURS_SLEEP``）；
* 桥 429 → 指数退避（30s→300s 封顶），不当作故障（与 hot_set 同口径）；
* 状态并入 ``hot_set_feed_status["full_market"]`` 子段（复用现有 status 面，不新增端点）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime

from backend.services.live_trading.services.tdx_hot_set_feed import (
    OFF_HOURS_SLEEP,
    _now_sh,
    hot_set_feed_status,
    is_trading_time,
)
from backend.services.live_trading.services.tdx_push_service import tdx_pusher
from backend.services.live_trading.services.tdx_quote_feed import (
    SERIES_MAX_POINTS,
    SERIES_TTL,
    SNAPSHOT_TTL,
    TZ,
    _series_key,
    _snapshot_key,
    _snapshot_source_key,
)
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.tdx_result import value_of as _value_of

logger = logging.getLogger(__name__)

INTERVAL_S = max(2.0, float(os.getenv("TDX_FULL_SNAPSHOT_INTERVAL_S", "10")))
UNIVERSE_REFRESH_S = max(
    300.0, float(os.getenv("TDX_FULL_SNAPSHOT_UNIVERSE_REFRESH_S", "3600"))
)
WRITE_CHUNK = max(100, int(os.getenv("TDX_FULL_SNAPSHOT_WRITE_CHUNK", "1000")))
BACKOFF_START_S = 30.0
BACKOFF_MAX_S = 300.0
ALL_A_MARKET_KEY = "5"


def _f(v: object) -> float | None:
    try:
        x = float(v)  # type: ignore[arg-type]
        return x if x == x else None  # 过滤 NaN
    except (TypeError, ValueError):
        return None


def map_pricevol_row(code: str, raw: dict, ts: int) -> tuple[str, dict] | None:
    """``get_pricevol`` 单行（LastClose/Now/Volume/Zaf）→ ``(前缀式, 快照字段)``。

    只写价格量层；``Now``/``LastClose`` 缺失或非正 → None（不写假数据）。
    """
    if not isinstance(raw, dict):
        return None
    now = _f(raw.get("Now"))
    pre = _f(raw.get("LastClose"))
    if now is None or pre is None or now <= 0 or pre <= 0:
        return None
    prefix = StockCodeUtil.to_prefix(str(code))
    if not prefix:
        return None
    snap: dict = {
        "Now": now,
        "PreClose": pre,
        "Volume": int(_f(raw.get("Volume")) or 0),
        "timestamp": ts,
    }
    zaf = _f(raw.get("Zaf"))
    if zaf is not None:
        snap["Zaf"] = zaf
    return prefix, snap


def series_payload(prefix: str, snap: dict) -> str:
    """``market:series`` 成员载荷——字段与 ``tdx_quote_feed._write_snapshot`` 同构。"""
    ts = int(snap["timestamp"])
    return json.dumps(
        {
            "symbol": prefix,
            "normalized_symbol": prefix,
            "timestamp": ts,
            "datetime": datetime.fromtimestamp(ts, tz=TZ).astimezone().isoformat(),
            "price": snap["Now"],
            "open": None,
            "high": None,
            "low": None,
            "volume": snap.get("Volume"),
            "amount": None,
            "is_stale": False,
            "source": "tdx_bridge",
        },
        ensure_ascii=False,
    )


def write_batch(pairs: list[tuple[str, dict]], ts: int) -> int:
    """批量写标准键（分块 pipeline）；返回写入对数；异常上抛由调用方计数。"""
    from backend.services.live_trading.routers.real_trading_utils import (
        _get_stream_series_redis_client,
    )

    client, _, _ = _get_stream_series_redis_client()
    if client is None:
        raise RuntimeError("stream series Redis 不可用")
    written = 0
    for i in range(0, len(pairs), WRITE_CHUNK):
        chunk = pairs[i : i + WRITE_CHUNK]
        pipe = client.pipeline(transaction=False)
        for prefix, snap in chunk:
            mapping = {**snap, "source": "tdx_bridge"}
            pipe.hset(_snapshot_key(prefix), mapping=mapping)
            pipe.expire(_snapshot_key(prefix), SNAPSHOT_TTL)
            pipe.hset(_snapshot_source_key(prefix), mapping=mapping)
            pipe.expire(_snapshot_source_key(prefix), SNAPSHOT_TTL)
            pipe.zadd(_series_key(prefix), {series_payload(prefix, snap): ts})
            pipe.zremrangebyrank(_series_key(prefix), 0, -(SERIES_MAX_POINTS + 1))
            pipe.expire(_series_key(prefix), SERIES_TTL)
        pipe.execute()
        written += len(chunk)
    return written


def _status() -> dict:
    seg = hot_set_feed_status.get("full_market")
    if not isinstance(seg, dict):
        seg = {
            "enabled": False,
            "interval_s": INTERVAL_S,
            "universe": 0,
            "rounds": 0,
            "last_rows": 0,
            "written": 0,
            "last_round_s": None,
            "last_at": None,
            "last_error": None,
            "backoff_s": 0.0,
            "rate_limited": False,
        }
        hot_set_feed_status["full_market"] = seg
    return seg


async def run_tdx_full_market_feed_task() -> None:
    """常驻循环：交易日时段内每 ``INTERVAL_S`` 一轮全市场快照。"""
    if str(os.getenv("TDX_FULL_SNAPSHOT_ENABLED", "true")).strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        logger.info("[TdxFullSnapshot] disabled (TDX_FULL_SNAPSHOT_ENABLED=false)")
        return
    seg = _status()
    seg["enabled"] = True
    logger.info("[TdxFullSnapshot] 全市场快照循环启动 interval=%ss", INTERVAL_S)

    codes: list[str] = []
    universe_ts = 0.0
    backoff = 0.0
    while True:
        try:
            if not is_trading_time():
                seg["last_error"] = "off_hours"
                await asyncio.sleep(OFF_HOURS_SLEEP)
                continue
            now = time.monotonic()
            if not codes or now - universe_ts > UNIVERSE_REFRESH_S:
                res = await tdx_pusher.tdx_call(
                    "get_stock_list",
                    {"market": ALL_A_MARKET_KEY, "list_type": 1},
                )
                rows = _value_of(res)
                if not isinstance(rows, list):
                    rows = []
                codes = [
                    str(r.get("Code"))
                    for r in rows
                    if isinstance(r, dict) and r.get("Code")
                ]
                universe_ts = time.monotonic()
                seg["universe"] = len(codes)
                if not codes:
                    seg["last_error"] = "empty_universe"
                    logger.warning(
                        "[TdxFullSnapshot] 股票列表为空（response keys=%s）",
                        list(res)[:6] if isinstance(res, dict) else type(res).__name__,
                    )
                    await asyncio.sleep(INTERVAL_S)
                    continue

            t0 = time.monotonic()
            res = await tdx_pusher.tdx_call("get_pricevol", {"stock_list": codes})
            vals = _value_of(res)
            if not isinstance(vals, dict):
                vals = {}
            ts = int(time.time())
            pairs: list[tuple[str, dict]] = []
            for code, raw in vals.items():
                row = map_pricevol_row(code, raw, ts)
                if row is not None:
                    pairs.append(row)
            written = await asyncio.to_thread(write_batch, pairs, ts)
            elapsed = time.monotonic() - t0
            seg.update(
                {
                    "rounds": int(seg.get("rounds") or 0) + 1,
                    "last_rows": len(pairs),
                    "written": int(seg.get("written") or 0) + written,
                    "last_round_s": round(elapsed, 2),
                    "last_at": _now_sh().isoformat(timespec="seconds"),
                    "last_error": None,
                    "backoff_s": 0.0,
                    "rate_limited": False,
                }
            )
            backoff = 0.0
            await asyncio.sleep(max(1.0, INTERVAL_S - elapsed))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 常驻任务不因单轮失败退出
            msg = str(exc)
            seg["last_error"] = msg[:200]
            if "RATE_LIMITED" in msg:
                seg["rate_limited"] = True
            backoff = min(
                BACKOFF_MAX_S,
                max(BACKOFF_START_S, backoff * 2 if backoff else BACKOFF_START_S),
            )
            seg["backoff_s"] = round(backoff, 1)
            logger.warning(
                "[TdxFullSnapshot] 轮失败（退避 %.0fs）: %s", backoff, msg[:200]
            )
            await asyncio.sleep(backoff)
