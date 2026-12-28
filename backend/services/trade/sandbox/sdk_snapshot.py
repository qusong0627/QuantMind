"""Trusted, owner-scoped inputs for user-defined simulation strategies."""

from __future__ import annotations

import ast
import logging
import math
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from backend.shared.stock_utils import StockCodeUtil
from backend.shared.utc_datetime import to_utc_iso

logger = logging.getLogger(__name__)


def sdk_config(source: str, *, include_defaults: bool = False) -> dict[str, Any] | None:
    """Read a literal SDK_CONFIG; never execute strategy source on the host.

    The legacy on_tick protocol remains opt-in. Unified pandas and Qlib
    simulation runtimes request the same bounded defaults when no declaration
    is present.
    """
    configs = []
    for node in ast.parse(source).body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(isinstance(t, ast.Name) and t.id == "SDK_CONFIG" for t in targets):
            configs.append(ast.literal_eval(node.value))
    if not configs and not include_defaults:
        return None
    if configs and (len(configs) != 1 or not isinstance(configs[0], dict)):
        raise ValueError("SDK_CONFIG must be one literal object")
    config = configs[0] if configs else {}
    if set(config) - {
        "symbols",
        "history_bars",
        "model_top_n",
        "interval_seconds",
        "schedule_times",
        "window_seconds",
    }:
        raise ValueError("Unknown SDK_CONFIG option")
    result = {"history_bars": 160, "model_top_n": 50, "interval_seconds": 60}
    result["window_seconds"] = 90
    for key, low, high in [
        ("history_bars", 1, 250),
        ("model_top_n", 0, 400),
        ("interval_seconds", 10, 3600),
        ("window_seconds", 10, 900),
    ]:
        value = config.get(key, result[key])
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key} must be an integer in [{low}, {high}]")
        result[key] = value
    symbols = config.get("symbols", [])
    if not isinstance(symbols, list) or len(symbols) > 100:
        raise ValueError("SDK symbols must be a list of at most 100 CN symbols")
    normalized = [StockCodeUtil.to_suffix(s) for s in symbols]
    from backend.services.simulation.services.redis_series_quote import series_key_for

    if any(
        not s.endswith((".SH", ".SZ", ".BJ")) or not series_key_for(s)
        for s in normalized
    ):
        raise ValueError("SDK symbols must be CN stock codes")
    result["symbols"] = list(dict.fromkeys(normalized))
    times = config.get("schedule_times", [])
    if not isinstance(times, list) or len(times) > 8:
        raise ValueError("schedule_times must contain at most 8 HH:MM times")
    from datetime import time as wall_time

    for value in times:
        if (
            not isinstance(value, str)
            or len(value) != 5
            or wall_time.fromisoformat(value).strftime("%H:%M") != value
        ):
            raise ValueError("schedule_times must use HH:MM")
        if not ("09:30" <= value < "11:30" or "13:00" <= value < "15:00"):
            raise ValueError(
                "schedule_times must fall within the CN continuous session"
            )
    result["schedule_times"] = sorted(set(times))
    return result


