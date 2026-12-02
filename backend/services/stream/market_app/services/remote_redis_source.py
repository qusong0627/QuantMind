"""
远程 Redis 行情快照数据源
读取外部推送到 Redis 的全市场快照数据

优先 Key 格式: market:snapshot:{symbol}  (e.g. market:snapshot:sh600000)
兼容 Key 格式: stock:{code}.{market}      (e.g. stock:600000.SH)
字段:          Now, Open, High, Low, PreClose/Close, Volume, Amount, timestamp

单位口径:      上游（桥/席位）price=元、Volume=手、Amount=万元（A 股）；
               本适配器对外统一为 price=元、volume=手、amount=元。
"""

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as aioredis

from .data_source import DataSourceAdapter
from backend.shared.freshness import FRESH, STALE, UNAVAILABLE, quote_policy
from backend.shared.stock_utils import StockCodeUtil

logger = logging.getLogger(__name__)


def _is_cn_prefix(symbol: str) -> bool:
    """A 股前缀码（SH/SZ/BJ + 6 位），用于单位换算与快照键构造。"""
    s = str(symbol or "").upper().strip()
    return len(s) == 8 and s[:2] in ("SH", "SZ", "BJ") and s[2:].isdigit()


class RemoteRedisDataSource(DataSourceAdapter):
    """
    第三方行情快照 Redis 数据源 (OSS Edition)
    端点解析唯一源 = backend/shared/remote_quote_config.resolve_remote_quote_redis
    （env > 项目根 .env > 内置公共免费行情服；REMOTE_QUOTE_DISABLED=true 停用后
    回落部署内 Redis）
    """

    def __init__(self):
        # T4-4（审计 H14）：此前本类裸读 REMOTE_QUOTE_* env——docker-compose 的重复
        # env 块把值覆盖成空串后静默回落本机 Redis，而快照写侧（席位/桥）全部落远端，
        # 形成读写分裂：本读路径永远查空、WS 实质只吃 QuantDB 日线兜底。现与写侧同源。
        from backend.shared.remote_quote_config import resolve_remote_quote_redis

        resolved = resolve_remote_quote_redis()
        if resolved is not None:
            self._host, self._port, self._password, self._db = resolved
        else:
            # 仅显式停用远端时回落部署内 Redis（本地日线兜底场）
            self._host = (os.getenv("REDIS_HOST") or "redis").strip()
            self._port = int(os.getenv("REDIS_PORT") or "6379")
            self._password = (os.getenv("REDIS_PASSWORD") or "").strip() or None
            self._db = int(os.getenv("REDIS_DB_MARKET") or "3")
        self._client: aioredis.Redis | None = None

    def _get_client(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.Redis(
                host=self._host,
                port=self._port,
                password=self._password,
                db=self._db,
                decode_responses=True,
                socket_connect_timeout=3,
                socket_timeout=5,
            )
        return self._client

    def _normalize_symbol(self, symbol: str) -> str:
        """
        统一转换为 Prefix 格式 (SH600000)
        遵循 AGENTS.md 强制规范
        """
        return StockCodeUtil.to_prefix(symbol)

    def _to_snapshot_symbol(self, normalized_symbol: str) -> str:
        """
        将标准化代码转换为规范中的 symbol（小写市场前缀）
        600000.SH -> sh600000
        """
        parts = normalized_symbol.split(".")
        if len(parts) != 2:
            return normalized_symbol.lower()
        code, market = parts[0], parts[1].upper()
        prefix = "sh" if market == "SH" else ("sz" if market == "SZ" else "bj")
        return f"{prefix}{code}"

    async def fetch_quote(self, symbol: str) -> dict[str, Any] | None:
        """从远程 Redis 读取单只行情快照"""
        quotes = await self.fetch_quotes([symbol])
        return quotes[0] if quotes else None

    async def fetch_quotes(self, symbols: list[str]) -> list[dict[str, Any]]:
        """
        批量从远程 Redis 读取行情快照
        支持高性能的 Pipeline 批量查询
        """
        if not symbols:
            return []

        client = self._get_client()
        normalized_map = {self._normalize_symbol(s): s for s in symbols}

        # 批量构建查询 Key 列表 (全路径组合，增加容错性)
        # A 股 normalized symbol 产生 3 个 candidate snapshot keys:
        # 1. market:snapshot:sh600000 (规范小写前缀)
        # 2. market:snapshot:SH600000 (规范大写前缀)
        # 3. stock:600000.SH (Legacy 后缀格式)
        # 港股/美股只有原样键（前缀归一不适用；避免拆出 aaPL 这类脏键，
        # 也防止把未归一代码拆成 stock:PL.AA 之类无效候选）。

        pipeline_keys: list[str] = []
        keys_by_symbol: list[list[str]] = []
        for n in normalized_map.keys():
            if _is_cn_prefix(n):
                prefix = n[:2].lower()  # sh
                code = n[2:]  # 600000
                legacy = f"{code}.{n[:2].upper()}"  # 600000.SH
                ks = [
                    f"market:snapshot:{prefix}{code}",
                    f"market:snapshot:{n}",
                    f"stock:{legacy}",
                ]
            else:
                ks = [f"market:snapshot:{n}"]
            keys_by_symbol.append(ks)
            pipeline_keys.extend(ks)

        try:
            async with client.pipeline(transaction=False) as pipe:
                for key in pipeline_keys:
                    pipe.hgetall(key)
                results = await pipe.execute()
        except Exception as e:
            logger.error(f"[RemoteRedis] 批量读取失败: {e}")
            return []

        final_quotes = []
        now_ts = time.time()

        start_idx = 0
        for (normalized, original_symbol), keys in zip(normalized_map.items(),
                                                       keys_by_symbol):
            # 每个 symbol 对应 len(keys) 个结果，取第一个非空的
            data = None
            for offset in range(len(keys)):
                candidate = results[start_idx + offset]
                if candidate:
                    data = candidate
                    break
            start_idx += len(keys)

            if not data:
                continue

            def _f(field: str, snapshot=data) -> float | None:
                v = snapshot.get(field)
                try:
                    return float(v) if v is not None else None
                except (TypeError, ValueError):
                    return None

            # 新鲜度规则（T-P6-05 唯一谓词）：fresh/stale 可用（stale 告警），
            # unavailable（>stale 窗口 / 未来戳 / ts 缺失）跳过（触发上层安全保护）
            ts_raw = int(data.get("timestamp", 0) or 0)
            level = quote_policy().classify_ts(ts_raw, now_ts)
            age = (now_ts - ts_raw) if ts_raw > 0 else None
            is_stale = level != FRESH

            if level == STALE:
                logger.warning(
                    f"[RemoteRedis] 数据陈旧: {normalized} (age: {int(age or 0)}s)"
                )
            if level == UNAVAILABLE:
                logger.warning(
                    f"[RemoteRedis] 数据不可用: {normalized} (age: {age if age is None else int(age)}s)"
                )
                continue

            now_price = _f("Now")
            open_price = _f("Open")
            pre_close = _f("PreClose") or _f("Close")
            # 规范 required: Now/PreClose/Open/timestamp，缺失视为不可用
            if (
                now_price is None
                or open_price is None
                or pre_close is None
                or ts_raw <= 0
            ):
                logger.warning(f"[RemoteRedis] 快照字段缺失: {normalized}")
                continue

            # 上游快照 Amount=万元（A 股，与 market:series 一致）；协议对外 amount=元。
            amount = _f("Amount")
            if amount is not None and _is_cn_prefix(normalized):
                amount = round(amount * 10000.0, 2)

            final_quotes.append(
                {
                    "symbol": original_symbol,
                    "timestamp": datetime.fromtimestamp(ts_raw, tz=timezone.utc),
                    "current_price": now_price,
                    "open_price": open_price,
                    "high_price": _f("High"),
                    "low_price": _f("Low"),
                    "close_price": pre_close,
                    "volume": int(_f("Volume") or 0),
                    "amount": amount,
                    "is_stale": is_stale,
                    # T4-4：透传快照自带的 source（席位写侧写入：tdx_bridge/qmt_big/...），
                    # 缺省 remote_redis——WS 推送载荷与 quotes 表落库都吃这个标注
                    "data_source": data.get("source") or "remote_redis",
                }
            )

        return final_quotes

    async def fetch_kline(
        self,
        symbol: str,
        interval: str,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """远程 Redis 快照不包含 K 线历史，返回空列表"""
        logger.debug(f"[RemoteRedis] 不支持 K 线数据: {symbol}")
        return []

    async def fetch_series(
        self, symbol: str, seconds: int = 3600
    ) -> list[dict[str, Any]]:
        """
        从 Redis ZSET 中拉取过去 X 秒的行情序列
        用于计算日内均线、RSI 等技术指标
        """
        client = self._get_client()
        normalized = self._normalize_symbol(symbol)
        series_key = f"market:series:{normalized}"

        now_ts = int(time.time())
        start_ts = now_ts - seconds

        try:
            # 获取时间窗口内的所有快照点
            raw_data = await client.zrange(series_key, start_ts, now_ts, byscore=True)

            results = []
            for item in raw_data:
                try:
                    d = json.loads(item)
                    results.append(d)
                except:
                    continue
            return results
        except Exception as e:
            logger.error(f"[RemoteRedis] 拉取时序数据失败 {symbol}: {e}")
            return []

    async def fetch_symbols(self, market: str | None = None) -> list[dict[str, Any]]:
        """扫描远程 Redis 返回全部股票代码列表（优先新规范 key）"""
        try:
            client = self._get_client()
            pattern = (
                f"market:snapshot:{market.lower()}*" if market else "market:snapshot:*"
            )
            keys: list[str] = []
            cursor = 0
            while True:
                cursor, batch = await client.scan(cursor, match=pattern, count=500)
                keys.extend(batch)
                if cursor == 0:
                    break

            # 兼容旧 key，避免迁移窗口丢标的
            if not keys:
                legacy_pattern = f"stock:*.{market.upper()}" if market else "stock:*"
                cursor = 0
                while True:
                    cursor, batch = await client.scan(
                        cursor, match=legacy_pattern, count=500
                    )
                    keys.extend(batch)
                    if cursor == 0:
                        break

            result = []
            for key in keys:
                if key.startswith("market:snapshot:"):
                    snap_symbol = key.removeprefix("market:snapshot:")
                    if len(snap_symbol) < 3:
                        continue
                    prefix = snap_symbol[:2].upper()
                    code = snap_symbol[2:]
                    mapped_market = (
                        "SH" if prefix == "SH" else ("SZ" if prefix == "SZ" else "BJ")
                    )
                    result.append(
                        {
                            "symbol": f"{code}.{mapped_market}",
                            "code": code,
                            "market": mapped_market,
                        }
                    )
                elif key.startswith("stock:"):
                    code_market = key.removeprefix("stock:")
                    parts = code_market.split(".")
                    if len(parts) == 2:
                        result.append(
                            {
                                "symbol": code_market,
                                "code": parts[0],
                                "market": parts[1],
                            }
                        )
            return result
        except Exception as e:
            logger.error(f"[RemoteRedis] fetch_symbols 失败: {e}")
            return []

    async def close(self) -> None:
        """关闭 Redis 连接"""
        if self._client:
            await self._client.aclose()
            self._client = None
