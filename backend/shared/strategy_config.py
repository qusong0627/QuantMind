"""Read supported strategy defaults without executing user-supplied code."""

import ast
import os
from typing import Any, Literal

StrategyRuntimeKind = Literal[
    "sdk",
    "sandbox_sdk",
    "topk_config",
    "qlib_custom",
    "compound_plan",
    "unsupported",
    "invalid",
]

DURABLE_SIMULATION_RUNTIME_KINDS = frozenset(
    {"sandbox_sdk", "pandas_signal", "pandas_event", "qlib"}
)

# Declarative strategy classes route to trusted native implementations. Source
# is parsed as a literal config only; it is never imported or executed.
COMPOUND_PLAN_STRATEGY_CLASS = "CompoundPlanStrategy"

# 模拟盘托管链路原生支持的 Qlib 策略类（见
# backend/services/engine/qlib_app/services/strategy_builder.py）。
# STRATEGY_CONFIG["class"] 在此白名单内 → 按 topk 参数链路运行；
# 在名单外 → 自定义 Qlib 策略，模拟盘跑会静默降级，必须阻断或显式告警。
BUILTIN_STRATEGY_CLASSES = frozenset(
    {
        "TopkDropout",
        "TopkDropoutStrategy",
        "standard_topk",
        "RedisRecordingStrategy",
        "RedisWeightStrategy",
        "RedisTopkStrategy",
        "RedisDynamicExposureTopkStrategy",
        "RedisMomentumStrategy",
        "RedisStopLossStrategy",
        "FundamentalTopkDropoutStrategy",
    }
)


STRATEGY_KWARG_KEYS = frozenset(
    {
        "topk",
        "n_drop",
        "n_drop_ratio",
        "only_tradable",
        "rebalance_days",
        "weight_mode",
        "custom_weights",
        "min_score",
        "max_position_pct",
        "lot_size",
        "enable_min_score",
        "renormalize_weights",
        "deterministic_buy_order",
        "force_exit_on_limit_down",
        "exclude_st",
        "dynamic_exposure",
        "exposure_threshold",
        "low_exposure",
        "exposure_lookback",
        "exposure_percentile",
        "exposure_min_history",
        "vol_index",
        "vol_window",
        "target_vol",
        "vol_floor",
        "brake_dd",
        "brake_exp",
        "brake_release",
        "momentum_weight",
        "momentum_period",
        "stop_loss",
        "take_profit",
    }
)