def validate_snapshot_history_requests(source: str, config: dict[str, Any]) -> None:
    """Reject statically oversized history requests before starting a runtime."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise ValueError("strategy source is invalid") from exc
    limit = int(config.get("history_bars", 0))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function_name = (
            node.func.attr
            if isinstance(node.func, ast.Attribute)
            else node.func.id
            if isinstance(node.func, ast.Name)
            else None
        )
        if function_name != "history":
            continue
        requested = next(
            (keyword.value for keyword in node.keywords if keyword.arg == "n"),
            node.args[1] if len(node.args) > 1 else None,
        )
        if isinstance(requested, ast.Constant) and type(requested.value) is int:
            if requested.value > limit:
                raise ValueError(
                    "strategy history request exceeds SDK_CONFIG.history_bars; "
                    "increase history_bars up to the 250-bar snapshot limit"
                )


def strategy_context_config(source: str) -> dict[str, Any]:
    """Read literal SDK context settings without executing strategy code."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("strategy source cannot be parsed") from exc

    result: dict[str, Any] = {}
    for attribute in ("universe", "stock_pool", "benchmark"):
        values: list[Any] = []
        for function in tree.body:
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if function.name not in {"initialize", "setup"}:
                continue
            arguments = [*function.args.posonlyargs, *function.args.args]
            if not arguments:
                continue
            context_names = {arguments[0].arg}
            nodes = list(_scope_nodes(function.body))
            changed = True
            while changed:
                changed = False
                for node in nodes:
                    if (
                        not isinstance(node, ast.Assign)
                        or not isinstance(node.value, ast.Name)
                        or node.value.id not in context_names
                    ):
                        continue
                    for target in node.targets:
                        if (
                            isinstance(target, ast.Name)
                            and target.id not in context_names
                        ):
                            context_names.add(target.id)
                            changed = True

            for node in nodes:
                value_node: ast.expr | None = None
                if isinstance(node, ast.Assign) and any(
                    _is_context_attribute_target(target, attribute, context_names)
                    for target in node.targets
                ):
                    value_node = node.value
                elif isinstance(node, ast.AnnAssign) and _is_context_attribute_target(
                    node.target, attribute, context_names
                ):
                    value_node = node.value
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "setattr"
                    and len(node.args) >= 3
                ):
                    if (
                        isinstance(node.args[0], ast.Name)
                        and node.args[0].id in context_names
                        and isinstance(node.args[1], ast.Constant)
                        and node.args[1].value == attribute
                    ):
                        value_node = node.args[2]
                if value_node is None:
                    continue
                try:
                    value = ast.literal_eval(value_node)
                except (ValueError, TypeError, SyntaxError, RecursionError) as exc:
                    raise ValueError(
                        f"ctx.{attribute} must use a literal value so the simulation "
                        "snapshot can be prepared before strategy execution"
                    ) from exc
                if attribute == "universe":
                    if isinstance(value, (list, tuple, set)):
                        value = list(value)
                        if not value or not all(
                            isinstance(symbol, str) and symbol.strip()
                            for symbol in value
                        ):
                            raise ValueError(
                                "ctx.universe must contain non-empty stock-code strings"
                            )
                    elif value is not None and not isinstance(value, str):
                        raise ValueError(
                            "ctx.universe must be a named pool or symbol list"
                        )
                elif (
                    attribute == "stock_pool"
                    and value is not None
                    and not isinstance(value, str)
                ):
                    raise ValueError("ctx.stock_pool must be a literal string")
                elif attribute == "benchmark" and (
                    not isinstance(value, str) or not value.strip()
                ):
                    raise ValueError("ctx.benchmark must be a non-empty string")
                values.append(value)

        if values:
            first = values[0]
            if any(value != first for value in values[1:]):
                raise ValueError(
                    f"setup/initialize assigns conflicting ctx.{attribute} values"
                )
            result[attribute] = first

    return result


def _scope_nodes(statements):
    """Walk a function body without entering nested scopes."""
    stack = list(statements)
    while stack:
        node = stack.pop()
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda),
        ):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _is_context_attribute_target(
    target: ast.expr, attribute: str, context_names: set[str]
) -> bool:
    return (
        isinstance(target, ast.Attribute)
        and target.attr == attribute
        and isinstance(target.value, ast.Name)
        and target.value.id in context_names
    )


