from __future__ import annotations

import asyncio
import ast
import hashlib
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd
import redis as redis_lib
from fastapi import HTTPException
from sqlalchemy import text, and_, select, delete

try:
    import exchange_calendars as xcals
except ImportError:  # pragma: no cover - optional in local/unit test env
    xcals = None

from backend.services.trade_shared.redis_client import get_redis
from backend.services.trade_shared.trade_config import settings
from backend.shared.database_manager_v2 import get_session
from backend.shared.fundamental_aligner import fundamental_aligner
from backend.shared.strategy_storage import get_strategy_storage_service

from backend.services.trade_shared.portfolio.models import Portfolio
from backend.services.trade_shared.models.order import Order

from .manual_execution_log_stream import manual_execution_log_stream
from .manual_execution_persistence import manual_execution_persistence

logger = logging.getLogger(__name__)

_quote_redis = None
_SH_TZ = ZoneInfo("Asia/Shanghai")


def _get_quote_redis():
    global _quote_redis
    if _quote_redis is None:
        try:
            host = os.getenv("REDIS_HOST", "quantmind-redis")
            port = int(os.getenv("REDIS_PORT", "6379"))
            password = os.getenv("REDIS_PASSWORD", "")
            db = int(os.getenv("REDIS_DB_MARKET", "3"))
            _quote_redis = redis_lib.Redis(
                host=host,
                port=port,
                password=password,
                db=db,
                decode_responses=True,
                socket_timeout=2,
            )
            _quote_redis.ping()
            logger.info(f"[ManualExecution] 已连接行情 Redis: {host}:{port} db={db}")
        except Exception as e:
            logger.warning(f"[ManualExecution] 无法连接行情 Redis: {e}")
            _quote_redis = None
    return _quote_redis


def _snapshot_candidate_keys(symbol: str) -> list[str]:
    """快照兼容键候选列表（与 stream 服务 remote_redis_source 口径一致）。

    快照由第三方推送，历史存在多种键格式，按优先级全路径探测：
      0. market:snapshot:{后缀正典}（最高优，如 market:snapshot:600036.SH）
      1. market:snapshot:{小写前缀}（老规范，如 market:snapshot:sh600036）
      2. market:snapshot:{大写前缀}（大小写容错）
      3. stock:{code}.{MARKET}（Legacy 后缀式，如 stock:600036.SH）
    """
    from backend.shared.stock_utils import StockCodeUtil

    suffix = StockCodeUtil.to_suffix(str(symbol or "").strip().upper())
    prefix = StockCodeUtil.to_prefix(str(symbol or "").strip().upper())
    if not prefix and not suffix:
        return []
    market, code = StockCodeUtil.split_prefix(prefix or suffix)
    if not market:
        market, code = (prefix or suffix)[:2], (prefix or suffix)[2:]
    keys: list[str] = []
    if suffix:
        keys.append(f"market:snapshot:{suffix}")
    return keys + [
        f"market:snapshot:{prefix.lower()}",
        f"market:snapshot:{prefix}",
        f"stock:{code}.{market}",
    ]


_SNAPSHOT_PRICE_FIELDS = ("Now", "price", "PreClose", "Close")


def _snapshot_price_from_hash(data: dict | None) -> float | None:
    """从快照 Hash 中提取价格，兼容不同推送方的字段命名。"""
    if not data:
        return None
    for field in _SNAPSHOT_PRICE_FIELDS:
        raw = data.get(field)
        if raw is None:
            continue
        try:
            price = float(raw)
        except (TypeError, ValueError):
            continue
        if price > 0:
            return price
    return None


_ST_NAME_RE = re.compile(r"^(?:S?\*?ST)", re.IGNORECASE)


def _get_cn_st_symbols_sync() -> frozenset[str]:
    """本地 instrument_detail 权威 ST 名单（IsSTGP 标志 + 简称含 ST）。"""
    try:
        from backend.services.simulation.services.local_market_data import (
            get_local_market_data,
        )

        return get_local_market_data(market="CN").st_symbols()
    except Exception as exc:  # noqa: BLE001
        logger.warning("加载 ST 名单失败，回退名称判定: %s", exc)
        return frozenset()


def _is_st_stock(
    symbol: str,
    name: str,
    st_symbols: set[str] | frozenset[str] | None = None,
) -> bool:
    """ST/*ST/S*ST/SST/退市风险判定：简称文本 + 权威名单双路。"""
    nm = str(name or "").strip()
    if _ST_NAME_RE.match(nm) or "退" in nm:
        return True
    sym = str(symbol or "").strip().upper()
    if not sym or not st_symbols:
        return False
    if sym in st_symbols:
        return True
    code = sym.split(".")[0]
    return bool(code and code in st_symbols)


def _get_realtime_price(symbol: str) -> float | None:
    """读取第三方推送的行情快照价格（兼容多键格式）。

    快照由外部推送到行情 Redis（db3），键格式不唯一；用 pipeline 一次往返
    探测全部候选键（规范前缀式大小写 + Legacy 后缀式），命中即返回，
    全部未命中时回退 QuantDB 本地日线（模拟撮合同源），保证能算出手数。
    """
    try:
        r = _get_quote_redis()
        if r:
            keys = _snapshot_candidate_keys(symbol)
            if keys:
                pipe = r.pipeline(transaction=False)
                for key in keys:
                    pipe.hgetall(key)
                for data in pipe.execute():
                    price = _snapshot_price_from_hash(data)
                    if price:
                        return price
    except Exception as e:
        logger.debug(f"[ManualExecution] 获取 {symbol} 实时价格失败: {e}")
    # 实时快照缺失时回退 QuantDB 本地日线（模拟撮合同源），保证能算出手数
    return _get_quantdb_last_close(symbol)


def _get_quantdb_last_close(symbol: str) -> float | None:
    """从 QuantDB 本地日线读取最近交易日收盘价（与模拟撮合同源）。

    复用进程内共享的 LocalMarketData 实例：其内部按日缓存全市场日线与交易日，
    避免逐股新建实例重复扫描全市场 parquet（pred.parquet 回退场景下
    批量取价是预览耗时数十秒的主因）。
    """
    try:
        from backend.services.simulation.services.local_market_data import (
            get_local_market_data,
        )
        from backend.shared.stock_utils import StockCodeUtil

        suffix = StockCodeUtil.to_suffix(symbol)
        if not suffix:
            return None
        market_data = get_local_market_data()
        latest_date = market_data.latest_trade_date()
        if latest_date is None:
            return None
        bar = market_data.get_bar(suffix, latest_date)
        if bar is not None and bar.close > 0:
            return float(bar.close)
    except Exception as e:
        logger.debug(f"[ManualExecution] 读取 QuantDB 最近收盘价失败 {symbol}: {e}")
    return None


_TOPK_STYLE_STRATEGIES = {
    "topkdropout",
    "standard_topk",
    "alpha_cross_section",
    "momentum",
    "adaptive_drift",
    "deep_time_series",
    "stoploss",
    "stop_loss",
    "value_growth",
    "dynamic_position_topk",
    "dynamic_universe_topk",
    "dynamic_risk_topk",
    "aggressive_topk_strategy",
    "simple_topk",
    "volatilityweighted",
    "score_weighted",
    "weightstrategy",
}


@dataclass
class PreparedManualExecution:
    task_id: str
    tenant_id: str
    user_id: str
    strategy_id: str
    strategy_name: str
    run_id: str
    model_id: str
    prediction_trade_date: date
    trading_mode: str
    request_payload: dict[str, Any]
    run: dict[str, Any]
    strategy: dict[str, Any]


def _parse_iso_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, datetime):
        return value.date()
    text_value = str(value or "").strip()
    if not text_value:
        raise HTTPException(status_code=400, detail="prediction_trade_date 缺失")
    try:
        return date.fromisoformat(text_value[:10])
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"prediction_trade_date 非法: {exc}"
        ) from exc


def _normalize_trading_mode(value: Any) -> str:
    mode = str(getattr(value, "value", value) or "").strip().upper()
    if mode not in {"REAL", "SHADOW", "SIMULATION"}:
        raise HTTPException(status_code=400, detail=f"unsupported trading_mode: {mode}")
    return mode


def _resolve_pool_id_from_prepared(
    prepared: PreparedManualExecution,
) -> str | None:
    """从执行上下文里取全局股票池引用（P3）。

    优先级：`live_trade_config.pool_id`（策略上保存的持仓池配置）→
    `request_payload.pool_id`（本次请求显式指定）。
    两者都没有则返回 None（保持旧行为：不做池过滤）。
    """
    strategy = prepared.strategy if isinstance(prepared.strategy, dict) else {}
    cfg = strategy.get("live_trade_config")
    if isinstance(cfg, str) and cfg.strip():
        try:
            cfg = json.loads(cfg)
        except Exception:  # noqa: BLE001
            cfg = None
    if isinstance(cfg, dict):
        pool_ref = str(cfg.get("pool_id") or "").strip()
        if pool_ref:
            return pool_ref

    payload = prepared.request_payload if isinstance(prepared.request_payload, dict) else {}
    pool_ref = str(payload.get("pool_id") or "").strip()
    return pool_ref or None


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except Exception:
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except Exception:
        return default


def _normalize_to_broker_symbol(sym: str) -> str:
    from backend.shared.stock_utils import StockCodeUtil

    return StockCodeUtil.to_suffix(sym)


def _manual_task_agent_protect_price_ratio() -> float:
    ratio = _to_float(
        os.getenv("MANUAL_TASK_AGENT_PROTECT_PRICE_RATIO", "0.002"),
        0.002,
    )
    if ratio <= 0:
        return 0.002
    return min(ratio, 0.1)


def _manual_task_wait_next_account_timeout_seconds() -> int:
    timeout = _to_int(
        os.getenv("MANUAL_TASK_WAIT_NEXT_ACCOUNT_TIMEOUT_SECONDS", "120"),
        120,
    )
    if timeout <= 0:
        return 1
    return min(timeout, 900)


def _manual_task_account_poll_interval_seconds() -> float:
    poll = _to_float(
        os.getenv("MANUAL_TASK_ACCOUNT_POLL_INTERVAL_SECONDS", "3"),
        3.0,
    )
    if poll <= 0:
        return 3.0
    return min(max(poll, 1.0), 10.0)


def _manual_task_buy_cancel_timeout_seconds() -> int:
    timeout = _to_int(
        os.getenv("MANUAL_TASK_BUY_CANCEL_TIMEOUT_SECONDS", "300"),
        300,
    )
    if timeout <= 0:
        return 1
    return min(timeout, 1800)


def _parse_iso_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text_value = str(value or "").strip()
    if not text_value:
        return None
    if text_value.endswith("Z"):
        text_value = f"{text_value[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text_value)
    except Exception:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _order_status_text(value: Any) -> str:
    raw = getattr(value, "value", value)
    return str(raw or "").strip().lower()


def _should_request_cancel_for_buy_status(status_text: str) -> bool:
    return status_text in {"submitted", "partially_filled"}


