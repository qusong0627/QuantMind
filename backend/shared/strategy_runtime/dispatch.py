"""Server-side strategy engine resolution and rollout guard.

Classification is AST-only. Callers must run this before reserving a lease,
charging, or starting a sandbox so an unsupported strategy cannot fall back to
the Qlib/TopK path.
"""

from __future__ import annotations

import ast
import os
from dataclasses import dataclass
from typing import Literal

from backend.shared.strategy_runtime.protocol import (
    ProtocolKind,
    classify_strategy_protocol,
)

EngineName = Literal["qlib", "pandas"]
ExecutionMode = Literal[
    "step",
    "vectorized",
    "daily_generate",
    "event",
    "legacy_daily_tick",
]
_QLIB_PROTOCOLS = frozenset({"compound_plan", "topk_config", "qlib"})
_PANDAS_PROTOCOLS = frozenset({"pandas_signal", "pandas_event", "sandbox_sdk"})


class StrategyDispatchError(ValueError):
    """Stable validation error returned before execution admission."""

    def __init__(self, code: str, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class StrategyDispatch:
    engine: EngineName
    protocol: ProtocolKind
    approximate_daily: bool = False


def pandas_backtest_enabled() -> bool:
    """OSS 默认开启 Pandas 回测引擎，可通过 PANDAS_BACKTEST_ENABLED=false 关闭。"""

    value = os.getenv("PANDAS_BACKTEST_ENABLED", "true").strip().lower()
    return value in {"1", "true", "yes", "on"}


def pandas_vectorized_backtest_enabled() -> bool:
    """Keep Pandas batch execution closed until its independent gate passes."""

    value = os.getenv("PANDAS_BACKTEST_VECTORIZED_ENABLED", "false").strip().lower()
    return value in {"1", "true", "yes", "on"}


def pandas_auto_route_enabled() -> bool:
    """Feature flag controlling ``engine=auto`` routing to PandasEngine."""

    value = os.getenv("PANDAS_BACKTEST_AUTO_ROUTE", "true").strip().lower()
    return value in {"1", "true", "yes", "on"}


def resolve_topk_auto_engine(
    *,
    requested_engine: str,
    enable_short_selling: bool = False,
    max_leverage: float = 1.0,
    dynamic_position: bool = False,
    has_quantdb_topk: bool = False,
) -> EngineName:
    """Resolve engine for TopkDropout with fail-safe fallback to Qlib."""
    if requested_engine in {"qlib", "pandas"}:
        return requested_engine  # type: ignore[return-value]
    if (
        pandas_backtest_enabled()
        and pandas_auto_route_enabled()
        and has_quantdb_topk
        and not enable_short_selling
        and max_leverage <= 1.0
        and not dynamic_position
    ):
        return "pandas"
    return "qlib"


def resolve_strategy_dispatch(
    source: str,
    *,
    requested_engine: str = "auto",
    require_enabled: bool = False,
) -> StrategyDispatch:
    """Resolve an explicit or automatic engine without executing source."""

    if requested_engine not in {"auto", "qlib", "pandas"}:
        raise StrategyDispatchError(
            "INVALID_STRATEGY_ENGINE", "engine must be auto, qlib, or pandas"
        )

    inspection = classify_strategy_protocol(source)
    protocol = inspection.kind
    if protocol == "invalid":
        raise StrategyDispatchError(
            "INVALID_STRATEGY_SOURCE", "strategy source has invalid Python syntax"
        )
    if protocol == "topk_config" and inspection.strategy_class is None and any(
        (
            inspection.has_generate_batch,
            inspection.has_initialize,
            inspection.has_on_finish,
            inspection.has_on_bar,
            inspection.has_on_tick,
            inspection.has_on_universe,
            inspection.has_setup,
        )
    ):
        raise StrategyDispatchError(
            "UNSUPPORTED_STRATEGY_PROTOCOL",
            "strategy declares callbacks that do not form a supported runtime protocol",
        )
    if protocol in _QLIB_PROTOCOLS:
        inferred: EngineName = "qlib"
    elif protocol in _PANDAS_PROTOCOLS:
        inferred = "pandas"
    else:
        raise StrategyDispatchError(
            "UNSUPPORTED_STRATEGY_PROTOCOL",
            f"strategy protocol {protocol!r} is not runnable",
        )

    if inferred == "pandas":
        if _imports_strategy_qdb(source):
            raise StrategyDispatchError(
                "UNSCOPED_BACKTEST_DATA_ACCESS",
                "PandasEngine strategies must read data through ctx/data so the "
                "requested universe and point-in-time cutoff are enforced",
            )
        if _uses_private_attributes(source):
            raise StrategyDispatchError(
                "UNSCOPED_BACKTEST_DATA_ACCESS",
                "PandasEngine strategies cannot access private runtime or provider fields",
            )

    if requested_engine != "auto" and requested_engine != inferred:
        raise StrategyDispatchError(
            "STRATEGY_ENGINE_MISMATCH",
            f"{protocol} strategies require the {inferred} engine",
        )

    dispatch = StrategyDispatch(
        engine=inferred,
        protocol=protocol,
        approximate_daily=protocol == "sandbox_sdk",
    )
    if require_enabled:
        require_strategy_engine_enabled(dispatch)
    return dispatch


def resolve_strategy_execution_mode(
    source: str,
    dispatch: StrategyDispatch,
    *,
    use_vectorized: bool | None,
) -> ExecutionMode:
    """Resolve the requested execution path without executing strategy source.

    ``None`` means protocol-aware auto selection. A Pandas signal strategy is
    batch-vectorized only after the separate rollout gate is enabled, and only
    when it provides a top-level ``generate_batch(data, config)`` alongside the
    portable daily ``generate(ctx, data)`` callback with no stateful/event
    hooks. The batch callback has no context or broker handle; it returns one
    target cross-section per signal date.
    """

    if dispatch.engine == "qlib":
        return "vectorized" if use_vectorized is True else "step"

    inspection = classify_strategy_protocol(source)
    if dispatch.protocol == "pandas_signal":
        batch_eligible = (
            inspection.has_generate_batch
            and not inspection.has_initialize
            and not inspection.has_on_finish
            and not inspection.has_setup
            and not inspection.has_on_bar
            and not inspection.has_on_universe
            and not inspection.has_on_tick
        )
        if use_vectorized is False:
            return "daily_generate"
        if use_vectorized is True and not batch_eligible:
            raise StrategyDispatchError(
                "PANDAS_VECTORIZED_UNSUPPORTED",
                "vectorized pandas execution requires synchronous generate_batch(data, config) "
                "and cannot use initialize/setup/on_bar/on_universe/on_tick/on_finish state",
            )
        if use_vectorized is True and not pandas_vectorized_backtest_enabled():
            raise StrategyDispatchError(
                "PANDAS_VECTORIZED_DISABLED",
                "Pandas vectorized backtests are disabled until the independent parity gate passes",
            )
        if batch_eligible and (
            use_vectorized is True or pandas_vectorized_backtest_enabled()
        ):
            _validate_batch_generator_signature(source)
            return "vectorized"
        return "daily_generate"

    if use_vectorized is True:
        raise StrategyDispatchError(
            "PANDAS_VECTORIZED_UNSUPPORTED",
            f"{dispatch.protocol} does not support vectorized pandas execution",
        )
    if dispatch.protocol == "pandas_event":
        return "event"
    if dispatch.protocol == "sandbox_sdk":
        return "legacy_daily_tick"
    raise StrategyDispatchError(
        "UNSUPPORTED_STRATEGY_PROTOCOL",
        f"strategy protocol {dispatch.protocol!r} has no execution path",
    )


def _validate_batch_generator_signature(source: str) -> None:
    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError, ValueError, RecursionError) as exc:
        raise StrategyDispatchError(
            "INVALID_STRATEGY_SOURCE", "strategy source has invalid Python syntax"
        ) from exc
    nodes = [
        item
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        and item.name == "generate_batch"
    ]
    if len(nodes) != 1 or not isinstance(nodes[0], ast.FunctionDef):
        raise StrategyDispatchError(
            "INVALID_BATCH_GENERATOR",
            "generate_batch must be a synchronous module-level function",
        )
    node = nodes[0]
    positional = [*node.args.posonlyargs, *node.args.args]
    if (
        node.decorator_list
        or len(positional) != 2
        or node.args.vararg is not None
        or node.args.kwarg is not None
        or node.args.kwonlyargs
        or node.args.defaults
        or node.args.kw_defaults
    ):
        raise StrategyDispatchError(
            "INVALID_BATCH_GENERATOR",
            "generate_batch must accept exactly data and config positional arguments",
        )


def require_strategy_engine_enabled(dispatch: StrategyDispatch) -> None:
    """Fail before admission if the selected runtime is not available."""

    if dispatch.engine == "pandas" and not pandas_backtest_enabled():
        raise StrategyDispatchError(
            "PANDAS_ENGINE_DISABLED",
            "pandas backtests are disabled; set PANDAS_BACKTEST_ENABLED=true after rollout acceptance",
        )


def http_error_detail(error: StrategyDispatchError) -> dict[str, str]:
    return {"code": error.code, "message": str(error)}


def _imports_strategy_qdb(source: str) -> bool:
    """Raw ``qm.qdb`` reads bypass the run-scoped PandasEngine provider."""

    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            alias.name == "qm" or alias.name.startswith("qm.")
            for alias in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "qm" or node.module.startswith("qm."):
                return True
    return False


def _uses_private_attributes(source: str) -> bool:
    """Keep strategy code on the public ctx/data API, away from engine state."""

    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError):
        return False
    return any(
        isinstance(node, ast.Attribute) and node.attr.startswith("_")
        for node in ast.walk(tree)
    )