def strategy_snapshot_requirements(source: str) -> dict[str, Any]:
    """Find bounded optional data APIs required by a strategy."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("strategy source cannot be parsed") from exc

    statements: set[str] = set()
    needs_benchmark = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == "benchmark_history":
            needs_benchmark = True
        if node.func.attr != "financial":
            continue
        statement_node = next(
            (keyword.value for keyword in node.keywords if keyword.arg == "statement"),
            node.args[1] if len(node.args) > 1 else None,
        )
        if statement_node is None:
            statements.add("income")
            continue
        try:
            statement = ast.literal_eval(statement_node)
        except (ValueError, TypeError, SyntaxError, RecursionError) as exc:
            raise ValueError(
                "ctx.financial statement must be a literal string for bounded simulation snapshots"
            ) from exc
        if not isinstance(statement, str) or not statement.isidentifier():
            raise ValueError("ctx.financial statement is invalid")
        statements.add(statement)
    if len(statements) > 8:
        raise ValueError("simulation strategy requests too many financial statements")
    return {
        "financial_statements": sorted(statements),
        "benchmark_history": needs_benchmark,
    }


def strategy_uses_repeating_schedule(source: str) -> bool:
    """Whether the strategy explicitly requested intraday repeated callbacks."""
    config = None
    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("strategy source cannot be parsed") from exc
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(
            isinstance(target, ast.Name) and target.id == "SDK_CONFIG"
            for target in targets
        ):
            if config is not None:
                raise ValueError("SDK_CONFIG may only be declared once")
            try:
                config = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError, RecursionError) as exc:
                raise ValueError("SDK_CONFIG must be a literal object") from exc
    if config is None:
        return False
    if not isinstance(config, dict):
        raise ValueError("SDK_CONFIG must be a literal object")
    return "interval_seconds" in config or bool(config.get("schedule_times"))


def prepare_strategy_runtime_config(
    source: str, *, tenant_id: str, user_id: str
) -> dict[str, Any]:
    """Resolve code-declared universe and pool before the simulation starts."""
    context_config = strategy_context_config(source)
    from backend.shared.strategy_runtime.pool_preflight import (
        resolve_strategy_pool_snapshot,
    )

    pool_snapshot = resolve_strategy_pool_snapshot(
        source,
        requested_ref=None,
        tenant_id=tenant_id,
        user_id=user_id,
    )
    if pool_snapshot is not None:
        context_config["pool_snapshot"] = pool_snapshot
    context_config["data_requirements"] = strategy_snapshot_requirements(source)
    return context_config


def _resolve_snapshot_universe(
    *,
    sdk_symbols: list[str],
    strategy_config: dict[str, Any],
    model_symbols: list[str],
    position_symbols: list[str],
) -> list[str]:
    from backend.shared.stock_utils import StockCodeUtil

    declared = strategy_config.get("universe")
    universe: list[str] | None = None
    if isinstance(declared, str):
        from backend.services.engine.strategy_lab.engine.qdb_provider import (
            QDBBacktestProvider,
        )

        universe = QDBBacktestProvider._resolve_named_universe(declared)
    elif isinstance(declared, list):
        universe = [StockCodeUtil.to_suffix(symbol) for symbol in declared]

    pool = strategy_config.get("pool_snapshot")
    pool_symbols = None
    if isinstance(pool, dict) and not pool.get("unfiltered"):
        pool_symbols = {
            StockCodeUtil.to_suffix(str(symbol)) for symbol in pool.get("symbols") or []
        }
        if not pool_symbols:
            raise ValueError("strategy stock pool resolved to an empty universe")
        if universe is None:
            universe = sorted(pool_symbols)
        else:
            universe = [symbol for symbol in universe if symbol in pool_symbols]
            if not universe:
                raise ValueError(
                    "strategy stock pool and universe have no symbols in common"
                )

    configured = [StockCodeUtil.to_suffix(symbol) for symbol in sdk_symbols]
    if configured:
        if universe is not None:
            outside = sorted(set(configured) - set(universe))
            if outside:
                raise ValueError(
                    "SDK_CONFIG symbols are outside the strategy universe: "
                    + ", ".join(outside[:20])
                )
        if pool_symbols is not None:
            outside = sorted(set(configured) - pool_symbols)
            if outside:
                raise ValueError(
                    "SDK_CONFIG symbols are outside the strategy stock pool: "
                    + ", ".join(outside[:20])
                )
        universe = configured

    if universe is None:
        universe = [*model_symbols, *position_symbols]
    return sorted({StockCodeUtil.to_suffix(symbol) for symbol in universe})


def _load_financial_snapshot(
    symbols: list[str], signal_date, statements: list[str]
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    import json
    import pandas as pd

    from backend.shared.quantdb_reader import QDB

    result: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for symbol in symbols:
        per_symbol: dict[str, list[dict[str, Any]]] = {}
        for statement in statements:
            frame = QDB.financial(symbol, statement, end=signal_date)
            if frame is None or frame.empty:
                per_symbol[statement] = []
                continue
            safe_frame = frame.astype(object).where(pd.notna(frame), None)
            per_symbol[statement] = json.loads(
                safe_frame.to_json(
                    orient="records",
                    date_format="iso",
                    force_ascii=False,
                    double_precision=15,
                )
            )
        result[symbol] = per_symbol
    return result


def _load_benchmark_history(benchmark: str, signal_date, bars: int):
    import pandas as pd

    from backend.shared.quantdb_reader import QDB

    end = signal_date
    start = end - timedelta(days=bars * 2 + 40)
    frame = QDB.range(
        "index_kline",
        start,
        end,
        symbols=[benchmark],
        adjust="none",
        columns=("close",),
    )
    if (
        frame is None
        or frame.empty
        or not {"trade_date", "close"}.issubset(frame.columns)
    ):
        return []
    frame = (
        frame.loc[frame["trade_date"].dt.date <= end]
        .sort_values("trade_date")
        .tail(bars)
    )
    return [
        {"date": row.trade_date.date().isoformat(), "close": float(row.close)}
        for row in frame.itertuples(index=False)
        if pd.notna(row.close)
    ]


def _previous_unadjusted_closes(
    symbols: list[str], trade_date
) -> dict[str, float]:
    """Last raw close before ``trade_date``. ``day_bar`` has no pre_close column."""

    from datetime import date as date_cls

    from backend.shared.quantdb_reader import QDB

    day = trade_date if isinstance(trade_date, date_cls) else None
    if day is None and hasattr(trade_date, "date"):
        day = trade_date.date()
    if day is None:
        day = date_cls.fromisoformat(str(trade_date)[:10])
    try:
        frame = QDB.range(
            "kline_none",
            day - timedelta(days=30),
            day - timedelta(days=1),
            symbols=symbols,
            columns=["close"],
        )
    except Exception:
        logger.warning("previous unadjusted close unavailable", exc_info=True)
        return {}
    if frame is None or frame.empty or "close" not in frame.columns:
        return {}
    if "trade_date" in frame.columns:
        frame = frame.sort_values("trade_date")
    closes: dict[str, float] = {}
    for row in frame.itertuples(index=False):
        symbol = StockCodeUtil.to_suffix(str(getattr(row, "symbol", "")))
        close = float(getattr(row, "close", 0) or 0)
        if symbol and close > 0:
            closes[symbol] = close
    return closes


def _load_execution_bars(symbols: list[str], trade_date) -> dict[str, dict[str, Any]]:
    """Unadjusted day bars for the paper matcher. Empty when QuantDB has none."""

    from backend.services.simulation.services.local_market_data import compute_limits
    from backend.shared.quantdb_reader import QDB

    frame = QDB.day_bar(symbols, trade_date)
    if frame is None or frame.empty:
        return {}
    previous = _previous_unadjusted_closes(symbols, trade_date)
    bars: dict[str, dict[str, Any]] = {}
    for row in frame.itertuples(index=False):
        symbol = StockCodeUtil.to_suffix(str(getattr(row, "symbol", "")))
        if not symbol:
            continue
        close = float(getattr(row, "close", 0) or 0)
        pre_close = float(getattr(row, "pre_close", 0) or 0)
        if pre_close <= 0:
            pre_close = previous.get(symbol, 0.0)
        limit_up, limit_down = compute_limits(
            symbol,
            pre_close,
            is_st=False,
            trade_date=trade_date if hasattr(trade_date, "year") else trade_date,
        )
        volume = float(getattr(row, "volume", 0) or 0)
        amount = float(getattr(row, "amount", 0) or 0)
        bars[symbol] = {
            "symbol": symbol,
            "trade_date": trade_date.isoformat()
            if hasattr(trade_date, "isoformat")
            else str(trade_date)[:10],
            "open": float(getattr(row, "open", 0) or 0),
            "high": float(getattr(row, "high", 0) or 0),
            "low": float(getattr(row, "low", 0) or 0),
            "close": close,
            "volume": volume,
            "amount": amount,
            "pre_close": pre_close,
            "limit_up": limit_up if math.isfinite(limit_up) else None,
            "limit_down": limit_down if math.isfinite(limit_down) else None,
            "suspended": volume <= 0 and close <= 0,
        }
    return bars


def load_history(symbols: list[str], signal_date, bars: int) -> dict[str, Any]:
    """Only enumerate requested daily partitions, never mount global views.

    读取走 ``QDB.history``（锁 ``daily_backward``，按 signal_date 截断）。
    本函数只做线上快照的 dict 整形，并在整日无行情时 fail-closed。
    """
    if type(bars) is not int or not 1 <= bars <= 250:
        raise ValueError("SDK history must request between 1 and 250 bars")
    if len(symbols) > 600:
        raise ValueError("SDK market snapshot exceeds 600 symbols")
    if not symbols:
        return {}
    import pandas as pd

    from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
    from backend.shared.quantdb_reader import DATASETS, QDB

    hub = QuantDBDataHub.get_instance()
    rel = DATASETS["kline_hfq"]["rel"]
    required = {"symbol", "open", "high", "low", "close", "volume"}
    available = hub.partition_columns(rel, signal_date.strftime("%Y%m%d"))
    if not required.issubset(available):
        raise RuntimeError(
            f"SDK history partition lacks required columns: {sorted(required - available)}"
        )
    frame = QDB.history(symbols, signal_date, bars)
    if frame is None or frame.empty:
        raise RuntimeError("SDK daily history is unavailable")
    frame = frame.copy()
    frame["date"] = pd.to_datetime(frame["trade_date"]).dt.strftime("%Y-%m-%d")
    frame["symbol"] = frame["symbol"].map(StockCodeUtil.to_suffix)
    # JSON null rather than NaN; callers must explicitly handle missing bars.
    frame = frame.astype(object).where(frame.notna(), None)
    return {
        symbol: group.tail(bars)[
            ["date", "open", "high", "low", "close", "volume"]
        ].to_dict("records")
        for symbol, group in frame.groupby("symbol", sort=False)
    }


async def build_snapshot(
    *,
    tenant_id: str,
    user_id: str,
    strategy_id: str,
    config: dict,
    fill_cursor: int,
    account: dict,
    now: datetime,
    history_cache: dict,
    require_history: bool = False,
    strategy_config: dict[str, Any] | None = None,
    model_id: str | None = None,
) -> dict:
    import asyncio

    from backend.shared.database_manager_v2 import get_session
    from backend.shared.trading_calendar import TradingCalendarService
    from backend.shared.simulation_account_keys import simulation_ledger_account_id
    from backend.services.simulation.models.order import SimOrder
    from backend.services.simulation.models.trade import SimTrade
    from backend.services.simulation.services.signal_loader import SignalLoader
    from backend.services.simulation.services.redis_series_quote import (
        fetch_series_ticks,
    )

    if not tenant_id.strip() or not user_id.strip() or not strategy_id.isdigit():
        raise ValueError("SDK requires owner identity and a saved strategy ID")
    today = now.astimezone(ZoneInfo("Asia/Shanghai")).date()
    calendar = TradingCalendarService()
    signal_date = await calendar.prev_trading_day(
        market="SSE", trade_date=today, tenant_id=tenant_id, user_id=user_id
    )
    is_trading_day = await calendar.is_trading_day(
        market="SSE", trade_date=today, tenant_id=tenant_id, user_id=user_id
    )
    if history_cache.get("calendar_date") != today:
        history_cache["trading_dates"] = await calendar_dates(
            calendar, tenant_id, user_id, today
        )
        history_cache["calendar_date"] = today
    async with get_session(read_only=True) as db:
        signals = await SignalLoader().load_latest_signals(
            db,
            tenant_id,
            user_id,
            min_score=None,
            limit=None,
            allow_pred_fallback=False,
            default_model_only=True,
            **({"model_id": model_id} if model_id else {}),
        )
        fills = (
            (
                await db.execute(
                    select(SimTrade)
                    .join(
                        SimOrder,
                        (SimOrder.order_id == SimTrade.order_id)
                        & (SimOrder.tenant_id == SimTrade.tenant_id)
                        & (SimOrder.user_id == SimTrade.user_id),
                    )
                    .where(
                        SimTrade.tenant_id == tenant_id,
                        SimTrade.user_id == int(user_id),
                        SimOrder.tenant_id == tenant_id,
                        SimOrder.user_id == int(user_id),
                        SimOrder.strategy_id == int(strategy_id),
                        SimOrder.account_id == simulation_ledger_account_id(tenant_id, user_id),
                        SimTrade.id > fill_cursor,
                        SimTrade.executed_at <= now,
                    )
                    .order_by(SimTrade.id)
                    .limit(500)
                )
            )
            .scalars()
            .all()
        )
        orders = (
            (
                await db.execute(
                    select(SimOrder)
                    .where(
                        SimOrder.tenant_id == tenant_id,
                        SimOrder.user_id == int(user_id),
                        SimOrder.strategy_id == int(strategy_id),
                        SimOrder.account_id == simulation_ledger_account_id(tenant_id, user_id),
                    )
                    .order_by(SimOrder.id.desc())
                    .limit(500)
                )
            )
            .scalars()
            .all()
        )
    if signals and len({(s.model_id, s.run_id, s.trade_date) for s in signals}) != 1:
        raise RuntimeError("SDK default-model signals contain mixed batches")
    if any(not math.isfinite(s.score) for s in signals):
        raise RuntimeError("SDK default-model signals contain invalid scores")
    signals = sorted(signals, key=lambda s: (-s.score, s.symbol))
    fresh = bool(signals) and all(s.trade_date == today for s in signals)
    usable = signals if fresh else []
    strategy_config = strategy_config or {}
    position_symbols = list((account.get("positions") or {}).keys())
    symbols = _resolve_snapshot_universe(
        sdk_symbols=list(config.get("symbols") or []),
        strategy_config=strategy_config,
        model_symbols=[s.symbol for s in usable[: config["model_top_n"]]],
        position_symbols=position_symbols,
    )
    if len(symbols) > 600:
        raise ValueError("SDK market snapshot exceeds 600 symbols")
    if require_history and not symbols:
        raise RuntimeError("simulation strategy snapshot has no eligible symbols")
    cache_key = (signal_date, tuple(symbols), config["history_bars"])
    if history_cache.get("key") != cache_key:
        history = await asyncio.to_thread(
            load_history, symbols, signal_date, config["history_bars"]
        )
        if require_history:
            missing = sorted(set(symbols) - set(history))
            if missing:
                raise RuntimeError(
                    "SDK daily history is missing for snapshot symbols: "
                    + ", ".join(missing[:20])
                )
        history_cache["data"] = history
        history_cache["key"] = cache_key
    elif require_history:
        missing = sorted(set(symbols) - set(history_cache.get("data") or {}))
        if missing:
            raise RuntimeError(
                "SDK daily history is missing for snapshot symbols: "
                + ", ".join(missing[:20])
            )
    data_requirements = strategy_config.get("data_requirements") or {}
    benchmark = StockCodeUtil.to_suffix(
        str(strategy_config.get("benchmark") or "000300.SH")
    )
    financial_statements = list(data_requirements.get("financial_statements") or [])
    financial_cache_key = (
        signal_date,
        tuple(symbols),
        tuple(financial_statements),
    )
    if (
        financial_statements
        and history_cache.get("financial_key") != financial_cache_key
    ):
        history_cache["financials"] = await asyncio.to_thread(
            _load_financial_snapshot, symbols, signal_date, financial_statements
        )
        history_cache["financial_key"] = financial_cache_key

    benchmark_history = []
    if data_requirements.get("benchmark_history"):
        benchmark_cache_key = (signal_date, benchmark, config["history_bars"])
        if history_cache.get("benchmark_key") != benchmark_cache_key:
            history_cache["benchmark_history"] = await asyncio.to_thread(
                _load_benchmark_history, benchmark, signal_date, config["history_bars"]
            )
            history_cache["benchmark_key"] = benchmark_cache_key
        benchmark_history = history_cache.get("benchmark_history") or []

    selected = set(symbols)
    try:
        execution_bars = await asyncio.to_thread(
            _load_execution_bars, symbols, today
        )
    except Exception:
        logger.exception("SDK execution bars unavailable; paper fills will wait for a quote")
        execution_bars = {}
    return {
        "trade_date": today.isoformat(),
        "signal_date": signal_date.isoformat(),
        "is_trading_day": is_trading_day,
        "trading_dates": history_cache["trading_dates"],
        "calendar_start": (today - timedelta(days=730)).isoformat(),
        "universe": symbols,
        "strategy_config": {
            key: value
            for key, value in strategy_config.items()
            if key in {"universe", "stock_pool", "benchmark"}
        },
        "benchmark": benchmark,
        "benchmark_history": benchmark_history,
        "financials": history_cache.get("financials", {}),
        "model": {
            "status": "ready" if fresh else "missing_or_stale",
            "model_id": signals[0].model_id if signals else None,
            "run_id": signals[0].run_id if signals else None,
            "trade_date": signals[0].trade_date.isoformat() if signals else None,
        },
        "model_signals": [
            {"symbol": s.symbol, "score": s.score}
            for s in usable
            if StockCodeUtil.to_suffix(s.symbol) in selected
        ],
        "history": history_cache["data"],
        "execution_bars": execution_bars,
        "quotes": await fetch_series_ticks(symbols),
        "fills": [
            {
                "id": f.id,
                "trade_id": str(f.trade_id),
                "order_id": str(f.order_id),
                "symbol": f.symbol,
                "side": f.side.value,
                "quantity": f.quantity,
                "price": f.price,
                "total_fee": f.total_fee,
                "executed_at": to_utc_iso(f.executed_at),
            }
            for f in fills
        ],
        "fill_cursor": fills[-1].id if fills else fill_cursor,
        "orders": [
            {
                "order_id": str(o.order_id),
                "symbol": o.symbol,
                "side": o.side.value,
                "status": o.status.value,
                "quantity": o.quantity,
                "filled_quantity": o.filled_quantity,
                "submitted_at": to_utc_iso(o.submitted_at),
            }
            for o in orders
        ],
    }


async def calendar_dates(calendar, tenant: str, user: str, today):
    """Exchange sessions plus the same scoped override priority as the shared service."""
    from backend.shared.database_manager_v2 import get_session
    import pandas as pd

    start = today - timedelta(days=730)
    exchange = calendar.get_calendar_for_market("SSE")
    dates = {
        pd.Timestamp(d).date()
        for d in exchange.sessions_in_range(pd.Timestamp(start), pd.Timestamp(today))
    }
    async with get_session(read_only=True) as db:
        rows = (
            (
                await db.execute(
                    text("""
            SELECT trade_date, is_trading_day FROM qm_market_calendar_day
            WHERE market='SSE' AND trade_date BETWEEN :start AND :end
              AND ((tenant_id=:tenant AND user_id=:user)
                OR (tenant_id=:tenant AND user_id='*')
                OR (tenant_id='default' AND user_id='*'))
            ORDER BY CASE WHEN tenant_id=:tenant AND user_id=:user THEN 3
                          WHEN tenant_id=:tenant THEN 2 ELSE 1 END
        """),
                    {"start": start, "end": today, "tenant": tenant, "user": user},
                )
            )
            .mappings()
            .all()
        )
        for row in rows:
            if row["is_trading_day"]:
                dates.add(row["trade_date"])
            else:
                dates.discard(row["trade_date"])
    return [d.isoformat() for d in sorted(dates)]