def _rebuild_buy_orders_with_budget(
    *,
    buy_orders: list[dict[str, Any]],
    buy_budget: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], float]:
    """
    根据“卖出成交后可用资金”重算买单数量。
    返回: (可执行买单, 新增跳过项, 预估剩余现金)
    """
    normalized_rows: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []
    remaining_budget = max(0.0, _to_float(buy_budget, 0.0))

    for row in buy_orders:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        normalized_rows.append(dict(row, symbol=symbol))

    recalculated: list[dict[str, Any]] = []
    for row in normalized_rows:
        symbol = row["symbol"]
        reference_price = _to_float(
            row.get("reference_price") or row.get("price"),
            0.0,
        )
        if reference_price <= 0:
            reference_price = _to_float(_get_realtime_price(symbol), 0.0)
        if reference_price <= 0:
            skipped_items.append(
                {
                    "symbol": symbol,
                    "action": "BUY",
                    "reason": "卖后买阶段缺少实时价格，无法重算买入数量",
                    "source": "buy_signal",
                }
            )
            continue

        lot_size = _resolve_board_lot_size(symbol)
        # 以计划金额为上限：卖出回款到账后可用现金可能变多，但不得放大原计划买单，
        # 否则机器人/预案的目标金额约束会被"按剩余现金均分"覆盖（历史上曾把
        # 20% 目标仓位的一次买入放大到 96%）。资金不足时只按剩余现金向下缩量。
        planned_notional = _to_float(row.get("estimated_notional"), 0.0)
        if planned_notional <= 0:
            planned_qty = _to_int(row.get("quantity"), 0)
            planned_notional = round(planned_qty * reference_price, 2)
        allow = remaining_budget if planned_notional <= 0 else min(remaining_budget, planned_notional)
        quantity = _floor_board_lot(allow / reference_price, lot_size)
        while quantity > 0 and quantity * reference_price > allow + 0.01:
            quantity -= lot_size
        if quantity <= 0:
            skipped_items.append(
                {
                    "symbol": symbol,
                    "action": "BUY",
                    "reason": f"卖后买阶段可用资金不足以买入最小手数 {lot_size} 股",
                    "source": "buy_signal",
                }
            )
            continue

        estimated_notional = round(quantity * reference_price, 2)
        remaining_budget = max(0.0, remaining_budget - estimated_notional)

        updated = dict(row)
        updated["quantity"] = quantity
        updated["reference_price"] = reference_price
        updated["price"] = reference_price
        updated["estimated_notional"] = estimated_notional
        updated["reason"] = (
            f"{str(row.get('reason') or '').strip()}；账户快照资金重算"
        ).strip("；")
        recalculated.append(updated)

    return recalculated, skipped_items, remaining_budget


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _floor_board_lot(quantity: float, lot_size: int = 100) -> int:
    if quantity <= 0:
        return 0
    return int(quantity // lot_size) * lot_size


def _resolve_board_lot_size(symbol: str) -> int:
    from backend.services.simulation.services.market_rules import lot_size_for_symbol

    return max(1, int(lot_size_for_symbol(symbol)))


def _order_intent_key(order: dict[str, Any]) -> dict[str, Any]:
    """委托意图的稳定指纹：只取标的与方向，不含价格/数量/手数。"""
    return {
        "symbol": str(order.get("symbol") or "").strip().upper(),
        "side": str(order.get("side") or "").strip().upper(),
        "trade_action": str(order.get("trade_action") or "").strip().upper(),
        "position_side": str(order.get("position_side") or "long").strip().lower(),
        "order_type": str(order.get("order_type") or "").strip().upper(),
    }


def _build_preview_hash(payload: dict[str, Any]) -> str:
    # 只对"执行意图"部分做哈希：策略上下文 + 卖出/买入标的集合。
    # 故意排除 account_snapshot，避免账户快照时间戳在 preview→submit 的短暂间隔内
    # 因行情更新而变化，导致 submit 侧重算哈希不匹配从而误报 409。
    # 同时排除价格/数量/金额：实时行情跳动会让手数与金额微调，若纳入哈希，
    # 盘中刚评估完的预案在提交时几乎必然被判"已失效"；只有标的或方向变化
    # （真正的新预案）才应使哈希失效。
    stable = {
        "strategy_context": payload.get("strategy_context"),
        "sell_orders": [
            _order_intent_key(o) for o in (payload.get("sell_orders") or []) if isinstance(o, dict)
        ],
        "buy_orders": [
            _order_intent_key(o) for o in (payload.get("buy_orders") or []) if isinstance(o, dict)
        ],
    }
    return hashlib.sha256(_stable_json(stable).encode("utf-8")).hexdigest()


def _normalize_strategy_params(strategy: dict[str, Any] | None) -> dict[str, Any]:
    """参数表优先，缺失值从策略代码的静态配置补齐，与托管模拟盘一致。

    历史策略的 parameters 可能只有 topk，而 n_drop 写在 STRATEGY_CONFIG
    中。不能把这种缺失当成 n_drop=0（无限制调仓）。仅解析字面量，不执行代码。
    """
    if not isinstance(strategy, dict):
        return {}
    params = strategy.get("parameters")
    params = dict(params) if isinstance(params, dict) else {}
    code = strategy.get("code")
    if not isinstance(code, str) or not code.strip():
        return params
    try:
        tree = ast.parse(code)
        for node in tree.body:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not any(
                isinstance(target, ast.Name) and target.id == "STRATEGY_CONFIG"
                for target in targets
            ):
                continue
            config = ast.literal_eval(node.value)
            if not isinstance(config, dict):
                break
            kwargs = config.get("kwargs")
            code_params = dict(kwargs) if isinstance(kwargs, dict) else {}
            for key in ("topk", "n_drop", "n_drop_ratio"):
                if key in config and key not in code_params:
                    code_params[key] = config[key]
            return {**code_params, **params}
    except (SyntaxError, ValueError, TypeError):
        logger.warning("手动任务无法解析 STRATEGY_CONFIG，使用已保存参数")
    return params


def _resolve_n_drop(strategy_params: dict[str, Any], topk: int) -> int:
    """兼容按比例保存的调仓限制，比例优先级与回放一致。"""
    if strategy_params.get("n_drop") in (0, "0"):
        return 0
    ratio = _to_float(strategy_params.get("n_drop_ratio"), 0.0)
    if ratio > 0:
        return max(1, round(topk * ratio))
    return max(0, _to_int(strategy_params.get("n_drop"), 0))


def _extract_fundamental_constraints(strategy_params: dict[str, Any]) -> dict[str, Any]:
    constraints: dict[str, Any] = {}
    for key, value in (strategy_params or {}).items():
        if isinstance(key, str) and key.startswith("f_"):
            constraints[key[2:]] = value
    return constraints


def _apply_fundamental_constraints_to_signal_rows(
    rows: list[dict[str, Any]],
    *,
    strategy_params: dict[str, Any],
    trade_date: date | None,
) -> tuple[list[dict[str, Any]], int]:
    if not rows or trade_date is None:
        return rows, 0

    constraints = _extract_fundamental_constraints(strategy_params)
    if not constraints:
        return rows, 0

    explicit_sell_rows: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        side = str(row.get("signal_side") or "").strip().lower()
        if side == "sell":
            explicit_sell_rows.append(dict(row))
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        normalized = dict(row)
        normalized["symbol"] = symbol
        candidates.append(normalized)

    if not candidates:
        return explicit_sell_rows, 0

    input_symbols = [str(row["symbol"]) for row in candidates]
    filtered_symbols = set(
        fundamental_aligner.filter_instruments(
            trade_date, input_symbols, constraints=constraints
        )
    )
    filtered_rows = [row for row in candidates if row["symbol"] in filtered_symbols]
    dropped_count = len(candidates) - len(filtered_rows)
    return explicit_sell_rows + filtered_rows, max(0, dropped_count)


def _normalize_positions(raw_positions: Any) -> dict[str, dict[str, Any]]:
    if isinstance(raw_positions, dict):
        iterable = []
        for key, value in raw_positions.items():
            item = dict(value or {}) if isinstance(value, dict) else {}
            item.setdefault("symbol", key)
            iterable.append(item)
    elif isinstance(raw_positions, list):
        iterable = [
            dict(item or {}) for item in raw_positions if isinstance(item, dict)
        ]
    else:
        iterable = []

    positions: dict[str, dict[str, Any]] = {}
    for item in iterable:
        symbol = (
            str(item.get("symbol") or item.get("stock_code") or item.get("code") or "")
            .strip()
            .upper()
        )
        if not symbol:
            continue
        total_volume = _to_int(item.get("volume") or item.get("quantity"), 0)
        raw_available = item.get("available_volume")
        if raw_available is None:
            raw_available = item.get("available_quantity")
        available_volume = _to_int(raw_available, total_volume)
        last_price = _to_float(
            item.get("last_price") or item.get("current_price") or item.get("price"),
            0.0,
        )
        market_value = _to_float(
            item.get("market_value"),
            last_price * total_volume if last_price > 0 else 0.0,
        )
        cost_price = _to_float(
            item.get("cost_price") or item.get("avg_cost") or item.get("avg_price"), 0.0
        )
        positions[symbol] = {
            "symbol": symbol,
            "name": str(item.get("symbol_name") or item.get("name") or "").strip(),
            "volume": total_volume,
            "available_volume": max(0, available_volume),
            "last_price": last_price,
            "cost_price": cost_price,
            "market_value": market_value,
        }
    return positions


def _filter_signal_rows(
    rows: list[dict[str, Any]],
    strategy_params: dict[str, Any],
    current_positions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    sorted_rows = sorted(
        [dict(row or {}) for row in rows if isinstance(row, dict)],
        key=lambda item: (
            -_to_float(item.get("fusion_score"), float("-inf")),
            str(item.get("symbol") or ""),
        ),
    )
    strategy_type = str(strategy_params.get("strategy_type") or "").strip().lower()
    topk = max(1, _to_int(strategy_params.get("topk"), 50))
    n_drop = _resolve_n_drop(strategy_params, topk)
    current_symbols = set(current_positions.keys())

    explicit_buys = [
        row
        for row in sorted_rows
        if str(row.get("signal_side") or "").strip().lower() == "buy"
    ]
    explicit_sells = [
        row
        for row in sorted_rows
        if str(row.get("signal_side") or "").strip().lower() == "sell"
    ]

    score_lookup = {
        str(row.get("symbol") or "").strip().upper(): _to_float(
            row.get("fusion_score"), -999999.0
        )
        for row in sorted_rows
    }
    inferred = False
    buy_candidates: list[dict[str, Any]]
    sell_candidates: list[dict[str, Any]] = []
    target_rows: list[dict[str, Any]] = []

    if explicit_buys or explicit_sells:
        buy_candidates = explicit_buys[:topk]
        # 目标持仓范围：显式买入信号前 topk，持仓中属于该范围的个股可加仓到等权目标
        target_rows = list(buy_candidates)
        sell_candidates = explicit_sells
        if strategy_type in _TOPK_STYLE_STRATEGIES and n_drop > 0:
            sell_candidates = sorted(
                explicit_sells,
                key=lambda row: (
                    _to_float(row.get("fusion_score"), float("-inf")),
                    str(row.get("symbol") or ""),
                ),
            )[:n_drop]
        if (
            not explicit_sells
            and strategy_type in _TOPK_STYLE_STRATEGIES
            and buy_candidates
        ):
            target_symbols = {
                str(row.get("symbol") or "").strip().upper() for row in buy_candidates
            }
            inferred_sell_symbols = sorted(
                [symbol for symbol in current_symbols if symbol not in target_symbols],
                key=lambda symbol: (score_lookup.get(symbol, -999999.0), symbol),
            )
            if n_drop > 0:
                inferred_sell_symbols = inferred_sell_symbols[:n_drop]
            sell_candidates = [
                {
                    "symbol": symbol,
                    "signal_side": "sell",
                    "reason": "不在当前策略目标持仓",
                }
                for symbol in inferred_sell_symbols
            ]
        if strategy_type in _TOPK_STYLE_STRATEGIES and current_symbols and n_drop > 0:
            buy_candidates = [
                row
                for row in buy_candidates
                if str(row.get("symbol") or "").strip().upper() not in current_symbols
            ][: len(sell_candidates)]
    else:
        inferred = True
        ranked = sorted_rows[:topk]
        target_rows = list(ranked)
        target_symbols = {
            str(row.get("symbol") or "").strip().upper() for row in ranked
        }
        inferred_sell_symbols = sorted(
            [symbol for symbol in current_symbols if symbol not in target_symbols],
            key=lambda symbol: (score_lookup.get(symbol, -999999.0), symbol),
        )
        if n_drop > 0:
            inferred_sell_symbols = inferred_sell_symbols[:n_drop]
        sell_candidates = [
            {
                "symbol": symbol,
                "signal_side": "sell",
                "reason": "TopK 调仓卖出非目标持仓",
            }
            for symbol in inferred_sell_symbols
        ]
        buy_pool = [
            row
            for row in ranked
            if str(row.get("symbol") or "").strip().upper() not in current_symbols
        ]
        if current_symbols and n_drop > 0:
            buy_pool = buy_pool[: len(sell_candidates)]
        buy_candidates = buy_pool

    return {
        "strategy_type": strategy_type,
        "topk": topk,
        "n_drop": n_drop,
        "rows": sorted_rows,
        "buy_candidates": buy_candidates,
        "sell_candidates": sell_candidates,
        "target_symbols": [
            str(row.get("symbol") or "").strip().upper() for row in target_rows
        ],
        "inferred": inferred,
    }


def _build_execution_plan_from_signals(
    *,
    signal_rows: list[dict[str, Any]],
    strategy_params: dict[str, Any],
    account_snapshot: dict[str, Any],
    trade_date: date | None = None,
    exclude_st: bool = False,
    st_symbols: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    filtered_rows, fundamental_dropped = _apply_fundamental_constraints_to_signal_rows(
        signal_rows,
        strategy_params=strategy_params,
        trade_date=trade_date,
    )
    # 统一 symbol 为 suffix 格式（600036.SH），保证持仓匹配/价格查询/下单一致
    from backend.shared.stock_utils import StockCodeUtil

    for row in filtered_rows:
        sym = str(row.get("symbol") or "").strip()
        if sym:
            row["symbol"] = StockCodeUtil.to_suffix(sym)
    st_filtered_count = 0
    if exclude_st:
        # 剔除 ST 在候选池入口完成，让后续名次顺延补位（而不是买单生成后再拦截）。
        # 被剔除的 ST 股不再写入 skipped_items / 策略候选列表，避免全市场 ST 刷屏；
        # 仅在摘要里保留剔除数量供审计。
        kept_rows: list[dict[str, Any]] = []
        for row in filtered_rows:
            side = str(row.get("signal_side") or "").strip().lower()
            if side == "sell":
                kept_rows.append(row)
                continue
            symbol = str(row.get("symbol") or "").strip().upper()
            name = str(row.get("name") or row.get("symbol_name") or "").strip()
            if _is_st_stock(symbol, name, st_symbols):
                st_filtered_count += 1
                continue
            kept_rows.append(row)
        filtered_rows = kept_rows
    positions = _normalize_positions((account_snapshot or {}).get("positions"))
    cash = _to_float(
        account_snapshot.get("available_cash") or account_snapshot.get("cash"), 0.0
    )
    signal_plan = _filter_signal_rows(filtered_rows, strategy_params, positions)
    skipped_items: list[dict[str, Any]] = []
    sell_orders: list[dict[str, Any]] = []
    buy_orders: list[dict[str, Any]] = []

    for row in signal_plan["sell_candidates"]:
        symbol = str(row.get("symbol") or "").strip().upper()
        position = positions.get(symbol)
        if not position:
            # 已无持仓（或非持仓标的），无需卖出，不写入策略候选
            continue
        if _to_int(position.get("available_volume"), 0) <= 0:
            # T+1 当日买入不可卖：暂不可执行，不写入策略候选（次日可卖后自动恢复卖出调仓）
            continue
        quantity = max(0, _to_int(position.get("available_volume"), 0))
        expected_price = _to_float(row.get("expected_price"), 0.0)
        reference_price = expected_price or _to_float(position.get("last_price"), 0.0)
        if reference_price <= 0:
            skipped_items.append(
                {
                    "symbol": symbol,
                    "action": "SELL",
                    "reason": "缺少卖出参考价格",
                    "source": "sell_signal",
                }
            )
            continue
        # 始终使用限价单：优先用信号预期价，无预期价则用持仓最新价。
        # 避免市价单因无法获取实时行情被风控拒绝。
        limit_price = expected_price if expected_price > 0 else reference_price
        sell_orders.append(
            {
                "symbol": symbol,
                "name": position.get("name") or "",
                "side": "SELL",
                "trade_action": "SELL_TO_CLOSE",
                "quantity": quantity,
                "order_type": "LIMIT",
                "price": limit_price,
                "reference_price": reference_price,
                "estimated_notional": round(quantity * reference_price, 2),
                "current_volume": _to_int(position.get("volume"), 0),
                "current_market_value": round(
                    _to_float(position.get("market_value"), 0.0), 2
                ),
                "reason": str(row.get("reason") or "卖出信号触发调仓"),
                "fusion_score": _to_float(row.get("fusion_score"), 0.0),
            }
        )

    # 预估卖出回款扣除交易费用（佣金+印花税），避免买入预算高估；
    # 虚拟/真实成交均会扣费（见 internal_strategy_dispatcher / broker_client），
    # 预案不预留费用会导致后续买入因现金不足失败。
    _fee_rate = float(settings.SIMULATION_COMMISSION_RATE)
    _fee_min = float(settings.SIMULATION_COMMISSION_MIN)
    _stamp_rate = float(settings.SIMULATION_STAMP_DUTY_RATE)

    def _est_fee(notional: float, is_sell: bool) -> float:
        if notional <= 0:
            return 0.0
        fee = max(notional * _fee_rate, _fee_min)
        if is_sell:
            fee += notional * _stamp_rate
        return round(fee, 2)

    estimated_sell_proceeds = sum(
        max(
            _to_float(item.get("estimated_notional"), 0.0)
            - _est_fee(_to_float(item.get("estimated_notional"), 0.0), True),
            0.0,
        )
        for item in sell_orders
    )
    buy_budget = cash + estimated_sell_proceeds
    sequential_budget = buy_budget

    raw_buy_candidates = signal_plan["buy_candidates"]
    if positions and signal_plan["n_drop"] == 0 and (
        signal_plan["inferred"] or signal_plan["strategy_type"] in _TOPK_STYLE_STRATEGIES
    ):
        # 只有整笔退出才能释放名额，T+1 锁定及部分卖出仍占仓位。
        exits = sum(order["quantity"] >= order["current_volume"] for order in sell_orders)
        slots = max(0, signal_plan["topk"] - len(positions) + exits)
        raw_buy_candidates = [
            row for row in raw_buy_candidates
            if str(row.get("symbol") or "").strip().upper() not in positions
        ][:slots]
    if positions and signal_plan["n_drop"] > 0:
        # T+1 不可卖或缺价时没有实际卖单，不能仍按候选卖出数新增持仓。
        if (
            signal_plan["inferred"]
            or signal_plan["strategy_type"] in _TOPK_STYLE_STRATEGIES
        ):
            raw_buy_candidates = raw_buy_candidates[: len(sell_orders)]
    valid_candidates: list[dict[str, Any]] = []
    for row in raw_buy_candidates:
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        if symbol in positions:
            # 已持仓且仍在策略目标范围内：在下方按等权缺口生成加仓单，避免重复下单
            continue
        reference_price = _to_float(row.get("expected_price"), 0.0)
        if reference_price <= 0:
            reference_price = _get_realtime_price(symbol) or 0.0
        valid_candidates.append(
            dict(row, symbol=symbol, reference_price=reference_price)
        )

    # 持仓加仓：已持仓且仍在目标范围内的个股，按目标等权缺口补足
    target_symbols = {
        str(symbol or "").strip().upper()
        for symbol in (signal_plan.get("target_symbols") or [])
        if str(symbol or "").strip()
    }
    row_by_symbol: dict[str, dict[str, Any]] = {}
    for row in signal_plan.get("rows") or []:
        symbol = str(row.get("symbol") or "").strip().upper()
        if symbol:
            row_by_symbol[symbol] = row
    sold_symbols = {
        str(order.get("symbol") or "").strip().upper() for order in sell_orders
    }
    kept_targets: list[dict[str, Any]] = []
    for symbol, position in positions.items():
        if symbol not in target_symbols or symbol in sold_symbols:
            continue
        if _to_int(position.get("volume"), 0) <= 0:
            continue
        row = row_by_symbol.get(symbol, {})
        ref_price = _to_float(row.get("expected_price"), 0.0)
        if ref_price <= 0:
            ref_price = _to_float(position.get("last_price"), 0.0)
        if ref_price <= 0:
            ref_price = _get_realtime_price(symbol) or 0.0
        if ref_price <= 0:
            skipped_items.append(
                {
                    "symbol": symbol,
                    "action": "BUY",
                    "reason": "缺少加仓参考价格",
                    "source": "buy_signal",
                }
            )
            continue
        market_value = _to_float(position.get("market_value"), 0.0)
        if market_value <= 0:
            market_value = _to_float(position.get("volume"), 0.0) * ref_price
        kept_targets.append(
            {
                "symbol": symbol,
                "name": position.get("name") or "",
                "price": ref_price,
                "current_volume": _to_int(position.get("volume"), 0),
                "current_value": max(0.0, market_value),
                "fusion_score": _to_float(row.get("fusion_score"), 0.0),
                "row": row,
            }
        )

    # 已保留目标持仓与新建仓候选共享同一份可用资金，按统一等权槽位分配；
    # 存在待卖出候选（调仓换股阶段）时保持原有轮动节奏，不在基准预案里加仓，
    # 仅在环境目标调仓阶段按目标仓位补足低配持仓。
    sell_pending = bool(signal_plan.get("sell_candidates")) or bool(sell_orders)
    kept_targets_for_allocation = [] if sell_pending else kept_targets
    target_slots = len(kept_targets_for_allocation) + len(valid_candidates)
    allocation_candidates: list[dict[str, Any]] = []
    if target_slots > 0:
        target_capital = sequential_budget + sum(
            _to_float(item.get("current_value"), 0.0)
            for item in kept_targets_for_allocation
        )
        slot_budget = target_capital / target_slots
        for item in kept_targets_for_allocation:
            gap_budget = slot_budget - _to_float(item.get("current_value"), 0.0)
            lot_size = _resolve_board_lot_size(item["symbol"])
            min_notional = lot_size * _to_float(item.get("price"), 0.0)
            if gap_budget <= 0:
                continue
            if min_notional > 0 and gap_budget + 0.01 < min_notional + _est_fee(min_notional, False):
                continue
            allocation_candidates.append(
                {
                    "kind": "topup",
                    "symbol": item["symbol"],
                    "name": item["name"],
                    "price": _to_float(item.get("price"), 0.0),
                    "cap_budget": gap_budget,
                    "fusion_score": _to_float(item.get("fusion_score"), 0.0),
                    "current_volume": item["current_volume"],
                    "current_market_value": round(item["current_value"], 2),
                    "reason": "持仓低于等权目标，加仓至目标权重",
                }
            )
        for row in valid_candidates:
            allocation_candidates.append(
                {
                    "kind": "new",
                    "symbol": row["symbol"],
                    "name": str(row.get("name") or row.get("symbol_name") or "").strip(),
                    "price": _to_float(row.get("reference_price"), 0.0),
                    "cap_budget": slot_budget,
                    "fusion_score": _to_float(row.get("fusion_score"), 0.0),
                    "current_volume": 0,
                    "current_market_value": 0.0,
                    "reason": "按预估可用资金等额分配买入预算",
                }
            )
        allocation_candidates.sort(
            key=lambda item: (
                -_to_float(item.get("fusion_score"), float("-inf")),
                item["symbol"],
            )
        )

    for item in allocation_candidates:
        symbol = item["symbol"]
        ref_price = _to_float(item.get("price"), 0.0)
        if ref_price <= 0:
            skipped_items.append(
                {
                    "symbol": symbol,
                    "action": "BUY",
                    "reason": "缺少实时价格，无法估算买入数量",
                    "source": "buy_signal",
                }
            )
            continue
        lot_size = _resolve_board_lot_size(symbol)
        allow_budget = min(_to_float(item.get("cap_budget"), 0.0), sequential_budget)
        quantity = _floor_board_lot(allow_budget / ref_price, lot_size)
        # 预留佣金：本金+费用不超过当前槽位预算，否则逐手递减，
        # 避免等额分仓打满现金后成交扣费导致现金不足。
        while quantity > 0:
            _notional = quantity * ref_price
            if _notional + _est_fee(_notional, False) <= allow_budget + 0.01:
                break
            quantity -= lot_size
        if quantity <= 0:
            if item["kind"] == "topup":
                reason = f"加仓预算不足以买入最小手数 {lot_size} 股"
            else:
                reason = f"预算不足以买入最小手数 {lot_size} 股"
            skipped_items.append(
                {
                    "symbol": symbol,
                    "action": "BUY",
                    "reason": reason,
                    "source": "buy_signal",
                }
            )
            continue
        estimated_notional = round(quantity * ref_price, 2)
        sequential_budget = max(0.0, sequential_budget - estimated_notional)

        buy_orders.append(
            {
                "symbol": symbol,
                "name": item["name"],
                "side": "BUY",
                "trade_action": "BUY_TO_OPEN",
                "quantity": quantity,
                "order_type": "LIMIT",
                "price": ref_price,
                "reference_price": ref_price,
                "estimated_notional": estimated_notional,
                "current_volume": item["current_volume"],
                "current_market_value": item["current_market_value"],
                "reason": item["reason"],
                "fusion_score": item["fusion_score"],
            }
        )

    signal_scores = {
        str(item.get("symbol") or "").strip().upper(): _to_float(item.get("fusion_score"), -999999.0)
        for item in signal_plan["rows"]
    }
    return {
        "sell_orders": sell_orders,
        "buy_orders": buy_orders,
        "skipped_items": skipped_items,
        "signal_scores": {
            key: _to_float(value, 0.0) for key, value in signal_scores.items() if key
        },
        "target_holdings": [
            {
                "symbol": item["symbol"],
                "name": item["name"],
                "price": item["price"],
                "current_volume": item["current_volume"],
                "current_value": round(_to_float(item.get("current_value"), 0.0), 2),
                "fusion_score": item["fusion_score"],
            }
            for item in kept_targets
        ],
        "summary": {
            "signal_count": len(filtered_rows),
            "raw_signal_count": len(signal_rows),
            "fundamental_filtered_count": fundamental_dropped,
            "st_filtered_count": st_filtered_count,
            "buy_candidate_count": len(raw_buy_candidates),
            "sell_candidate_count": len(signal_plan["sell_candidates"]),
            "sell_order_count": len(sell_orders),
            "buy_order_count": len(buy_orders),
            "skipped_count": len(skipped_items),
            "estimated_sell_proceeds": round(estimated_sell_proceeds, 2),
            "estimated_buy_amount": round(
                sum(
                    _to_float(item.get("estimated_notional"), 0.0)
                    for item in buy_orders
                ),
                2,
            ),
            "estimated_remaining_cash": round(sequential_budget, 2),
            "available_cash": round(cash, 2),
            "inferred_signal_plan": bool(signal_plan["inferred"]),
            "strategy_type": signal_plan["strategy_type"],
            "topk": signal_plan["topk"],
            "n_drop": signal_plan["n_drop"],
        },
    }


def _apply_target_exposure(
    *,
    plan: dict[str, Any],
    account_snapshot: dict[str, Any],
    target_exposure: float,
    signal_scores: dict[str, float] | None = None,
) -> dict[str, Any]:
    """按市场环境目标仓位自动调整预案（卖出优先、买入择优）。

    1. 保留策略原始卖出单（掉出 TopK / 卖出信号）；
    2. 若卖出后持仓市值仍高于目标，对剩余持仓按推理分从低到高补卖，
       直到压到目标仓位以内（T+1 可卖数量内整仓卖出）；
    3. 买入预算锁定为 ``目标 × 总资产 − 保留持仓市值`` 且不超过可用现金，
       在策略过滤后的买入候选里按分数从高到低依次分配，优先买满高分股，
       每只上限为目标仓位按目标持股数均分后的等权份额，整手向下取整并预留费用。
    """
    target = max(0.0, min(1.0, _to_float(target_exposure, 1.0)))
    total_asset = _to_float(account_snapshot.get("total_asset"), 0.0)
    market_value = _to_float(account_snapshot.get("market_value"), 0.0)
    raw_sell_orders = [dict(o) for o in (plan.get("sell_orders") or [])]
    raw_buy_orders = [dict(o) for o in (plan.get("buy_orders") or [])]
    scores = {
        str(key or "").strip().upper(): _to_float(value, float("-inf"))
        for key, value in (signal_scores or {}).items()
    }
    raw_buy_amount = sum(_to_float(o.get("estimated_notional"), 0.0) for o in raw_buy_orders)
    raw_sell_amount = sum(_to_float(o.get("estimated_notional"), 0.0) for o in raw_sell_orders)
    raw_post = (
        (market_value + raw_buy_amount - raw_sell_amount) / total_asset
        if total_asset > 0
        else 0.0
    )
    result: dict[str, Any] = {
        "applied": False,
        "target_exposure": round(target, 6),
        "raw_post_exposure": round(raw_post, 6),
        "post_exposure": round(raw_post, 6),
        "raw_buy_amount": round(raw_buy_amount, 2),
        "scaled_buy_amount": round(raw_buy_amount, 2),
        "scale": 1.0,
        "raw_buy_count": len(raw_buy_orders),
        "scaled_buy_count": len(raw_buy_orders),
        "dropped_buy_orders": [],
        "supplemental_sell_count": 0,
        "supplemental_sell_amount": 0.0,
        "lot_limited": False,
        "lot_capped": False,
        "target_gap": 0.0,
    }
    if total_asset <= 0:
        return result

    _fee_rate = float(settings.SIMULATION_COMMISSION_RATE)
    _fee_min = float(settings.SIMULATION_COMMISSION_MIN)
    _stamp_rate = float(settings.SIMULATION_STAMP_DUTY_RATE)

    def _est_fee(notional: float, is_sell: bool) -> float:
        if notional <= 0:
            return 0.0
        fee = max(notional * _fee_rate, _fee_min)
        if is_sell:
            fee += notional * _stamp_rate
        return round(fee, 2)

    positions = _normalize_positions(account_snapshot.get("positions"))
    sell_orders = list(raw_sell_orders)
    sold_symbols = {str(o.get("symbol") or "").strip().upper() for o in sell_orders}
    target_value = target * total_asset
    retained_value = market_value - raw_sell_amount
    supplemental: list[dict[str, Any]] = []

    # 1) 卖出优先：现有持仓高于目标时，按推理分从低到高补卖（无信号/掉榜的分最低）
    if retained_value > target_value + 1e-6 and positions:
        candidates: list[tuple[float, str, dict[str, Any], int, float]] = []
        for symbol, position in positions.items():
            sym_upper = symbol.upper()
            if sym_upper in sold_symbols:
                continue
            available = _to_int(position.get("available_volume"), 0)
            price = _to_float(position.get("last_price"), 0.0)
            if available <= 0 or price <= 0:
                continue
            candidates.append((scores.get(sym_upper, float("-inf")), sym_upper, position, available, price))
        candidates.sort(key=lambda item: (item[0], item[1]))
        for score, symbol, position, available, price in candidates:
            if retained_value <= target_value + 1e-6:
                break
            notional = round(available * price, 2)
            if notional <= 0:
                continue
            order = {
                "symbol": symbol,
                "name": position.get("name") or "",
                "side": "SELL",
                "trade_action": "SELL_TO_CLOSE",
                "quantity": available,
                "order_type": "LIMIT",
                "price": price,
                "reference_price": price,
                "estimated_notional": notional,
                "current_volume": _to_int(position.get("volume"), 0),
                "current_market_value": round(_to_float(position.get("market_value"), notional), 2),
                "reason": f"环境目标 {target * 100:.0f}% 降仓：优先剔除推理分靠后的持仓",
                "fusion_score": score if score > -1e18 else 0.0,
            }
            sell_orders.append(order)
            supplemental.append(order)
            retained_value = max(0.0, retained_value - notional)
            sold_symbols.add(symbol)

    sell_total_amount = sum(_to_float(o.get("estimated_notional"), 0.0) for o in sell_orders)
    net_sell_proceeds = sum(
        max(
            _to_float(o.get("estimated_notional"), 0.0)
            - _est_fee(_to_float(o.get("estimated_notional"), 0.0), True),
            0.0,
        )
        for o in sell_orders
    )
    cash = _to_float(account_snapshot.get("available_cash") or account_snapshot.get("cash"), 0.0)
    cash_available = cash + net_sell_proceeds
    retained_value = max(0.0, market_value - sell_total_amount)
    buy_budget = max(0.0, min(cash_available, target_value - retained_value))

    # 2) 买入择优：按分数从高到低依次分配预算，高分股先买满单只等权份额，余量顺延
    sold_out_symbols = {
        str(o.get("symbol") or "").strip().upper()
        for o in sell_orders
        if _to_int(o.get("quantity"), 0) >= _to_int(o.get("current_volume"), 0) > 0
    }
    sold_symbols_all = {
        str(o.get("symbol") or "").strip().upper() for o in sell_orders
    }
    # 已被卖出（含环境目标补卖）的个股不再保留买入/加仓单
    active_buy_orders = [
        o
        for o in raw_buy_orders
        if str(o.get("symbol") or "").strip().upper() not in sold_symbols_all
    ]
    kept_position_count = sum(1 for s in positions if s.upper() not in sold_out_symbols)
    new_order_count = sum(
        1
        for o in active_buy_orders
        if str(o.get("symbol") or "").strip().upper() not in positions
    )
    slots = max(1, kept_position_count + new_order_count)
    slot_budget = target_value / slots
    # 目标持仓中低于等权槽位的个股补充加仓单（含基准预案未加仓的保留持仓）
    candidate_orders = list(active_buy_orders)
    seen_buy_symbols = {
        str(o.get("symbol") or "").strip().upper() for o in candidate_orders
    }
    for holding in plan.get("target_holdings") or []:
        symbol = str(holding.get("symbol") or "").strip().upper()
        if not symbol or symbol in sold_symbols_all or symbol in seen_buy_symbols:
            continue
        position = positions.get(symbol)
        if not position or _to_int(position.get("volume"), 0) <= 0:
            continue
        price = _to_float(holding.get("price"), 0.0) or _to_float(
            position.get("last_price"), 0.0
        )
        if price <= 0:
            continue
        position_value = _to_float(holding.get("current_value"), 0.0)
        if position_value <= 0:
            position_value = _to_float(position.get("market_value"), 0.0)
        lot = _resolve_board_lot_size(symbol)
        gap_budget = slot_budget - position_value
        min_notional = lot * price
        if gap_budget <= 0:
            continue
        if gap_budget + 0.01 < min_notional + _est_fee(min_notional, False):
            continue
        candidate_orders.append(
            {
                "symbol": symbol,
                "name": holding.get("name") or position.get("name") or "",
                "side": "BUY",
                "trade_action": "BUY_TO_OPEN",
                "quantity": max(lot, _floor_board_lot(gap_budget / price, lot)),
                "order_type": "LIMIT",
                "price": price,
                "reference_price": price,
                "estimated_notional": 0.0,
                "current_volume": _to_int(position.get("volume"), 0),
                "current_market_value": round(position_value, 2),
                "reason": f"环境目标 {target * 100:.0f}% 加仓低配持仓至等权目标",
                "fusion_score": _to_float(holding.get("fusion_score"), 0.0),
            }
        )
        seen_buy_symbols.add(symbol)
    candidate_orders.sort(
        key=lambda o: (
            -_to_float(o.get("fusion_score"), float("-inf")),
            str(o.get("symbol") or ""),
        )
    )
    buy_orders: list[dict[str, Any]] = []
    skipped = list(plan.get("skipped_items") or [])
    dropped: list[dict[str, Any]] = []
    remaining = buy_budget
    lot_bound = False
    for order in candidate_orders:
        symbol = str(order.get("symbol") or "").strip().upper()
        price = _to_float(order.get("reference_price") or order.get("price"), 0.0)
        original_qty = _to_int(order.get("quantity"), 0)
        lot = _resolve_board_lot_size(symbol)
        is_topup = symbol in positions
        if is_topup:
            position_value = _to_float(order.get("current_market_value"), 0.0)
            if position_value <= 0:
                position = positions.get(symbol) or {}
                position_value = _to_float(position.get("market_value"), 0.0)
            cap_budget = max(0.0, slot_budget - position_value)
            if cap_budget <= 0:
                # 目标仓位下该持仓已达到等权上限，无需加仓
                continue
        else:
            cap_budget = slot_budget
        allow = min(cap_budget, remaining)
        if price <= 0 or original_qty <= 0 or allow <= 0:
            dropped.append({"symbol": symbol, "quantity": original_qty, "reason": "环境目标缩仓后未分配到买入预算"})
            continue
        qty = min(original_qty, _floor_board_lot(allow / price, lot))
        while qty > 0:
            notional = qty * price
            if notional + _est_fee(notional, False) <= allow + 0.01:
                break
            qty -= lot
        if qty <= 0:
            lot_bound = True
            if is_topup:
                reason = f"环境目标加仓预算不足以买入最小手数 {lot} 股"
            else:
                reason = f"环境目标预算不足以买入最小手数 {lot} 股"
            dropped.append(
                {"symbol": symbol, "quantity": original_qty, "reason": reason}
            )
            continue
        notional = round(qty * price, 2)
        if allow - notional < lot * price - 0.01:
            # 预算余量不足一手：再多给预算也只能整手买入，属整手约束导致无法更贴近目标
            lot_bound = True
        filled = dict(order)
        filled["quantity"] = qty
        filled["estimated_notional"] = notional
        if is_topup:
            filled["reason"] = f"环境目标 {target * 100:.0f}% 加仓低配持仓至等权目标"
        else:
            filled["reason"] = f"环境目标 {target * 100:.0f}% 按推理分优先分配买入预算"
        buy_orders.append(filled)
        remaining = max(0.0, remaining - notional)

    for item in dropped:
        skipped.append(
            {
                "symbol": item["symbol"],
                "action": "BUY",
                "reason": item["reason"],
                "source": "target_exposure_scale",
            }
        )
    scaled_buy_amount = sum(_to_float(o.get("estimated_notional"), 0.0) for o in buy_orders)
    plan["sell_orders"] = sell_orders
    plan["buy_orders"] = buy_orders
    plan["skipped_items"] = skipped
    summary = dict(plan.get("summary") or {})
    summary.update(
        {
            "sell_order_count": len(sell_orders),
            "buy_order_count": len(buy_orders),
            "estimated_sell_proceeds": round(net_sell_proceeds, 2),
            "estimated_buy_amount": round(scaled_buy_amount, 2),
            "estimated_remaining_cash": round(max(0.0, cash_available - scaled_buy_amount), 2),
            "skipped_count": len(skipped),
        }
    )
    plan["summary"] = summary
    post = (market_value + scaled_buy_amount - sell_total_amount) / total_asset
    target_gap = max(0.0, target - post)
    applied = (
        bool(supplemental)
        or len(buy_orders) != len(raw_buy_orders)
        or abs(scaled_buy_amount - raw_buy_amount) > 0.01
    )
    result.update(
        {
            "applied": applied,
            "post_exposure": round(post, 6),
            "lot_limited": bool(target_gap > 0.002 and lot_bound),
            "lot_capped": bool(lot_bound),
            "target_gap": round(target_gap, 6),
            "scaled_buy_amount": round(scaled_buy_amount, 2),
            "scale": round((scaled_buy_amount / raw_buy_amount) if raw_buy_amount > 0 else 0.0, 6),
            "scaled_buy_count": len(buy_orders),
            "dropped_buy_orders": dropped,
            "supplemental_sell_count": len(supplemental),
            "supplemental_sell_amount": round(
                sum(_to_float(o.get("estimated_notional"), 0.0) for o in supplemental), 2
            ),
        }
    )
    return result


def _normalize_hosted_signal_rows(
    raw_signals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in raw_signals or []:
        if not isinstance(item, dict):
            continue
        symbol = _normalize_to_broker_symbol(item.get("symbol"))
        side = (
            str(item.get("action") or item.get("side") or item.get("signal_side") or "")
            .strip()
            .upper()
        )
        if not symbol or side not in {"BUY", "SELL"}:
            continue
        normalized.append(
            {
                "symbol": symbol,
                "signal_side": side.lower(),
                "expected_price": _to_float(
                    item.get("expected_price") or item.get("price"), 0.0
                ),
                "fusion_score": _to_float(
                    item.get("fusion_score") or item.get("score"), 0.0
                ),
                "reason": str(item.get("reason") or item.get("remark") or "").strip(),
                "trade_action": str(item.get("trade_action") or "").strip().upper(),
                "position_side": str(item.get("position_side") or "").strip().upper(),
                "is_margin_trade": bool(item.get("is_margin_trade")),
                "source_signal": dict(item),
            }
        )
    return normalized


def _stage_label(stage: str) -> str:
    mapping = {
        "queued": "排队中",
        "validating": "校验中",
        "signal_loading": "加载信号",
        "dispatching": "派发订单",
        "running": "执行中",
        "completed": "已完成",
        "failed": "已失败",
    }
    return mapping.get(str(stage or "").strip().lower(), str(stage or ""))


def _error_stage_label(stage: str) -> str:
    mapping = {
        "validating": "任务校验",
        "signal_loading": "信号加载",
        "dispatching": "信号派发",
        "risk_check": "风控校验",
        "order_submit": "订单提交",
        "portfolio_lookup": "账户/组合查询",
        "strategy_loading": "策略加载",
        "unexpected": "未知异常",
    }
    return mapping.get(str(stage or "").strip().lower(), str(stage or ""))


def _shift_trading_sessions(start_date: date, sessions: int) -> date:
    steps = max(0, int(sessions or 0))

    def _business_day_fallback(base: date, count: int) -> date:
        offset = pd.tseries.offsets.BDay(max(0, count))
        return (pd.Timestamp(base) + offset).date()

    if xcals is None:
        return _business_day_fallback(start_date, steps)
    try:
        cal = xcals.get_calendar("XSHG")
        session = cal.date_to_session(pd.Timestamp(start_date), direction="previous")
    except Exception:
        return _business_day_fallback(start_date, steps)
    current = session.date() if hasattr(session, "date") else session
    for step in range(1, steps + 1):
        try:
            session = cal.next_session(session)
        except Exception:
            # exchange_calendars 的 XSHG 节假日只收录到某一年（如 2026-12-31），
            # 目标窗口跨年时 next_session 会抛错。此处按工作日顺延剩余步数，
            # 避免托管执行窗口整体解析失败导致自动交易被跳过。
            return _business_day_fallback(current, steps - (step - 1))
        current = session.date() if hasattr(session, "date") else session
    return current


class ManualExecutionService:
    """手动执行任务服务。"""

    def __init__(self) -> None:
        self._strategy_storage = get_strategy_storage_service()

    @staticmethod
    def _build_task_label(task_type: str) -> str:
        normalized = str(task_type or "").strip().lower()
        if normalized == "hosted":
            return "自动托管任务"
        if normalized == "hosted_sim":
            return "模拟托管任务"
        return "手动执行任务"

    @staticmethod
    def _build_strategy_snapshot(
        *,
        strategy: dict[str, Any] | None,
        execution_config: dict[str, Any] | None = None,
        live_trade_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        snapshot: dict[str, Any] = {}
        if isinstance(strategy, dict):
            snapshot["strategy"] = {
                "id": strategy.get("id"),
                "name": strategy.get("name"),
                "is_verified": bool(strategy.get("is_verified")),
                "parameters": strategy.get("parameters") or {},
            }
        if isinstance(execution_config, dict):
            snapshot["execution_config"] = execution_config
        if isinstance(live_trade_config, dict):
            snapshot["live_trade_config"] = live_trade_config
        return snapshot

    async def _load_latest_account_snapshot(
        self, *, tenant_id: str, user_id: str
    ) -> dict[str, Any] | None:
        async with get_session(read_only=True) as session:
            from backend.services.live_trading.routers.real_trading_utils import (
                _fetch_latest_real_account_snapshot,
            )

            return await _fetch_latest_real_account_snapshot(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
            )

    async def _load_simulation_account_snapshot(
        self, *, tenant_id: str, user_id: str
    ) -> dict[str, Any] | None:
        """读取模拟账户快照（simulation:account Redis 缓存），供手动任务模拟模式使用。

        user_id 口径与模拟盘接口（simulation.py _require_user_id）对齐：
        非数字 JWT sub 在模拟盘初始化时被映射为 0 建账，这里查键时同样回退 0，
        否则手动任务会因键不命中误报「未检测到模拟账户」。
        """
        from backend.services.trade_shared.simulation_manager import (
            SimulationAccountManager,
        )

        uid_raw = str(user_id or "").strip()
        uid = uid_raw if uid_raw.isdigit() else "0"
        manager = SimulationAccountManager(get_redis())
        account = await manager.get_account(int(uid), tenant_id=tenant_id or "default")
        if not account:
            return None
        positions = dict(account.get("positions") or {})
        cash = _to_float(
            account.get("available_cash") or account.get("cash"), 0.0
        )
        return {
            "account_id": f"sim-{tenant_id}-{uid}",
            "snapshot_at": account.get("timestamp"),
            "total_asset": _to_float(account.get("total_asset"), 0.0),
            "available_cash": cash,
            "cash": cash,
            "market_value": _to_float(account.get("market_value"), 0.0),
            "position_count": len(positions),
            "positions": positions,
            "source": "simulation_account",
        }

    async def _load_user_default_model_record(
        self, *, tenant_id: str, user_id: str
    ) -> dict[str, Any] | None:
        async with get_session(read_only=True) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT model_id, metadata_json, status, activated_at, updated_at
                        FROM qm_user_models
                        WHERE tenant_id = :tenant_id
                          AND user_id = :user_id
                          AND is_default = TRUE
                          AND status IN ('ready', 'active')
                          AND COALESCE((metadata_json->>'system_default')::boolean, FALSE) = FALSE
                        ORDER BY activated_at DESC NULLS LAST, updated_at DESC
                        LIMIT 1
                        """
                        ),
                        {"tenant_id": tenant_id, "user_id": user_id},
                    )
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    async def _load_latest_default_model_inference_run(
        self, *, tenant_id: str, user_id: str, model_id: str
    ) -> dict[str, Any] | None:
        async with get_session(read_only=True) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT *
                        FROM qm_model_inference_runs
                        WHERE tenant_id = :tenant_id
                          AND user_id = :user_id
                          AND model_id = :model_id
                          AND status = 'completed'
                        ORDER BY prediction_trade_date DESC, created_at DESC
                        LIMIT 1
                        """
                        ),
                        {
                            "tenant_id": tenant_id,
                            "user_id": user_id,
                            "model_id": model_id,
                        },
                    )
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    def _resolve_hosted_execution_window(
        self,
        *,
        data_trade_date: date,
        target_horizon_days: int,
    ) -> tuple[date, date]:
        start_date = _shift_trading_sessions(data_trade_date, 1)
        deadline = _shift_trading_sessions(data_trade_date, max(1, target_horizon_days))
        return start_date, deadline

    async def _persist_task(
        self,
        *,
        prepared: PreparedManualExecution,
        task_id: str,
        request_payload: dict[str, Any],
        created_at: datetime,
        task_type: str,
        task_source: str,
        trigger_mode: str,
        trigger_context: dict[str, Any] | None = None,
        strategy_snapshot: dict[str, Any] | None = None,
        parent_runtime_id: str | None = None,
        initial_summary: dict[str, Any] | None = None,
        initial_line: str | None = None,
        status: str = "queued",
        stage: str = "queued",
        result_payload: dict[str, Any] | None = None,
        progress: int = 0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        await manual_execution_persistence.create_task(
            task_id=task_id,
            tenant_id=prepared.tenant_id,
            user_id=prepared.user_id,
            strategy_id=prepared.strategy_id,
            strategy_name=prepared.strategy_name,
            run_id=prepared.run_id,
            model_id=prepared.model_id,
            prediction_trade_date=prepared.prediction_trade_date,
            trading_mode=prepared.trading_mode,
            request_payload=request_payload,
            created_at=created_at,
            task_type=task_type,
            task_source=task_source,
            trigger_mode=trigger_mode,
            trigger_context=trigger_context,
            strategy_snapshot=strategy_snapshot,
            parent_runtime_id=parent_runtime_id,
            idempotency_key=idempotency_key,
        )
        if status != "queued" or stage != "queued" or result_payload is not None:
            await manual_execution_persistence.update_task(
                task_id=task_id,
                status=status,
                stage=stage,
                progress=progress,
                signal_count=_to_int((initial_summary or {}).get("signal_count"), 0),
                order_count=_to_int((initial_summary or {}).get("sell_order_count"), 0)
                + _to_int((initial_summary or {}).get("buy_order_count"), 0),
                success_count=_to_int(
                    result_payload.get("success_count")
                    if isinstance(result_payload, dict)
                    else 0,
                    0,
                ),
                failed_count=_to_int(
                    result_payload.get("failed_count")
                    if isinstance(result_payload, dict)
                    else 0,
                    0,
                ),
                result_payload=result_payload,
            )
        manual_execution_log_stream.update_state(
            task_id=task_id,
            tenant_id=prepared.tenant_id,
            user_id=prepared.user_id,
            stage=stage,
            status=status,
            progress=progress,
            signal_count=_to_int((initial_summary or {}).get("signal_count"), 0),
            order_count=_to_int((initial_summary or {}).get("sell_order_count"), 0)
            + _to_int((initial_summary or {}).get("buy_order_count"), 0),
            success_count=_to_int(
                result_payload.get("success_count")
                if isinstance(result_payload, dict)
                else 0,
                0,
            ),
            failed_count=_to_int(
                result_payload.get("failed_count")
                if isinstance(result_payload, dict)
                else 0,
                0,
            ),
            summary=initial_summary or {},
            last_line=initial_line,
            error_stage=result_payload.get("error_stage")
            if isinstance(result_payload, dict)
            else None,
            error_message=result_payload.get("error")
            if isinstance(result_payload, dict)
            else None,
        )
        if initial_line:
            manual_execution_log_stream.append_log(
                task_id=task_id,
                tenant_id=prepared.tenant_id,
                user_id=prepared.user_id,
                level="info" if status != "failed" else "warning",
                stage=stage,
                status=status,
                progress=progress,
                line=initial_line,
                summary=initial_summary or {},
            )
        task = await manual_execution_persistence.get_task(
            task_id,
            user_id=prepared.user_id,
            tenant_id=prepared.tenant_id,
        )
        return task or {}

    async def _load_inference_run(
        self, *, tenant_id: str, user_id: str, run_id: str
    ) -> dict[str, Any] | None:
        async with get_session(read_only=True) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT *
                        FROM qm_model_inference_runs
                        WHERE run_id = :run_id
                          AND tenant_id = :tenant_id
                          AND user_id = :user_id
                        LIMIT 1
                        """
                        ),
                        {"run_id": run_id, "tenant_id": tenant_id, "user_id": user_id},
                    )
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    async def get_default_model_hosted_status(
        self, *, tenant_id: str, user_id: str
    ) -> dict[str, Any]:
        tenant = (tenant_id or "").strip() or "default"
        uid = str(user_id or "").strip()
        default_model = await self._load_user_default_model_record(
            tenant_id=tenant, user_id=uid
        )
        if not default_model:
            return {
                "available": False,
                "source": "missing",
                "reason_code": "missing_default_model",
                "message": "未找到当前用户的默认模型，请先设置可用的用户默认模型",
            }

        default_model_id = str(default_model.get("model_id") or "").strip()
        model_meta_raw = default_model.get("metadata_json")
        if isinstance(model_meta_raw, str):
            try:
                model_meta = json.loads(model_meta_raw)
            except Exception:
                model_meta = {}
        elif isinstance(model_meta_raw, dict):
            model_meta = model_meta_raw
        else:
            model_meta = {}
        target_horizon_days = _to_int(
            model_meta.get("target_horizon_days")
            if isinstance(model_meta, dict)
            else None,
            5,
        )
        if target_horizon_days <= 0:
            target_horizon_days = 5

        latest_run = await self._load_latest_default_model_inference_run(
            tenant_id=tenant, user_id=uid, model_id=default_model_id
        )
        if not latest_run:
            return {
                "available": False,
                "source": "missing",
                "reason_code": "missing_latest_run",
                "message": "未找到当前用户默认模型的最新完成推理数据",
                "latest_default_model_id": default_model_id,
                "target_horizon_days": target_horizon_days,
            }

        if bool(latest_run.get("fallback_used")):
            return {
                "available": False,
                "source": "fallback",
                "reason_code": "fallback_used",
                "message": "当前默认模型最新推理数据来自兜底结果，自动托管已禁止使用兜底数据",
                "latest_default_model_id": default_model_id,
                "latest_run_id": str(latest_run.get("run_id") or "").strip() or None,
                "target_horizon_days": target_horizon_days,
                "data_trade_date": str(latest_run.get("data_trade_date") or ""),
                "prediction_trade_date": str(
                    latest_run.get("prediction_trade_date") or ""
                ),
            }
        latest_model_source = str(latest_run.get("model_source") or "").strip()
        # 允许的来源：默认模型/显式系统模型，以及"显式指定的恰好就是默认模型"
        # （用户在前端显式选择默认模型触发推理时 model_source=explicit_model_id，信号来源仍是该默认模型）
        allowed_sources = {"user_default", "explicit_system_model"}
        run_model_id = str(latest_run.get("model_id") or "").strip()
        run_effective_id = str(latest_run.get("effective_model_id") or "").strip()
        _run_matches_default = run_model_id == default_model_id or (
            bool(run_effective_id) and run_effective_id == default_model_id
        )
        if latest_model_source in {"explicit_model_id", "strategy_binding"} and _run_matches_default:
            latest_model_source = "user_default"
        if _run_matches_default and latest_model_source.strip().lower() in {
            "",
            "none",
            "null",
        }:
            # 历史脏数据兼容：自动补全旧版本未写 model_source（NULL/''），
            # 且该行归属当前默认模型时回洗为默认链路，避免误判 mismatch。
            latest_model_source = "user_default"
        if latest_model_source not in allowed_sources:
            return {
                "available": False,
                "source": "mismatch",
                "reason_code": "source_mismatch",
                "message": "当前默认模型最新推理数据不是用户默认模型来源，自动托管已拒绝",
                "latest_default_model_id": default_model_id,
                "latest_run_id": str(latest_run.get("run_id") or "").strip() or None,
                "target_horizon_days": target_horizon_days,
                "data_trade_date": str(latest_run.get("data_trade_date") or ""),
                "prediction_trade_date": str(
                    latest_run.get("prediction_trade_date") or ""
                ),
            }

        data_trade_date = _parse_iso_date(latest_run.get("data_trade_date"))
        prediction_trade_date = _parse_iso_date(latest_run.get("prediction_trade_date"))
        generation_start, execution_deadline = self._resolve_hosted_execution_window(
            data_trade_date=data_trade_date,
            target_horizon_days=target_horizon_days,
        )
        current_trade_date = datetime.now(_SH_TZ).date()
        if current_trade_date < generation_start:
            return {
                "available": False,
                "source": "window_pending",
                "reason_code": "window_pending",
                "message": (
                    "当前默认模型最新推理结果尚未进入可执行窗口，"
                    f"开始日期={generation_start.isoformat()}"
                ),
                "latest_default_model_id": default_model_id,
                "latest_run_id": str(latest_run.get("run_id") or "").strip() or None,
                "target_horizon_days": target_horizon_days,
                "data_trade_date": data_trade_date.isoformat(),
                "prediction_trade_date": prediction_trade_date.isoformat(),
                "execution_window_start": generation_start.isoformat(),
                "execution_window_end": execution_deadline.isoformat(),
            }
        if current_trade_date > execution_deadline:
            return {
                "available": False,
                "source": "expired",
                "reason_code": "window_expired",
                "message": (
                    "当前默认模型最新推理结果已超过可执行窗口，"
                    f"截止日期={execution_deadline.isoformat()}"
                ),
                "latest_default_model_id": default_model_id,
                "latest_run_id": str(latest_run.get("run_id") or "").strip() or None,
                "target_horizon_days": target_horizon_days,
                "data_trade_date": data_trade_date.isoformat(),
                "prediction_trade_date": prediction_trade_date.isoformat(),
                "execution_window_start": generation_start.isoformat(),
                "execution_window_end": execution_deadline.isoformat(),
            }

        return {
            "available": True,
            "source": latest_model_source or "user_default",
            "reason_code": "ready",
            "message": "当前默认模型最新推理结果可用于自动托管",
            "latest_default_model_id": default_model_id,
            "latest_run_id": str(latest_run.get("run_id") or "").strip() or None,
            "target_horizon_days": target_horizon_days,
            "data_trade_date": data_trade_date.isoformat(),
            "prediction_trade_date": prediction_trade_date.isoformat(),
            "execution_window_start": generation_start.isoformat(),
            "execution_window_end": execution_deadline.isoformat(),
            "fallback_used": bool(latest_run.get("fallback_used")),
            "model_source": latest_model_source or None,
        }

    async def load_pred_parquet_signal_rows(
        self,
        *,
        tenant_id: str,
        user_id: str,
        model_id: str,
        data_trade_date: str,
    ) -> list[dict[str, Any]]:
        """从模型目录 pred.parquet 读取指定数据日全市场截面（共享回退源）。

        手动任务信号加载、信号就绪判定与模拟盘定时调度共用：信号表被后续批次
        覆盖清空时，用模型历史预测兜底。返回行已归一为券商代码口径，
        signal_side 等字段留 None（计划构建器自动走 TopK 推断路径）。
        """
        model = str(model_id or "").strip()
        dtd = str(data_trade_date or "").strip()[:10]
        if not model or not dtd:
            return []
        try:
            import asyncio as _asyncio

            from backend.services.api.routers.research_service import (
                _read_model_pred_day,
            )
            from backend.shared.model_registry import model_registry_service

            _storage_path: str | None = None
            _model_meta = await model_registry_service.get_model(
                tenant_id=tenant_id, user_id=user_id, model_id=model
            )
            if not _model_meta:
                async with get_session(read_only=True) as session:
                    _row = (
                        (
                            await session.execute(
                                text(
                                    """
                                    SELECT storage_path
                                    FROM qm_user_models
                                    WHERE tenant_id = :tenant_id
                                      AND model_id = :model_id
                                    LIMIT 1
                                    """
                                ),
                                {"tenant_id": tenant_id, "model_id": model},
                            )
                        )
                        .mappings()
                        .first()
                    )
                    if _row:
                        _storage_path = str(_row.get("storage_path") or "") or None
            else:
                _storage_path = str(_model_meta.get("storage_path") or "") or None
            if not _storage_path:
                return []

            _pred_rows = await _asyncio.to_thread(
                _read_model_pred_day, _storage_path, dtd
            )
            # 写入端已原子 rename，读取到半写文件时仅本次返回空，下次调度重试
            logger.warning(
                "pred.parquet 回退命中 tenant=%s user=%s model=%s date=%s rows=%d storage=%s",
                tenant_id, user_id, model, dtd, len(_pred_rows), _storage_path,
            )
            return [
                {
                    "symbol": _normalize_to_broker_symbol(_pr.get("symbol") or ""),
                    "fusion_score": _pr.get("score"),
                    "light_score": None,
                    "tft_score": None,
                    "score_rank": _pr.get("rank"),
                    "signal_side": None,
                    "expected_price": None,
                    "quality": None,
                    "created_at": None,
                }
                for _pr in _pred_rows
                if _pr.get("symbol")
            ]
        except Exception as exc:  # pragma: no cover - pred.parquet fallback
            logger.warning(
                "pred.parquet 截面读取失败 tenant=%s user=%s model=%s date=%s err=%s",
                tenant_id, user_id, model, dtd, exc,
            )
            return []

    async def _load_signal_rows(
        self,
        *,
        tenant_id: str,
        user_id: str,
        run_id: str,
        model_id: str | None = None,
        data_trade_date: str | None = None,
        pool_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """取信号行，并按全局股票池裁剪（P3）。

        池解析为空或零命中 → 返回空列表并**由调用方判为空信号**（实盘不会下单），
        不会退化成「全市场信号」。
        """
        rows = await self._load_signal_rows_raw(
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
            model_id=model_id,
            data_trade_date=data_trade_date,
        )
        if not pool_id or not rows:
            return rows

        from backend.shared.stock_pool.filters import filter_signals_by_pool
        from backend.shared.stock_pool.resolver import (
            ResolveContext,
            resolver as pool_resolver,
        )

        snapshot = await pool_resolver.resolve(
            str(pool_id),
            ResolveContext(tenant_id=tenant_id, user_id=user_id),
        )
        outcome = filter_signals_by_pool(rows, snapshot)
        if outcome.empty_pool or outcome.empty_result:
            logger.error(
                "实盘信号池过滤：池为空或零命中，拒绝下单 pool_id=%s tenant=%s user=%s reason=%s",
                pool_id,
                tenant_id,
                user_id,
                "; ".join(outcome.warnings),
            )
            return []
        logger.info(
            "实盘信号池过滤 pool_id=%s checksum=%s kept=%d dropped=%d",
            outcome.pool_id,
            outcome.pool_checksum,
            len(outcome.kept),
            outcome.dropped,
        )
        return outcome.kept

    async def _enrich_signal_names(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """信号表不带证券简称，按 symbol 批量补齐（ST 判定/展示均依赖简称）。"""
        def _needs_name(r: dict[str, Any]) -> bool:
            nm = str(r.get("name") or r.get("symbol_name") or "").strip()
            sym = str(r.get("symbol") or "").strip().upper()
            if not nm:
                return True
            # 有些信号行的 name 直接回退成了代码本身，同样按代码补简称
            return bool(sym) and nm.upper() == sym

        missing = [r for r in rows if isinstance(r, dict) and _needs_name(r)]
        if not missing:
            return rows
        symbols = sorted(
            {
                str(r.get("symbol") or "").strip().upper()
                for r in missing
                if str(r.get("symbol") or "").strip()
            }
        )
        names: dict[str, str] = {}
        if symbols:
            try:
                async with get_session(read_only=True) as session:
                    for i in range(0, len(symbols), 500):
                        chunk = symbols[i : i + 500]
                        res = await session.execute(
                            text(
                                "SELECT symbol, name FROM stocks WHERE symbol = ANY(:codes) "
                                "AND name IS NOT NULL AND name != ''"
                            ),
                            {"codes": chunk},
                        )
                        for row in res.mappings():
                            sym = str(row["symbol"] or "").strip().upper()
                            if sym:
                                names[sym] = str(row["name"] or "")
            except Exception as exc:  # noqa: BLE001
                logger.warning("补齐信号证券简称失败: %s", exc)
        for r in missing:
            sym = str(r.get("symbol") or "").strip().upper()
            nm = names.get(sym)
            if nm:
                r["name"] = nm
        return rows

    async def _load_signal_rows_raw(
        self,
        *,
        tenant_id: str,
        user_id: str,
        run_id: str,
        model_id: str | None = None,
        data_trade_date: str | None = None,
    ) -> list[dict[str, Any]]:
        async with get_session(read_only=True) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT symbol, fusion_score, light_score, tft_score, score_rank,
                               signal_side, expected_price, quality, created_at
                        FROM engine_signal_scores
                        WHERE run_id = :run_id
                          AND tenant_id = :tenant_id
                          AND user_id = :user_id
                        ORDER BY fusion_score DESC NULLS LAST, symbol ASC
                        """
                        ),
                        {"run_id": run_id, "tenant_id": tenant_id, "user_id": user_id},
                    )
                )
                .mappings()
                .all()
            )
        normalized: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row or {})
            if item.get("symbol"):
                item["symbol"] = _normalize_to_broker_symbol(item["symbol"])
            if item.get("created_at") is not None:
                item["created_at"] = item["created_at"].isoformat()
            normalized.append(item)
        if normalized:
            return await self._enrich_signal_names(normalized)

        # ── pred.parquet 回退：信号表被后续覆盖清空时，从模型目录读当日截面 ──
        # 历史单股补推曾整桶删除当日全市场信号（已修复），旧批次信号行可能为空；
        # 用模型 pred.parquet 的数据日 T 截面兜底（无 signal_side 时计划构建器
        # 自动走 TopK 推断路径），口径与批次明细接口一致。
        if not model_id or not data_trade_date:
            return await self._enrich_signal_names(normalized)
        fallback_rows = await self.load_pred_parquet_signal_rows(
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=str(model_id),
            data_trade_date=str(data_trade_date),
        )
        if fallback_rows:
            normalized.extend(fallback_rows)
            logger.warning(
                "手动任务信号回退命中 tenant=%s user=%s model=%s run_id=%s date=%s rows=%d",
                tenant_id, user_id, model_id, run_id, str(data_trade_date)[:10], len(fallback_rows),
            )
        else:
            logger.warning(
                "手动任务信号回退为空 tenant=%s user=%s model=%s run_id=%s date=%s",
                tenant_id, user_id, model_id, run_id, str(data_trade_date)[:10],
            )
        return await self._enrich_signal_names(normalized)

    async def _ensure_active_portfolio_exists(
        self, *, tenant_id: str, user_id: str, strategy_id: str
    ) -> dict[str, Any]:
        from backend.services.live_trading.routers.real_trading_utils import (
            _fetch_active_portfolio_snapshot,
        )

        async with get_session(read_only=True) as session:
            snapshot = await _fetch_active_portfolio_snapshot(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                strategy_id=strategy_id,
                mode="REAL",
            )
        if not snapshot:
            raise HTTPException(
                status_code=400,
                detail="当前未发现可用的实盘组合，请先启动实盘策略或完成组合初始化",
            )
        return snapshot

    async def prepare_manual_execution(
        self,
        *,
        tenant_id: str,
        user_id: str,
        run_id: str,
        strategy_id: str,
        model_id: str | None = None,
        trading_mode: Any,
        note: str | None = None,
    ) -> PreparedManualExecution:
        tenant = (tenant_id or "").strip() or "default"
        uid = str(user_id or "").strip()
        rid = str(run_id or "").strip()
        sid = str(strategy_id or "").strip()
        mode = _normalize_trading_mode(trading_mode)

        if not rid:
            raise HTTPException(status_code=400, detail="run_id 不能为空")
        if not sid:
            raise HTTPException(status_code=400, detail="strategy_id 不能为空")

        run = await self._load_inference_run(tenant_id=tenant, user_id=uid, run_id=rid)
        if not run:
            raise HTTPException(status_code=404, detail="推理批次不存在")
        if str(run.get("status") or "").lower() != "completed":
            raise HTTPException(status_code=400, detail="仅允许执行已完成的推理批次")
        if model_id and str(run.get("model_id") or "").strip() != str(model_id).strip():
            raise HTTPException(status_code=400, detail="run_id 与当前选择模型不匹配")

        strategy = await self._strategy_storage.get(sid, uid)
        if not strategy:
            raise HTTPException(status_code=404, detail="策略不存在")
        if not bool(strategy.get("is_verified")):
            raise HTTPException(status_code=400, detail="仅允许执行已验证策略")

        strategy_name = (
            str(strategy.get("name") or f"strategy_{sid}").strip() or f"strategy_{sid}"
        )
        request_payload = {
            "tenant_id": tenant,
            "user_id": uid,
            "run_id": rid,
            "strategy_id": sid,
            "strategy_name": strategy_name,
            "trading_mode": mode,
            "note": note,
        }

        return PreparedManualExecution(
            task_id="",
            tenant_id=tenant,
            user_id=uid,
            strategy_id=sid,
            strategy_name=strategy_name,
            run_id=rid,
            model_id=str(run.get("model_id") or ""),
            prediction_trade_date=_parse_iso_date(run.get("prediction_trade_date")),
            trading_mode=mode,
            request_payload=request_payload,
            run=run,
            strategy=strategy,
        )

    async def build_execution_preview(
        self,
        *,
        tenant_id: str,
        user_id: str,
        model_id: str,
        run_id: str,
        strategy_id: str,
        trading_mode: Any,
        target_exposure: float | None = None,
        note: str | None = None,
        exclude_keys: set[str] | list[str] | None = None,
        exclude_st: bool = False,
    ) -> dict[str, Any]:
        mode = _normalize_trading_mode(trading_mode)

        prepared = await self.prepare_manual_execution(
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
            strategy_id=strategy_id,
            model_id=model_id,
            trading_mode=mode,
            note=note,
        )
        if mode == "REAL":
            async with get_session(read_only=True) as session:
                from backend.services.live_trading.routers.real_trading_utils import (
                    _fetch_latest_real_account_snapshot,
                )

                account_snapshot = await _fetch_latest_real_account_snapshot(
                    session,
                    tenant_id=prepared.tenant_id,
                    user_id=prepared.user_id,
                )
            if not account_snapshot:
                raise HTTPException(
                    status_code=400,
                    detail="未检测到最新实盘账户快照，请先确认 QMT Agent 已上报账户数据",
                )
        else:
            account_snapshot = await self._load_simulation_account_snapshot(
                tenant_id=prepared.tenant_id,
                user_id=prepared.user_id,
            )
            if not account_snapshot:
                raise HTTPException(
                    status_code=400,
                    detail="未检测到模拟账户，请先启动模拟盘完成账户初始化",
                )

        signal_rows = await self._load_signal_rows(
            tenant_id=prepared.tenant_id,
            user_id=prepared.user_id,
            run_id=prepared.run_id,
            model_id=prepared.model_id,
            data_trade_date=prepared.run.get("data_trade_date"),
            pool_id=_resolve_pool_id_from_prepared(prepared),
        )
        if not signal_rows:
            raise HTTPException(status_code=400, detail="当前推理批次无可用信号明细")

        strategy_params = _normalize_strategy_params(prepared.strategy)
        st_symbols = (
            await asyncio.to_thread(_get_cn_st_symbols_sync) if exclude_st else None
        )
        plan = _build_execution_plan_from_signals(
            signal_rows=signal_rows,
            strategy_params=strategy_params,
            account_snapshot=account_snapshot,
            trade_date=prepared.prediction_trade_date,
            exclude_st=exclude_st,
            st_symbols=st_symbols,
        )
        risk_scaling: dict[str, Any] | None = None
        if target_exposure is not None:
            risk_scaling = _apply_target_exposure(
                plan=plan,
                account_snapshot=account_snapshot,
                target_exposure=target_exposure,
                signal_scores=plan.get("signal_scores") or {},
            )
        if exclude_keys:
            _excluded = {str(k or "").strip().upper() for k in exclude_keys if str(k or "").strip()}
            _dropped_notes: list[dict[str, Any]] = []
            _dropped_buy_amount = 0.0
            _dropped_sell_amount = 0.0
            if _excluded:
                for _side, _bucket in (("SELL", "sell_orders"), ("BUY", "buy_orders")):
                    _kept: list[dict[str, Any]] = []
                    for _order in plan[_bucket]:
                        _symbol = str(_order.get("symbol") or "").strip().upper()
                        if f"{_side}:{_symbol}" in _excluded:
                            _dropped_notes.append(
                                {
                                    "symbol": _symbol,
                                    "action": _side,
                                    "reason": "风控拦截，已从执行预案剔除该笔委托",
                                    "source": "risk_filter",
                                }
                            )
                            if _side == "BUY":
                                _dropped_buy_amount += _to_float(_order.get("estimated_notional"), 0.0)
                            else:
                                _dropped_sell_amount += _to_float(_order.get("estimated_notional"), 0.0)
                            continue
                        _kept.append(_order)
                    plan[_bucket] = _kept
            if _dropped_notes:
                plan["skipped_items"] = list(plan.get("skipped_items") or []) + _dropped_notes
                _summary = plan.get("summary")
                if isinstance(_summary, dict):
                    _summary["sell_order_count"] = len(plan["sell_orders"])
                    _summary["buy_order_count"] = len(plan["buy_orders"])
                    _summary["skipped_count"] = len(plan["skipped_items"])
                    _summary["estimated_buy_amount"] = round(
                        sum(_to_float(o.get("estimated_notional"), 0.0) for o in plan["buy_orders"]), 2
                    )
                    _summary["estimated_remaining_cash"] = round(
                        _to_float(_summary.get("estimated_remaining_cash"), 0.0)
                        + _dropped_buy_amount
                        - _dropped_sell_amount,
                        2,
                    )
        if not plan["sell_orders"] and not plan["buy_orders"]:
            raise HTTPException(status_code=400, detail="策略计算后无可执行调仓动作")

        preview = {
            "account_snapshot": {
                "account_id": str(account_snapshot.get("account_id") or ""),
                "snapshot_at": account_snapshot.get("snapshot_at"),
                "total_asset": round(
                    _to_float(account_snapshot.get("total_asset"), 0.0), 2
                ),
                "available_cash": round(
                    _to_float(
                        account_snapshot.get("available_cash")
                        or account_snapshot.get("cash"),
                        0.0,
                    ),
                    2,
                ),
                "market_value": round(
                    _to_float(account_snapshot.get("market_value"), 0.0), 2
                ),
                "position_count": _to_int(
                    account_snapshot.get("position_count"),
                    len(_normalize_positions(account_snapshot.get("positions")).keys()),
                ),
            },
            "strategy_context": {
                "model_id": prepared.model_id,
                "run_id": prepared.run_id,
                "prediction_trade_date": prepared.prediction_trade_date.isoformat(),
                "strategy_id": prepared.strategy_id,
                "strategy_name": prepared.strategy_name,
                "trading_mode": prepared.trading_mode,
                "strategy_params": strategy_params,
                "note": note,
            },
            "sell_orders": plan["sell_orders"],
            "buy_orders": plan["buy_orders"],
            "skipped_items": plan["skipped_items"],
            "summary": plan["summary"],
        }
        if risk_scaling is not None:
            preview["risk_scaling"] = risk_scaling
        preview["preview_hash"] = _build_preview_hash(preview)
        return preview

    async def create_manual_task(
        self,
        *,
        tenant_id: str,
        user_id: str,
        model_id: str,
        run_id: str,
        strategy_id: str,
        trading_mode: Any,
        preview_hash: str | None = None,
        target_exposure: float | None = None,
        note: str | None = None,
        task_source: str = "manual_page",
        trigger_mode: str = "manual",
        idempotency_key: str | None = None,
        allow_review: bool = True,
        actor: str = "user",
        realtime: bool = True,
    ) -> dict[str, Any]:
        del actor  # 仅用于审计标注，保留关键字兼容调用方
        if preview_hash:
            return await self.submit_execution_plan(
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=model_id,
                run_id=run_id,
                strategy_id=strategy_id,
                trading_mode=trading_mode,
                preview_hash=preview_hash,
                target_exposure=target_exposure,
                note=note,
                task_source=task_source,
                trigger_mode=trigger_mode,
                idempotency_key=idempotency_key,
                allow_review=allow_review,
                realtime=realtime,
            )

        prepared = await self.prepare_manual_execution(
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
            strategy_id=strategy_id,
            model_id=model_id,
            trading_mode=trading_mode,
            note=note,
        )
        task_id = f"manual_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid4().hex[:8]}"
        created_at = datetime.now(timezone.utc)
        task = await self._persist_task(
            prepared=prepared,
            task_id=task_id,
            request_payload=prepared.request_payload,
            created_at=created_at,
            task_type="manual",
            task_source="manual_page",
            trigger_mode="manual",
            strategy_snapshot=self._build_strategy_snapshot(strategy=prepared.strategy),
            initial_summary={
                "run_id": prepared.run_id,
                "model_id": prepared.model_id,
                "strategy_id": prepared.strategy_id,
                "strategy_name": prepared.strategy_name,
                "prediction_trade_date": prepared.prediction_trade_date.isoformat(),
                "trading_mode": prepared.trading_mode,
                "signal_count": int(prepared.run.get("signals_count") or 0),
            },
            initial_line=(
                f"手动执行任务已创建: run_id={prepared.run_id} "
                f"strategy={prepared.strategy_name} mode={prepared.trading_mode}"
            ),
        )
        return {
            "task_id": task_id,
            "status": "queued",
            "task": task,
        }

    async def _cancel_previous_manual_tasks(
        self,
        *,
        user_id: str,
        tenant_id: str,
        run_id: str,
        strategy_id: str,
    ) -> None:
        """新任务提交前，取消同 run_id+strategy_id 的历史任务并删除其 pending 订单。
        只删除尚未提交到券商的订单（status=pending），已提交/成交的订单保留审计记录。
        """
        try:
            async with get_session() as db:
                # 1. 查询同 run_id + strategy_id 的历史任务（所有状态）
                rows = await db.execute(
                    text("""
                        SELECT task_id, status
                        FROM trade_manual_execution_tasks
                        WHERE user_id = :user_id
                          AND tenant_id = :tenant_id
                          AND run_id = :run_id
                          AND strategy_id = :strategy_id
                    """),
                    {
                        "user_id": user_id,
                        "tenant_id": tenant_id,
                        "run_id": run_id,
                        "strategy_id": strategy_id,
                    },
                )
                prev_tasks = rows.fetchall()
                if not prev_tasks:
                    return

                prev_task_ids = [str(r[0]) for r in prev_tasks]
                non_terminal = [
                    str(r[0])
                    for r in prev_tasks
                    if str(r[1] or "") not in {"completed", "failed", "cancelled"}
                ]

                # 2. 取消非终态历史任务
                if non_terminal:
                    await db.execute(
                        text("""
                            UPDATE trade_manual_execution_tasks
                            SET status = 'cancelled', stage = 'cancelled',
                                error_stage = 'cancelled',
                                error_message = '已被新提交任务自动取消'
                            WHERE task_id = ANY(:ids)
                        """),
                        {"ids": non_terminal},
                    )

                # 3. 删除历史任务的 pending 订单（client_order_id 以 manual- 开头，确保只删手动任务单）
                # 保留已提交/成交订单的审计记录
                prefix_conditions = " OR ".join(
                    [
                        f"client_order_id LIKE :prefix_{i}"
                        for i in range(len(prev_task_ids))
                    ]
                )
                prefix_params = {
                    f"prefix_{i}": f"manual-{tid[-8:]}%"
                    for i, tid in enumerate(prev_task_ids)
                }
                await db.execute(
                    text(f"""
                        DELETE FROM orders
                        WHERE user_id = :user_id
                          AND tenant_id = :tenant_id
                          AND status = 'pending'
                          AND ({prefix_conditions})
                    """),
                    {"user_id": user_id, "tenant_id": tenant_id, **prefix_params},
                )

                await db.commit()
                logger.info(
                    "清理历史手动任务: user=%s run_id=%s strategy_id=%s "
                    "cancelled=%d total_prev=%d",
                    user_id,
                    run_id,
                    strategy_id,
                    len(non_terminal),
                    len(prev_task_ids),
                )
        except Exception as exc:
            # 清理失败不阻断新任务创建，只记录警告
            logger.warning("清理历史手动任务失败（不影响新任务）: %s", exc)

    async def submit_execution_plan(
        self,
        *,
        tenant_id: str,
        user_id: str,
        model_id: str,
        run_id: str,
        strategy_id: str,
        trading_mode: Any,
        preview_hash: str,
        target_exposure: float | None = None,
        note: str | None = None,
        task_source: str = "manual_page",
        trigger_mode: str = "manual",
        idempotency_key: str | None = None,
        allow_review: bool = True,
        realtime: bool = True,
    ) -> dict[str, Any]:
        from backend.services.live_trading.services.smart_decision_service import (
            SmartDecisionError,
            smart_decision_service,
        )

        idem_key = str(idempotency_key or "").strip() or None
        if idem_key:
            existing = await manual_execution_persistence.get_task_by_idempotency_key(
                tenant_id=tenant_id, user_id=user_id, idempotency_key=idem_key
            )
            if existing:
                existing_status = str(existing.get("status") or "")
                if existing_status not in {"failed", "cancelled"}:
                    existing_plan = (existing.get("request_json") or {}).get("execution_plan") or {}
                    return {
                        "task_id": existing.get("task_id"),
                        "status": existing_status or "queued",
                        "task": existing,
                        "preview_summary": existing_plan.get("summary") or {},
                        "deduped": True,
                    }
                idem_key = f"{idem_key}:{uuid4().hex[:6]}"

        # 服务端闸门复核：用服务端行情/环境/配置重算预案（比对 preview_hash）
        # 并评估闸门；HOLD 一律拒绝，REVIEW 仅允许人工提交（allow_review）。
        try:
            gate = await smart_decision_service.verify_submission(
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=model_id,
                run_id=run_id,
                strategy_id=strategy_id,
                trading_mode=trading_mode,
                target_exposure=target_exposure,
                preview_hash=preview_hash,
                allow_review=allow_review,
                realtime=realtime,
            )
        except SmartDecisionError as exc:
            status_code = 409 if exc.code in {"gate_blocked", "preview_stale"} else 400
            raise HTTPException(status_code=status_code, detail=exc.message) from exc
        preview = gate["preview"]

        prepared = await self.prepare_manual_execution(
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
            strategy_id=strategy_id,
            model_id=model_id,
            trading_mode=trading_mode,
            note=note,
        )
        task_id = f"manual_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid4().hex[:8]}"
        created_at = datetime.now(timezone.utc)
        preview_summary = preview.get("summary") or {}
        request_payload = {
            **prepared.request_payload,
            "preview_hash": preview_hash,
            "execution_plan": {
                "sell_orders": preview.get("sell_orders") or [],
                "buy_orders": preview.get("buy_orders") or [],
                "skipped_items": preview.get("skipped_items") or [],
                "summary": preview_summary,
            },
        }

        # 新任务下达前清理同用户同 run_id+strategy_id 的历史任务及其 pending 订单
        await self._cancel_previous_manual_tasks(
            user_id=prepared.user_id,
            tenant_id=prepared.tenant_id,
            run_id=prepared.run_id,
            strategy_id=prepared.strategy_id,
        )

        task = await self._persist_task(
            prepared=prepared,
            task_id=task_id,
            request_payload=request_payload,
            created_at=created_at,
            task_type="manual",
            task_source=task_source,
            trigger_mode=trigger_mode,
            strategy_snapshot=self._build_strategy_snapshot(strategy=prepared.strategy),
            idempotency_key=idem_key,
            initial_summary={
                "run_id": prepared.run_id,
                "model_id": prepared.model_id,
                "strategy_id": prepared.strategy_id,
                "strategy_name": prepared.strategy_name,
                "prediction_trade_date": prepared.prediction_trade_date.isoformat(),
                "trading_mode": prepared.trading_mode,
                "preview_summary": preview_summary,
                "signal_count": _to_int(
                    preview_summary.get("signal_count"),
                    int(prepared.run.get("signals_count") or 0),
                ),
                "buy_order_count": _to_int(preview_summary.get("buy_order_count"), 0),
                "sell_order_count": _to_int(preview_summary.get("sell_order_count"), 0),
            },
            initial_line=(
                f"调仓预案已确认并创建执行任务: run_id={prepared.run_id} "
                f"strategy={prepared.strategy_name} "
                f"buy={_to_int(preview_summary.get('buy_order_count'), 0)} "
                f"sell={_to_int(preview_summary.get('sell_order_count'), 0)}"
            ),
        )
        return {
            "task_id": task_id,
            "status": "queued",
            "task": task,
            "preview_summary": preview_summary,
        }

    async def submit_robot_plan(
        self,
        *,
        tenant_id: str,
        user_id: str,
        model_id: str,
        run_id: str,
        strategy_id: str,
        trading_mode: Any,
        sell_orders: list[dict[str, Any]],
        buy_orders: list[dict[str, Any]],
        skipped_items: list[dict[str, Any]] | None = None,
        plan_meta: dict[str, Any] | None = None,
        note: str | None = None,
        task_source: str = "smart_decision_robot",
        trigger_mode: str = "auto",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """提交机器人生成的执行计划（服务端已按目标组合与风控约束算好持仓差量）。

        与 ``submit_execution_plan`` 的差别：不再按推理 top-K 重算预案，
        直接落库给定的 sell_orders/buy_orders，保留幂等键去重与任务执行链路。
        """
        idem_key = str(idempotency_key or "").strip() or None
        if idem_key:
            existing = await manual_execution_persistence.get_task_by_idempotency_key(
                tenant_id=tenant_id, user_id=user_id, idempotency_key=idem_key
            )
            if existing:
                existing_status = str(existing.get("status") or "")
                if existing_status not in {"failed", "cancelled"}:
                    existing_plan = (existing.get("request_json") or {}).get("execution_plan") or {}
                    return {
                        "task_id": existing.get("task_id"),
                        "status": existing_status or "queued",
                        "task": existing,
                        "preview_summary": existing_plan.get("summary") or {},
                        "deduped": True,
                    }
                idem_key = f"{idem_key}:{uuid4().hex[:6]}"

        prepared = await self.prepare_manual_execution(
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
            strategy_id=strategy_id,
            model_id=model_id,
            trading_mode=trading_mode,
            note=note,
        )
        meta = dict(plan_meta or {})
        meta.setdefault("preview_hash", hashlib.sha256(_stable_json(meta).encode("utf-8")).hexdigest())
        meta["robot"] = True
        summary = dict(meta.get("summary") or {})
        summary.setdefault("sell_order_count", len(sell_orders))
        summary.setdefault("buy_order_count", len(buy_orders))
        summary.setdefault("skipped_count", len(skipped_items or []))
        summary.setdefault(
            "estimated_buy_amount",
            round(sum(_to_float(o.get("estimated_notional"), 0.0) for o in buy_orders), 2),
        )
        summary.setdefault(
            "estimated_sell_amount",
            round(sum(_to_float(o.get("estimated_notional"), 0.0) for o in sell_orders), 2),
        )
        task_id = f"manual_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid4().hex[:8]}"
        created_at = datetime.now(timezone.utc)
        request_payload = {
            **prepared.request_payload,
            "preview_hash": meta["preview_hash"],
            "robot_meta": meta,
            "execution_plan": {
                "sell_orders": sell_orders or [],
                "buy_orders": buy_orders or [],
                "skipped_items": skipped_items or [],
                "summary": summary,
            },
        }
        await self._cancel_previous_manual_tasks(
            user_id=prepared.user_id,
            tenant_id=prepared.tenant_id,
            run_id=prepared.run_id,
            strategy_id=prepared.strategy_id,
        )
        task = await self._persist_task(
            prepared=prepared,
            task_id=task_id,
            request_payload=request_payload,
            created_at=created_at,
            task_type="manual",
            task_source=task_source,
            trigger_mode=trigger_mode,
            trigger_context={"robot": meta},
            strategy_snapshot=self._build_strategy_snapshot(strategy=prepared.strategy),
            idempotency_key=idem_key,
            initial_summary={
                "run_id": prepared.run_id,
                "model_id": prepared.model_id,
                "strategy_id": prepared.strategy_id,
                "strategy_name": prepared.strategy_name,
                "prediction_trade_date": prepared.prediction_trade_date.isoformat(),
                "trading_mode": prepared.trading_mode,
                "robot_meta": meta,
                "preview_summary": summary,
                "signal_count": int(prepared.run.get("signals_count") or 0),
                "buy_order_count": _to_int(summary.get("buy_order_count"), 0),
                "sell_order_count": _to_int(summary.get("sell_order_count"), 0),
                "estimated_buy_amount": _to_float(summary.get("estimated_buy_amount"), 0.0),
                "estimated_sell_amount": _to_float(summary.get("estimated_sell_amount"), 0.0),
            },
            initial_line=(
                f"机器人任务已创建: run_id={prepared.run_id} strategy={prepared.strategy_name} "
                f"buy={len(buy_orders)} sell={len(sell_orders)} "
                f"purpose={meta.get('purpose')}"
            ),
        )
        return {
            "task_id": task_id,
            "status": "queued",
            "task": task,
            "preview_summary": summary,
        }

    async def list_tasks(
        self,
        *,
        tenant_id: str,
        user_id: str,
        limit: int = 20,
        task_type: str | None = None,
        task_source: str | None = None,
        active_runtime_id: str | None = None,
    ) -> dict[str, Any]:
        items = await manual_execution_persistence.list_tasks(
            tenant_id=tenant_id,
            user_id=user_id,
            limit=limit,
            task_type=task_type,
            task_source=task_source,
            parent_runtime_id=active_runtime_id,
        )
        return {
            "items": items,
            "total": len(items),
            "limit": limit,
        }

    async def get_latest_hosted_task(
        self,
        *,
        tenant_id: str,
        user_id: str,
        active_runtime_id: str | None = None,
        task_type: str = "hosted",
    ) -> dict[str, Any] | None:
        items = await manual_execution_persistence.list_tasks(
            tenant_id=tenant_id,
            user_id=user_id,
            limit=1,
            task_type=task_type,
            parent_runtime_id=active_runtime_id,
        )
        if items:
            return items[0]
        if active_runtime_id:
            fallback = await manual_execution_persistence.list_tasks(
                tenant_id=tenant_id,
                user_id=user_id,
                limit=1,
                task_type=task_type,
            )
            return fallback[0] if fallback else None
        return None

    async def create_hosted_task(
        self,
        *,
        tenant_id: str,
        user_id: str,
        run_id: str | None = None,
        strategy_id: str,
        trading_mode: Any,
        execution_config: dict[str, Any] | None = None,
        live_trade_config: dict[str, Any] | None = None,
        trigger_context: dict[str, Any] | None = None,
        parent_runtime_id: str | None = None,
        note: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        tenant = (tenant_id or "").strip() or "default"
        uid = str(user_id or "").strip()
        sid = str(strategy_id or "").strip()
        mode = _normalize_trading_mode(trading_mode)
        provided_task_id = str(task_id or "").strip()
        if provided_task_id:
            existing_task = await manual_execution_persistence.get_task_any(
                provided_task_id
            )
            if existing_task:
                return {
                    "task_id": provided_task_id,
                    "status": str(existing_task.get("status") or "completed"),
                    "task": existing_task,
                    "noop": True,
                    "duplicate": True,
                }

        hosted_status = await self.get_default_model_hosted_status(
            tenant_id=tenant, user_id=uid
        )
        if not bool(hosted_status.get("available")):
            raise HTTPException(
                status_code=409,
                detail=str(
                    hosted_status.get("message")
                    or "当前默认模型最新推理不可用于自动托管"
                ),
            )

        default_model_id = str(
            hosted_status.get("latest_default_model_id") or ""
        ).strip()
        target_horizon_days = _to_int(hosted_status.get("target_horizon_days"), 5)
        generation_start = _parse_iso_date(hosted_status.get("execution_window_start"))
        execution_deadline = _parse_iso_date(hosted_status.get("execution_window_end"))
        latest_run_id = str(hosted_status.get("latest_run_id") or "").strip()
        task_id = (
            provided_task_id
            or f"hosted_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid4().hex[:8]}"
        )

        prepared = await self.prepare_manual_execution(
            tenant_id=tenant,
            user_id=uid,
            run_id=latest_run_id,
            strategy_id=sid,
            model_id=default_model_id,
            trading_mode=mode,
            note=note,
        )
        if prepared.trading_mode == "SIMULATION":
            # 模拟盘托管任务读模拟账户快照，与手动任务预览口径一致；
            # 实盘快照（QMT 上报）仅 REAL/SHADOW 模式需要。
            latest_snapshot = await self._load_simulation_account_snapshot(
                tenant_id=prepared.tenant_id,
                user_id=prepared.user_id,
            )
            if not latest_snapshot:
                raise HTTPException(
                    status_code=400,
                    detail="未检测到模拟账户，请先在模拟盘页面初始化账户",
                )
        else:
            latest_snapshot = await self._load_latest_account_snapshot(
                tenant_id=prepared.tenant_id,
                user_id=prepared.user_id,
            )
            if not latest_snapshot:
                raise HTTPException(
                    status_code=400,
                    detail="未检测到最新实盘账户快照，请先确认 QMT Agent 已上报账户数据",
                )
        normalized_signals = await self._load_signal_rows(
            tenant_id=prepared.tenant_id,
            user_id=prepared.user_id,
            run_id=prepared.run_id,
            model_id=prepared.model_id,
            data_trade_date=prepared.run.get("data_trade_date"),
            pool_id=_resolve_pool_id_from_prepared(prepared),
        )
        strategy_params = _normalize_strategy_params(prepared.strategy)
        execution_plan = _build_execution_plan_from_signals(
            signal_rows=normalized_signals,
            strategy_params=strategy_params,
            account_snapshot=latest_snapshot,
            trade_date=prepared.prediction_trade_date,
        )
        created_at = datetime.now(timezone.utc)
        plan_summary = execution_plan.get("summary") or {}
        request_payload = {
            **prepared.request_payload,
            "signals": normalized_signals,
            "trigger_context": trigger_context or {},
            "execution_plan": execution_plan,
            "note": note,
            "source_run_id": prepared.run_id,
            "target_horizon_days": target_horizon_days,
            "execution_window": {
                "start": generation_start.isoformat(),
                "end": execution_deadline.isoformat(),
            },
        }
        strategy_snapshot = self._build_strategy_snapshot(
            strategy=prepared.strategy,
            execution_config=execution_config,
            live_trade_config=live_trade_config,
        )
        actionable_orders = list(execution_plan.get("sell_orders") or []) + list(
            execution_plan.get("buy_orders") or []
        )
        common_summary = {
            "task_type": "hosted",
            "task_source": "hosted_runner",
            "trigger_mode": "schedule",
            "run_id": prepared.run_id,
            "model_id": prepared.model_id,
            "strategy_id": prepared.strategy_id,
            "strategy_name": prepared.strategy_name,
            "prediction_trade_date": prepared.prediction_trade_date.isoformat(),
            "trading_mode": prepared.trading_mode,
            "trigger_context": trigger_context or {},
            "preview_summary": plan_summary,
            "signal_count": _to_int(
                plan_summary.get("signal_count"), len(normalized_signals)
            ),
            "buy_order_count": _to_int(plan_summary.get("buy_order_count"), 0),
            "sell_order_count": _to_int(plan_summary.get("sell_order_count"), 0),
            "skipped_count": _to_int(plan_summary.get("skipped_count"), 0),
            "target_horizon_days": target_horizon_days,
            "execution_window_start": generation_start.isoformat(),
            "execution_window_end": execution_deadline.isoformat(),
            "latest_default_model_id": default_model_id,
        }
        if not actionable_orders:
            result_payload = {
                "success": True,
                "task_id": task_id,
                "run_id": prepared.run_id,
                "model_id": prepared.model_id,
                "strategy_id": prepared.strategy_id,
                "strategy_name": prepared.strategy_name,
                "prediction_trade_date": prepared.prediction_trade_date.isoformat(),
                "trading_mode": prepared.trading_mode,
                "signal_count": _to_int(
                    plan_summary.get("signal_count"), len(normalized_signals)
                ),
                "order_count": 0,
                "success_count": 0,
                "failed_count": 0,
                "noop": True,
                "preview_summary": plan_summary,
                "stage_label": _stage_label("completed"),
            }
            task = await self._persist_task(
                prepared=prepared,
                task_id=task_id,
                request_payload=request_payload,
                created_at=created_at,
                task_type="hosted",
                task_source="hosted_runner",
                trigger_mode="schedule",
                trigger_context=trigger_context,
                strategy_snapshot=strategy_snapshot,
                parent_runtime_id=parent_runtime_id,
                initial_summary=common_summary,
                initial_line=(
                    f"自动托管任务已创建但本轮无可执行委托: run_id={prepared.run_id} "
                    f"strategy={prepared.strategy_name}"
                ),
                status="completed",
                stage="completed",
                result_payload=result_payload,
                progress=100,
            )
            return {
                "task_id": task_id,
                "status": "completed",
                "task": task,
                "noop": True,
            }

        task = await self._persist_task(
            prepared=prepared,
            task_id=task_id,
            request_payload=request_payload,
            created_at=created_at,
            task_type="hosted",
            task_source="hosted_runner",
            trigger_mode="schedule",
            trigger_context=trigger_context,
            strategy_snapshot=strategy_snapshot,
            parent_runtime_id=parent_runtime_id,
            initial_summary=common_summary,
            initial_line=(
                f"自动托管任务已创建: run_id={prepared.run_id} strategy={prepared.strategy_name} "
                f"buy={_to_int(plan_summary.get('buy_order_count'), 0)} "
                f"sell={_to_int(plan_summary.get('sell_order_count'), 0)}"
            ),
        )
        return {"task_id": task_id, "status": "queued", "task": task, "noop": False}

    async def clear_history(self, *, tenant_id: str, user_id: str) -> dict[str, Any]:
        """清除该用户的所有手动执行历史。"""
        count = await manual_execution_persistence.clear_tasks(
            tenant_id=tenant_id, user_id=user_id
        )
        logger.info(
            "[%s:%s] Cleared %d manual execution tasks", tenant_id, user_id, count
        )
        return {"cleared_count": count}

    async def get_task(
        self, *, tenant_id: str, user_id: str, task_id: str
    ) -> dict[str, Any] | None:
        return await manual_execution_persistence.get_task(
            task_id, user_id=user_id, tenant_id=tenant_id
        )

    async def get_logs(
        self,
        *,
        tenant_id: str,
        user_id: str,
        task_id: str,
        after_id: str = "0-0",
        limit: int = 200,
    ) -> dict[str, Any]:
        task = await manual_execution_persistence.get_task(
            task_id, user_id=user_id, tenant_id=tenant_id
        )
        if not task:
            raise HTTPException(status_code=404, detail="手动执行任务不存在")
        data = manual_execution_log_stream.fetch_entries(
            task_id, after_id=after_id, limit=limit
        )
        data["task"] = task
        return data

    async def process_task(self, task: dict[str, Any]) -> None:
        task_id = str(task.get("task_id") or "").strip()
        tenant_id = str(task.get("tenant_id") or "default").strip() or "default"
        user_id = str(task.get("user_id") or "").strip()
        if not task_id or not user_id:
            return

        status = str(task.get("status") or "")
        if status not in {"queued", "validating", "dispatching", "running"}:
            return

        request_json = task.get("request_json") or {}
        task_type = str(task.get("task_type") or "manual").strip().lower()
        task_label = self._build_task_label(task_type)
        run_id = str(task.get("run_id") or request_json.get("run_id") or "").strip()
        strategy_id = str(
            task.get("strategy_id") or request_json.get("strategy_id") or ""
        ).strip()
        trading_mode = _normalize_trading_mode(
            task.get("trading_mode") or request_json.get("trading_mode") or "REAL"
        )

        manual_execution_log_stream.update_state(
            task_id=task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            stage="validating",
            status="validating",
            progress=0,
            signal_count=int(task.get("signal_count") or 0),
            order_count=int(task.get("order_count") or 0),
            success_count=int(task.get("success_count") or 0),
            failed_count=int(task.get("failed_count") or 0),
            summary=request_json,
        )
        manual_execution_log_stream.append_log(
            task_id=task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            level="info",
            stage="validating",
            status="validating",
            line=f"开始验证{task_label}: run_id={run_id}, strategy_id={strategy_id}, mode={trading_mode}",
        )

        try:
            prepared = await self.prepare_manual_execution(
                tenant_id=tenant_id,
                user_id=user_id,
                run_id=run_id,
                strategy_id=strategy_id,
                trading_mode=trading_mode,
                note=request_json.get("note"),
            )
        except HTTPException as exc:
            await manual_execution_persistence.update_task(
                task_id=task_id,
                status="failed",
                stage="validating",
                error_stage="validating",
                error_message=str(exc.detail or exc),
                result_payload={
                    "success": False,
                    "stage": "validating",
                    "stage_label": _stage_label("validating"),
                    "error_stage": "validating",
                    "error_stage_label": _error_stage_label("validating"),
                    "error": str(exc.detail or exc),
                },
            )
            manual_execution_log_stream.append_log(
                task_id=task_id,
                tenant_id=tenant_id,
                user_id=user_id,
                level="error",
                stage="validating",
                status="failed",
                line=f"任务验证失败: {exc.detail}",
            )
            manual_execution_log_stream.update_state(
                task_id=task_id,
                tenant_id=tenant_id,
                user_id=user_id,
                stage="validating",
                status="failed",
                error_stage="validating",
                error_message=str(exc.detail or exc),
            )
            return

        async with get_session() as db:
            if trading_mode == "REAL":
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="validating",
                    line="[链路诊断] 正在检查活跃实盘组合...",
                )

                stmt = (
                    select(Portfolio)
                    .where(
                        and_(
                            Portfolio.tenant_id == tenant_id,
                            Portfolio.user_id == user_id,
                            Portfolio.status == "active",
                            Portfolio.is_deleted.is_(False),
                        )
                    )
                    .order_by(Portfolio.updated_at.desc())
                    .limit(1)
                )
                portfolio = (await db.execute(stmt)).scalar_one_or_none()
                if not portfolio:
                    error_msg = "当前未发现可用的实盘组合，请先启动实盘策略或完成组合初始化"
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="error",
                        stage="validating",
                        line=error_msg,
                    )
                    await manual_execution_persistence.update_task(
                        task_id=task_id,
                        status="failed",
                        stage="validating",
                        error_stage="portfolio_lookup",
                        error_message=error_msg,
                    )
                    return
            else:
                # 模拟模式：使用模拟账户，无需实盘组合
                sim_snapshot = await self._load_simulation_account_snapshot(
                    tenant_id=tenant_id,
                    user_id=user_id,
                )
                if not sim_snapshot:
                    error_msg = "未检测到模拟账户，请先启动模拟盘完成账户初始化"
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="error",
                        stage="validating",
                        line=error_msg,
                    )
                    await manual_execution_persistence.update_task(
                        task_id=task_id,
                        status="failed",
                        stage="validating",
                        error_stage="portfolio_lookup",
                        error_message=error_msg,
                    )
                    return
                portfolio = None

            if portfolio is not None:
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="validating",
                    line=f"[链路诊断] 发现活跃组合: {portfolio.name} (ID: {portfolio.id})",
                )
            else:
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="validating",
                    line="[链路诊断] 模拟模式使用模拟账户，跳过实盘组合检查",
                )

            execution_plan = (
                request_json.get("execution_plan")
                if isinstance(request_json.get("execution_plan"), dict)
                else None
            )
            if not execution_plan:
                if trading_mode == "REAL":
                    async with get_session(read_only=True) as account_session:
                        from backend.services.live_trading.routers.real_trading_utils import (
                            _fetch_latest_real_account_snapshot,
                        )

                        latest_snapshot = await _fetch_latest_real_account_snapshot(
                            account_session,
                            tenant_id=tenant_id,
                            user_id=user_id,
                        )
                else:
                    latest_snapshot = await self._load_simulation_account_snapshot(
                        tenant_id=tenant_id,
                        user_id=user_id,
                    )
                if not latest_snapshot:
                    error_msg = (
                        "未检测到最新实盘账户快照，请先确认 QMT Agent 已上报账户数据"
                        if trading_mode == "REAL"
                        else "未检测到模拟账户，请先启动模拟盘完成账户初始化"
                    )
                    await manual_execution_persistence.update_task(
                        task_id=task_id,
                        status="failed",
                        stage="validating",
                        error_stage="portfolio_lookup",
                        error_message=error_msg,
                    )
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="error",
                        stage="validating",
                        line=error_msg,
                    )
                    return
                signal_rows = await self._load_signal_rows(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    run_id=run_id,
                    model_id=prepared.model_id,
                    data_trade_date=prepared.run.get("data_trade_date"),
                    pool_id=_resolve_pool_id_from_prepared(prepared),
                )
                if not signal_rows:
                    error_msg = "推理结果无可执行信号"
                    await manual_execution_persistence.update_task(
                        task_id=task_id,
                        status="failed",
                        stage="signal_loading",
                        error_stage="signal_loading",
                        error_message=error_msg,
                    )
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="error",
                        stage="signal_loading",
                        status="failed",
                        line=error_msg,
                    )
                    return
                strategy_params = _normalize_strategy_params(prepared.strategy)
                execution_plan = _build_execution_plan_from_signals(
                    signal_rows=signal_rows,
                    strategy_params=strategy_params,
                    account_snapshot=latest_snapshot,
                    trade_date=prepared.prediction_trade_date,
                )

            sell_orders = list(execution_plan.get("sell_orders") or [])
            buy_orders = list(execution_plan.get("buy_orders") or [])
            skipped_items = list(execution_plan.get("skipped_items") or [])
            plan_summary = dict(execution_plan.get("summary") or {})
            actionable_orders = sell_orders + buy_orders
            if not actionable_orders:
                error_msg = "调仓预案无可执行委托"
                await manual_execution_persistence.update_task(
                    task_id=task_id,
                    status="failed",
                    stage="signal_loading",
                    error_stage="signal_loading",
                    error_message=error_msg,
                )
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="error",
                    stage="signal_loading",
                    status="failed",
                    line=error_msg,
                )
                return

            processed = 0
            success_count = 0
            failed_count = 0
            first_error = ""
            total = len(actionable_orders)
            submit_index = 0
            submitted_sell_orders: list[dict[str, Any]] = []
            submitted_buy_orders: list[dict[str, Any]] = []
            runtime_plan_summary = dict(plan_summary)
            from .trading_engine import TradingEngine

            trading_engine = TradingEngine(db, get_redis())

            await manual_execution_persistence.update_task(
                task_id=task_id,
                status="dispatching",
                stage="dispatching",
                signal_count=total,
                order_count=0,
                success_count=0,
                failed_count=0,
                progress=0,
            )
            manual_execution_log_stream.update_state(
                task_id=task_id,
                tenant_id=tenant_id,
                user_id=user_id,
                stage="dispatching",
                status="dispatching",
                progress=0,
                signal_count=total,
                order_count=0,
                success_count=0,
                failed_count=0,
            )

            # ─── 链路自检：Agent 连通性探测 (仅 REAL 模式必需) ──────────────────
            if trading_mode == "REAL":
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="dispatching",
                    line="[链路诊断] 正在探测 QMT Agent 连通性...",
                )
                heartbeat_key = (
                    f"trade:agent:heartbeat:{tenant_id}:{str(user_id).zfill(8)}"
                )
                redis_client = get_redis().client

                hb_raw = redis_client.get(heartbeat_key)

                if not hb_raw:
                    error_msg = f"诊断失败: QMT Agent 离线 (未发现心跳: {heartbeat_key})，请检查 Windows 端服务是否启动"
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="error",
                        stage="dispatching",
                        line=error_msg,
                    )
                    await manual_execution_persistence.update_task(
                        task_id=task_id,
                        status="failed",
                        stage="dispatching",
                        error_stage="dispatching",
                        error_message=error_msg,
                    )
                    return

                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="dispatching",
                    line="[链路诊断] QMT Agent 在线，心跳正常",
                )
                async with get_session(read_only=True) as account_session:
                    from backend.services.live_trading.routers.real_trading_utils import (
                        _fetch_latest_real_account_snapshot,
                    )

                    latest_snapshot = await _fetch_latest_real_account_snapshot(
                        account_session,
                        tenant_id=tenant_id,
                        user_id=user_id,
                    )
                if not latest_snapshot:
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="warning",
                        stage="dispatching",
                        line="[注意] 未发现 PostgreSQL 账户快照，Agent 可能尚未完成柜台初始化",
                    )
                else:
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="info",
                        stage="dispatching",
                        line="[链路诊断] PostgreSQL 账户快照已就绪，准备派发指令",
                    )

            manual_execution_log_stream.append_log(
                task_id=task_id,
                tenant_id=tenant_id,
                user_id=user_id,
                level="info",
                stage="dispatching",
                status="dispatching",
                line=(
                    f"开始派发{task_label}的调仓预案，共 {total} 条委托 "
                    f"(sell={len(sell_orders)}, buy={len(buy_orders)}, skipped={len(skipped_items)})"
                ),
            )

            async def _submit_one_order(row: dict[str, Any], index: int) -> None:
                nonlocal processed
                nonlocal success_count
                nonlocal failed_count
                nonlocal first_error
                nonlocal submitted_sell_orders
                nonlocal submitted_buy_orders

                symbol = str(row.get("symbol") or "").strip().upper()
                fusion_score = _to_float(row.get("fusion_score"), 0.0)
                expected_price = _to_float(row.get("price"), 0.0)
                reference_price = _to_float(row.get("reference_price"), 0.0)
                preview_price = (
                    expected_price if expected_price > 0 else reference_price
                )
                side = str(row.get("side") or "").strip().upper()
                trade_action = (
                    str(
                        row.get("trade_action")
                        or ("BUY_TO_OPEN" if side == "BUY" else "SELL_TO_CLOSE")
                    )
                    .strip()
                    .upper()
                )
                # 手动任务统一改为 Agent 端临门查价，再转成保护限价单送入 QMT。
                protect_price_ratio = _manual_task_agent_protect_price_ratio()
                order_type = "MARKET"
                quantity = _to_int(row.get("quantity"), 0)
                # 模拟市价单由撮合引擎按实时行情定价；预案价格仅作参考。
                order_price = 0.0 if trading_mode == "REAL" else preview_price

                order_payload = {
                    "symbol": symbol,
                    "side": side,
                    "quantity": quantity,
                    "price": order_price,
                    "client_order_id": f"manual-{task_id[-8:]}-{index:04d}",
                    "order_type": order_type,
                    "trading_mode": trading_mode,
                    "agent_price_mode": "protect_limit",
                    "protect_price_ratio": protect_price_ratio,
                    "remarks": (
                        f"manual_task={task_id} run_id={run_id} "
                        f"fusion_score={fusion_score:.6f} "
                        f"agent_price_mode=protect_limit protect_ratio={protect_price_ratio:.6f} "
                        f"preview_price={preview_price:.4f} "
                        f"reason={str(row.get('reason') or '').strip()}"
                    ),
                    "strategy_id": strategy_id,
                    "trade_action": trade_action,
                    "position_side": "LONG",
                    "is_margin_trade": False,
                }

                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="dispatching",
                    status="running",
                    progress=int((index - 1) * 100 / total),
                    line=(
                        f"[{index}/{total}] 正在提交委托: {side} {symbol} "
                        f"qty={quantity} preview={preview_price:.2f} "
                        f"agent_price_mode=protect_limit protect_ratio={protect_price_ratio:.4f}"
                    ),
                )

                try:
                    # 策略计算与下单
                    from backend.services.live_trading.services.internal_strategy_dispatcher import (
                        dispatch_internal_strategy_order,
                    )

                    result = await dispatch_internal_strategy_order(
                        order_data=order_payload,
                        user_id=user_id,
                        tenant_id=tenant_id,
                        redis=get_redis(),
                        db=db,
                    )

                    # 严格的状态判断：必须 result["status"] == "success" 且其内部 result["success"] 也是 True
                    # 针对 internal_strategy_dispatcher 的结构进行优化
                    submit_inner_res = result.get("result", {})
                    is_success = (result.get("status") == "success") and (
                        submit_inner_res.get("success") is not False
                    )

                    execution = result.get("execution")
                    order_id = result.get("order_id", "-")

                    if is_success:
                        success_count += 1
                        if side == "SELL":
                            submitted_sell_orders.append(
                                {
                                    "symbol": symbol,
                                    "client_order_id": str(
                                        order_payload.get("client_order_id") or ""
                                    ),
                                    "order_id": str(order_id or ""),
                                    "quantity": quantity,
                                }
                            )
                        elif side == "BUY":
                            submitted_buy_orders.append(
                                {
                                    "symbol": symbol,
                                    "client_order_id": str(
                                        order_payload.get("client_order_id") or ""
                                    ),
                                    "order_id": str(order_id or ""),
                                    "quantity": quantity,
                                }
                            )
                        line = f"  >> 提交完成: {symbol} | 订单ID: {order_id} | 派发类型: {execution}"
                        level = "info"
                    elif result.get("status") == "rejected":
                        failed_count += 1
                        violations = result.get("violations", [])
                        line = f"  >> [拦截] 风控拒绝: {symbol} | 原因: {violations}"
                        level = "warning"
                        if not first_error:
                            first_error = f"{symbol}: 风控拦截({violations})"
                    else:
                        failed_count += 1
                        error_detail = (
                            submit_inner_res.get("message")
                            or result.get("detail")
                            or "柜台拒绝或连接断开"
                        )
                        line = f"  >> [失败] 执行异常: {symbol} | 详情: {error_detail}"
                        level = "error"
                        if not first_error:
                            first_error = f"{symbol}: {error_detail}"

                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level=level,
                        stage="dispatching",
                        line=line,
                    )

                except Exception as e:
                    failed_count += 1
                    error_msg = (
                        f"  >> [崩溃] 处理标的 {symbol} 时发生程序异常: {str(e)}"
                    )
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="error",
                        stage="dispatching",
                        line=error_msg,
                    )
                    if not first_error:
                        first_error = str(e)

                processed = index
                progress = int((processed / max(total, 1)) * 100)

                # 实时更新进度
                if index % 5 == 0 or index == total:
                    await manual_execution_persistence.update_task(
                        task_id=task_id,
                        status="running" if index < total else "completed",
                        progress=progress,
                        order_count=index,
                        success_count=success_count,
                        failed_count=failed_count,
                    )

                # 给日志流一点喘息时间，避免瞬间冲刷
                await asyncio.sleep(0.05)

            # Phase 1: 先提交卖单
            if sell_orders:
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="dispatching",
                    status="running",
                    line=f"进入卖单执行阶段，共 {len(sell_orders)} 笔卖单",
                )
                for row in sell_orders:
                    submit_index += 1
                    await _submit_one_order(row, submit_index)

                snapshot_wait_timeout_sec = (
                    _manual_task_wait_next_account_timeout_seconds()
                )
                account_poll_interval_sec = (
                    _manual_task_account_poll_interval_seconds()
                )
                snapshot_wait_seconds = 0

                baseline_snapshot = (
                    await self._load_latest_account_snapshot(
                        tenant_id=tenant_id,
                        user_id=user_id,
                    )
                    if trading_mode == "REAL"
                    else await self._load_simulation_account_snapshot(
                        tenant_id=tenant_id,
                        user_id=user_id,
                    )
                )
                baseline_snapshot_at = _parse_iso_datetime(
                    (baseline_snapshot or {}).get("snapshot_at")
                )
                next_snapshot: dict[str, Any] | None = baseline_snapshot

                if submitted_sell_orders and trading_mode == "REAL":
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="info",
                        stage="dispatching",
                        status="running",
                        line=(
                            "卖单提交完成，等待下一次账户上报："
                            f"submitted={len(submitted_sell_orders)}，"
                            f"timeout={snapshot_wait_timeout_sec}s，"
                            f"poll={account_poll_interval_sec:.1f}s"
                        ),
                    )
                    loop = asyncio.get_running_loop()
                    start_ts = loop.time()
                    deadline_ts = start_ts + float(snapshot_wait_timeout_sec)
                    last_log_elapsed = -1

                    while True:
                        now_ts = loop.time()
                        elapsed = int(now_ts - start_ts)
                        if now_ts >= deadline_ts:
                            error_msg = (
                                "等待账户上报超时，已终止买单阶段："
                                f"timeout={snapshot_wait_timeout_sec}s"
                            )
                            manual_execution_log_stream.append_log(
                                task_id=task_id,
                                tenant_id=tenant_id,
                                user_id=user_id,
                                level="error",
                                stage="dispatching",
                                status="failed",
                                line=error_msg,
                            )
                            await manual_execution_persistence.update_task(
                                task_id=task_id,
                                status="failed",
                                stage="dispatching",
                                error_stage="account_snapshot_wait",
                                error_message=error_msg,
                                result_payload={
                                    "success": False,
                                    "task_id": task_id,
                                    "task_type": task_type,
                                    "run_id": run_id,
                                    "model_id": prepared.model_id,
                                    "strategy_id": strategy_id,
                                    "strategy_name": prepared.strategy_name,
                                    "stage": "dispatching",
                                    "stage_label": _stage_label("dispatching"),
                                    "error_stage": "account_snapshot_wait",
                                    "error_stage_label": "等待账户上报",
                                    "error": error_msg,
                                    "preview_summary": {
                                        **runtime_plan_summary,
                                        "snapshot_wait_timeout_seconds": snapshot_wait_timeout_sec,
                                        "snapshot_wait_seconds": elapsed,
                                        "account_poll_interval_seconds": account_poll_interval_sec,
                                    },
                                },
                            )
                            manual_execution_log_stream.update_state(
                                task_id=task_id,
                                tenant_id=tenant_id,
                                user_id=user_id,
                                stage="dispatching",
                                status="failed",
                                error_stage="account_snapshot_wait",
                                error_message=error_msg,
                            )
                            return

                        latest_snapshot = await self._load_latest_account_snapshot(
                            tenant_id=tenant_id,
                            user_id=user_id,
                        )
                        latest_snapshot_at = _parse_iso_datetime(
                            (latest_snapshot or {}).get("snapshot_at")
                        )
                        has_next_snapshot = (
                            latest_snapshot is not None
                            and latest_snapshot_at is not None
                            and (
                                baseline_snapshot_at is None
                                or latest_snapshot_at > baseline_snapshot_at
                            )
                        )
                        if has_next_snapshot:
                            snapshot_wait_seconds = elapsed
                            next_snapshot = latest_snapshot
                            manual_execution_log_stream.append_log(
                                task_id=task_id,
                                tenant_id=tenant_id,
                                user_id=user_id,
                                level="info",
                                stage="dispatching",
                                status="running",
                                line=(
                                    "已检测到下一次账户上报："
                                    f"wait={snapshot_wait_seconds}s，"
                                    f"snapshot_at={latest_snapshot.get('snapshot_at')}"
                                ),
                            )
                            break

                        if elapsed // 15 > last_log_elapsed:
                            last_log_elapsed = elapsed // 15
                            manual_execution_log_stream.append_log(
                                task_id=task_id,
                                tenant_id=tenant_id,
                                user_id=user_id,
                                level="info",
                                stage="dispatching",
                                status="running",
                                line=(
                                    "等待账户上报中："
                                    f"elapsed={elapsed}s，"
                                    f"baseline_snapshot_at={str((baseline_snapshot or {}).get('snapshot_at') or '-')}"
                                ),
                            )

                        await asyncio.sleep(
                            min(
                                account_poll_interval_sec,
                                max(0.2, deadline_ts - now_ts),
                            )
                        )
                else:
                    if trading_mode == "SIMULATION" and submitted_sell_orders:
                        # 模拟模式：卖单已即时写入模拟账户，无需等待 QMT 上报，
                        # 直接重新读取模拟账户快照作为买单重算基准。
                        sim_after_sell = await self._load_simulation_account_snapshot(
                            tenant_id=tenant_id,
                            user_id=user_id,
                        )
                        if sim_after_sell:
                            next_snapshot = sim_after_sell
                            manual_execution_log_stream.append_log(
                                task_id=task_id,
                                tenant_id=tenant_id,
                                user_id=user_id,
                                level="info",
                                stage="dispatching",
                                status="running",
                                line=(
                                    "模拟成交已生效，使用最新模拟账户快照继续买单阶段"
                                    f"（available_cash={_to_float(sim_after_sell.get('available_cash'), 0.0):.2f}）"
                                ),
                            )
                    elif not submitted_sell_orders:
                        manual_execution_log_stream.append_log(
                            task_id=task_id,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            level="warning",
                            stage="dispatching",
                            status="running",
                            line="卖单阶段未产生成功提交的卖单，使用当前账户快照继续买单阶段",
                        )

                if not next_snapshot:
                    error_msg = "未获取到可用账户快照，无法继续买单重算"
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="error",
                        stage="dispatching",
                        status="failed",
                        line=error_msg,
                    )
                    await manual_execution_persistence.update_task(
                        task_id=task_id,
                        status="failed",
                        stage="dispatching",
                        error_stage="account_snapshot_wait",
                        error_message=error_msg,
                    )
                    manual_execution_log_stream.update_state(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        stage="dispatching",
                        status="failed",
                        error_stage="account_snapshot_wait",
                        error_message=error_msg,
                    )
                    return

                buy_budget_from_snapshot = _to_float(
                    next_snapshot.get("available_cash") or next_snapshot.get("cash"),
                    0.0,
                )
                recalculated_buy_orders, buy_skipped_items, buy_remaining_cash = _rebuild_buy_orders_with_budget(
                    buy_orders=buy_orders,
                    buy_budget=buy_budget_from_snapshot,
                )
                if buy_skipped_items:
                    skipped_items.extend(buy_skipped_items)
                    manual_execution_log_stream.append_log(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        level="warning",
                        stage="dispatching",
                        status="running",
                        line=f"买单重算后新增跳过 {len(buy_skipped_items)} 笔（资金不足或缺少行情）",
                    )
                buy_orders = recalculated_buy_orders

                runtime_plan_summary.update(
                    {
                        "execution_phase": "sell_snapshot_poll_buy",
                        "sell_order_count": len(sell_orders),
                        "buy_order_count": len(buy_orders),
                        "skipped_count": len(skipped_items),
                        "sell_submitted_count": len(submitted_sell_orders),
                        "snapshot_wait_timeout_seconds": snapshot_wait_timeout_sec,
                        "account_poll_interval_seconds": account_poll_interval_sec,
                        "snapshot_wait_seconds": snapshot_wait_seconds,
                        "baseline_snapshot_at": (baseline_snapshot or {}).get("snapshot_at"),
                        "used_snapshot_at": (next_snapshot or {}).get("snapshot_at"),
                        "buy_budget_from_snapshot": round(buy_budget_from_snapshot, 2),
                        "estimated_remaining_cash": round(buy_remaining_cash, 2),
                    }
                )

                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="dispatching",
                    status="running",
                    line=(
                        "使用最新可用资金重算买单："
                        f"buy_budget={buy_budget_from_snapshot:.2f}，"
                        f"buy_orders={len(buy_orders)}"
                    ),
                )
            else:
                runtime_plan_summary.update(
                    {
                        "execution_phase": "buy_only",
                        "sell_order_count": 0,
                        "buy_order_count": len(buy_orders),
                        "skipped_count": len(skipped_items),
                    }
                )
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="dispatching",
                    status="running",
                    line="本次预案无卖单，直接进入买单阶段",
                )

            # Phase 2: 提交买单（若存在）
            if buy_orders:
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="dispatching",
                    status="running",
                    line=f"进入买单执行阶段，共 {len(buy_orders)} 笔买单",
                )
                for row in buy_orders:
                    submit_index += 1
                    await _submit_one_order(row, submit_index)
            else:
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="warning",
                    stage="dispatching",
                    status="running",
                    line="买单阶段无可执行委托（可能因卖单未成交释放资金）",
                )

            buy_cancel_timeout_sec = _manual_task_buy_cancel_timeout_seconds()
            buy_cancel_requested_count = 0
            buy_cancel_targets: list[dict[str, Any]] = []
            if submitted_buy_orders and trading_mode == "REAL":
                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="dispatching",
                    status="running",
                    line=(
                        "买单已提交，进入超时撤单观察窗："
                        f"submitted={len(submitted_buy_orders)}，timeout={buy_cancel_timeout_sec}s"
                    ),
                )
                await asyncio.sleep(float(buy_cancel_timeout_sec))

                buy_client_ids = [
                    str(item.get("client_order_id") or "")
                    for item in submitted_buy_orders
                    if str(item.get("client_order_id") or "")
                ]
                if buy_client_ids:
                    buy_order_rows = (
                        await db.execute(
                            select(Order).where(
                                and_(
                                    Order.tenant_id == tenant_id,
                                    Order.user_id == str(user_id),
                                    Order.client_order_id.in_(buy_client_ids),
                                )
                            )
                        )
                    ).scalars().all()
                    order_map = {
                        str(getattr(order, "client_order_id", "") or ""): order
                        for order in buy_order_rows
                    }
                    for item in submitted_buy_orders:
                        client_order_id = str(item.get("client_order_id") or "")
                        order = order_map.get(client_order_id)
                        if not order:
                            continue
                        status_text = _order_status_text(getattr(order, "status", ""))
                        if not _should_request_cancel_for_buy_status(status_text):
                            continue
                        cancelled = await trading_engine.cancel_order_execution(order)
                        if not cancelled:
                            continue
                        buy_cancel_requested_count += 1
                        buy_cancel_targets.append(
                            {
                                "symbol": str(getattr(order, "symbol", "") or ""),
                                "order_id": str(getattr(order, "order_id", "") or ""),
                                "client_order_id": client_order_id,
                                "status_before_cancel": status_text,
                            }
                        )

                manual_execution_log_stream.append_log(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    level="info",
                    stage="dispatching",
                    status="running",
                    line=(
                        "超时撤单统计："
                        f"submitted_buy={len(submitted_buy_orders)}，"
                        f"cancel_requested={buy_cancel_requested_count}"
                    ),
                )

            runtime_plan_summary.update(
                {
                    "buy_cancel_timeout_seconds": buy_cancel_timeout_sec,
                    "buy_cancel_requested_count": buy_cancel_requested_count,
                    "buy_cancel_targets": buy_cancel_targets,
                }
            )

            plan_summary = runtime_plan_summary

            result_payload = {
                "success": failed_count == 0,
                "task_id": task_id,
                "task_type": task_type,
                "run_id": run_id,
                "model_id": prepared.model_id,
                "strategy_id": strategy_id,
                "strategy_name": prepared.strategy_name,
                "prediction_trade_date": prepared.prediction_trade_date.isoformat(),
                "trading_mode": trading_mode,
                "signal_count": total,
                "order_count": processed,
                "success_count": success_count,
                "failed_count": failed_count,
                "first_error": first_error or None,
                "preview_summary": plan_summary,
                "stage_label": _stage_label("completed"),
            }
            await manual_execution_persistence.update_task(
                task_id=task_id,
                status="completed",
                stage="completed",
                signal_count=total,
                order_count=processed,
                success_count=success_count,
                failed_count=failed_count,
                result_payload=result_payload,
                progress=100,
            )
            manual_execution_log_stream.append_log(
                task_id=task_id,
                tenant_id=tenant_id,
                user_id=user_id,
                level="info" if failed_count == 0 else "warning",
                stage="completed",
                status="completed",
                progress=100,
                line=(
                    f"{task_label}派单完成: signals={total}, orders={processed}, "
                    f"success={success_count}, failed={failed_count}"
                ),
                summary={
                    **result_payload,
                    "stage_label": _stage_label("completed"),
                },
            )
            manual_execution_log_stream.update_state(
                task_id=task_id,
                tenant_id=tenant_id,
                user_id=user_id,
                stage="completed",
                status="completed",
                progress=100,
                signal_count=total,
                order_count=processed,
                success_count=success_count,
                failed_count=failed_count,
                summary={
                    **result_payload,
                    "stage_label": _stage_label("completed"),
                },
                last_line=(
                    f"{task_label}派单完成: signals={total}, orders={processed}, "
                    f"success={success_count}, failed={failed_count}"
                ),
            )

    async def execute_task_by_id(self, task_id: str) -> None:
        task = await manual_execution_persistence.get_task_any(task_id)
        if task is None:
            return
        await self.process_task(task)


manual_execution_service = ManualExecutionService()