def supported_strategy_kwargs(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        return {}
    return {
        key: value
        for key, value in params.items()
        if isinstance(key, str)
        and (key in STRATEGY_KWARG_KEYS or (key.startswith("f_") and len(key) > 2))
    }


def extract_strategy_config_kwargs(code: Any) -> dict[str, Any]:
    if not isinstance(code, str) or not code.strip():
        return {}
    try:
        tree = ast.parse(code)
        for node in tree.body:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not any(
                isinstance(t, ast.Name) and t.id == "STRATEGY_CONFIG" for t in targets
            ):
                continue
            config = ast.literal_eval(node.value)
            if not isinstance(config, dict):
                return {}
            result = {
                **supported_strategy_kwargs(config),
                **supported_strategy_kwargs(config.get("kwargs")),
            }
            if config.get("class") == "RedisWeightStrategy":
                kwargs = config.get("kwargs")
                if isinstance(kwargs, dict) and "max_weight" in kwargs:
                    result["max_position_pct"] = kwargs["max_weight"]
            return result
    except (SyntaxError, ValueError, TypeError, RecursionError):
        pass
    return {}


def extract_code_rebalance_days(code: Any) -> int | None:
    """Extract an explicit positive integer ``rebalance_days`` from strategy code.

    Returns ``None`` when the source does not declare a valid ``rebalance_days``
    in ``STRATEGY_CONFIG`` (either top-level or ``kwargs``).
    """
    raw = extract_strategy_config_kwargs(code).get("rebalance_days")
    if raw is None:
        compound = extract_compound_plan_kwargs(code)
        if isinstance(compound, dict):
            raw = compound.get("rebalance_days")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return None
    if days < 1 or days > 250:
        return None
    return days


def apply_code_live_trade_overrides(
    live_trade_config: dict[str, Any] | None,
    code: Any,
) -> dict[str, Any]:
    """Enforce code-first rebalance cadence when strategy source declares ``rebalance_days``.

    Clock and universe settings (``enabled_sessions``, ``sell_time``, ``buy_time``,
    ``sell_first``, ``pool_id``) remain controlled by ``live_trade_config``.
    """
    result = dict(live_trade_config or {})
    code_days = extract_code_rebalance_days(code)
    if code_days is not None:
        result["schedule_type"] = "interval"
        result["rebalance_days"] = code_days
        result["trade_weekdays"] = []
    return result


def extract_compound_plan_kwargs(code: Any) -> dict[str, Any] | None:
    """Read a declarative CompoundPlan config without executing source code."""
    if not isinstance(code, str) or not code.strip():
        return None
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
            if (
                not isinstance(config, dict)
                or config.get("class") != COMPOUND_PLAN_STRATEGY_CLASS
            ):
                return None
            kwargs = config.get("kwargs")
            return dict(kwargs) if isinstance(kwargs, dict) else None
    except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
        return None
    return None


def compound_plan_execution_mode(parameters: Any) -> str:
    """Resolve the explicit hosted execution switch from strategy parameters.

    This is kept outside source/config checksums so an operator can move an
    existing instance between observation and simulation without migrating
    its strategy decision state. The default preserves existing behavior.
    """
    if parameters is None:
        parameters = {}
    if not isinstance(parameters, dict):
        raise ValueError("CompoundPlan strategy parameters must be an object")
    value = parameters.get("simulation_execution_mode", "simulate")
    mode = str(value).strip().lower()
    if mode not in {"observe", "simulate"}:
        raise ValueError("simulation_execution_mode must be 'observe' or 'simulate'")
    return mode


def strategy_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def extract_strategy_class(code: Any) -> str | None:
    """Return STRATEGY_CONFIG["class"] without executing user code, else None."""
    if not isinstance(code, str) or not code.strip():
        return None
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return None
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(
            isinstance(t, ast.Name) and t.id == "STRATEGY_CONFIG" for t in targets
        ):
            continue
        try:
            config = ast.literal_eval(node.value)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return None
        if not isinstance(config, dict):
            return None
        cls = config.get("class")
        return str(cls) if isinstance(cls, str) and cls.strip() else None
    return None


def _has_top_level_funcs(tree: ast.Module, names: set[str]) -> set[str]:
    """Collect module-level `def <name>` (and async def) function names."""
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in names:
                found.add(node.name)
    return found


def detect_strategy_runtime(code: Any) -> StrategyRuntimeKind:
    """Classify strategy code into its simulation runtime.

    - "sdk": Strategy Lab SDK code (module-level `setup` + `on_bar`/`on_universe`).
    - "qlib_custom": Qlib custom strategy (non-whitelisted STRATEGY_CONFIG["class"]
      or a `generate_trade_decision` override). Running it on the hosted
      simulation would silently degrade to topk — must block or warn.
    - "compound_plan": an explicit CompoundPlanStrategy declarative config;
      source selects the trusted native runtime and is never executed.
    - "unsupported": source declares a batch-only callback with no portable
      daily generate() entrypoint; it must not fall through to hosted TopK.
    - "topk_config": kwargs-only / builtin-class / empty code,
      i.e. what the hosted SimulationEngine already runs today.
    """
    if not isinstance(code, str) or not code.strip():
        return "topk_config"
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return "invalid"
    from backend.shared.strategy_runtime.protocol import classify_strategy_protocol

    if classify_strategy_protocol(code).kind == "unsupported":
        return "unsupported"
    cls = extract_strategy_class(code)
    if cls == COMPOUND_PLAN_STRATEGY_CLASS:
        return "compound_plan"
    if _has_top_level_funcs(tree, {"on_tick"}):
        return "sandbox_sdk"
    found = _has_top_level_funcs(tree, {"setup", "on_bar", "on_universe"})
    if "setup" in found and ("on_bar" in found or "on_universe" in found):
        return "sdk"
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "generate_trade_decision":
                return "qlib_custom"
    if cls is not None and cls not in BUILTIN_STRATEGY_CLASSES:
        return "qlib_custom"
    return "topk_config"


def resolve_simulation_runtime(code: Any, engine: Any = "auto") -> tuple[str, str]:
    """Resolve a hosted simulation runtime using the shared AST protocol parser.

    ``detect_strategy_runtime`` predates the unified protocol and remains stable
    for callers that depend on its legacy labels. The simulation launch boundary
    uses this resolver so pandas and Qlib code cannot fall through to TopK.
    """
    from backend.shared.strategy_runtime.protocol import classify_strategy_protocol

    requested_engine = str(engine or "auto").strip().lower()
    if requested_engine not in {"auto", "pandas", "qlib"}:
        raise ValueError("engine must be one of auto, pandas, or qlib")

    inspection = classify_strategy_protocol(code)
    protocol = inspection.kind
    if protocol == "unsupported":
        raise ValueError(
            "generate_batch strategies require a paired generate(ctx, data) callback"
        )
    runtime_by_protocol = {
        "compound_plan": "compound_plan",
        "pandas_signal": "pandas_signal",
        "pandas_event": "pandas_event",
        "sandbox_sdk": "sandbox_sdk",
        "qlib": "qlib",
        "topk_config": "topk_config",
        "invalid": "invalid",
    }
    runtime = runtime_by_protocol[protocol]
    pandas_runtimes = {"pandas_signal", "pandas_event", "sandbox_sdk"}
    native_runtimes = {"compound_plan", "topk_config"}

    if requested_engine == "pandas" and runtime not in pandas_runtimes:
        raise ValueError(f"runtime {runtime} cannot use the pandas engine")
    if requested_engine == "qlib" and runtime != "qlib":
        raise ValueError(f"runtime {runtime} cannot use the qlib engine")
    if runtime in native_runtimes and requested_engine != "auto":
        raise ValueError(f"runtime {runtime} uses its native simulation engine")
    if runtime == "invalid":
        raise ValueError("strategy source is invalid")
    declares_class = isinstance(code, str) and any(
        isinstance(node, ast.ClassDef) for node in ast.walk(ast.parse(code))
    )
    if runtime == "topk_config" and (
        declares_class
        or inspection.has_generate
        or inspection.has_on_bar
        or inspection.has_on_tick
        or inspection.has_on_universe
        or inspection.has_setup
        or inspection.qlib_base_classes
    ):
        raise ValueError(
            "strategy declares callbacks that are not supported by the selected runtime"
        )

    resolved_engine = (
        "pandas"
        if runtime in pandas_runtimes
        else "qlib"
        if runtime == "qlib"
        else "auto"
    )
    return runtime, resolved_engine


def is_unbuildable_hosted_qlib(code: Any) -> bool:
    """纯模板 Qlib 配置在托管沙箱里必然构建失败，启动时应提前拦截。

    命中条件（同时满足）：
    - 源码有 STRATEGY_CONFIG 字面量（即非手写 generate_trade_decision 逻辑）；
    - 源码顶层没有覆写 generate_trade_decision（即可执行的用户逻辑）；
    - 配置里没有 model（kwargs 或顶层）。
    命中即沙箱 `cls(**kwargs)` 在 qlib signal 初始化里抛
    ModuleNotFoundError（None is passed in as parameters as module_path），
    策略秒死并留下 ghost 运行态；与其崩进去，不如发射前 422。
    有 model 或有 generate_trade_decision 覆写的一律放行。
    """
    cls = extract_strategy_class(code)
    if not cls:
        return False
    if not isinstance(code, str) or not code.strip():
        return False
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "generate_trade_decision":
                return False
    try:
        config = _extract_strategy_config_dict(tree)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False
    if not isinstance(config, dict):
        return False
    kwargs = config.get("kwargs")
    if isinstance(kwargs, dict) and kwargs.get("model") not in (None, ""):
        return False
    if config.get("model") not in (None, ""):
        return False
    return True


def _extract_strategy_config_dict(tree: ast.Module) -> dict | None:
    """从已解析 AST 取 STRATEGY_CONFIG 字面量（非字面量抛 ValueError）。"""
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node]
        if not any(
            isinstance(t, ast.Name) and t.id == "STRATEGY_CONFIG" for t in targets
        ):
            continue
        config = ast.literal_eval(node.value)
        return config if isinstance(config, dict) else None
    return None


def sim_allow_degraded_custom_strategy() -> bool:
    """Env gate for Phase 0 rollback/escape hatch.

    Default False (block). Set SIM_ALLOW_DEGRADED_CUSTOM_STRATEGY=true to
    restore the old behavior with an explicit `degraded=true` mark.
    """
    return os.environ.get("SIM_ALLOW_DEGRADED_CUSTOM_STRATEGY", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
