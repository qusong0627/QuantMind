"""Strategy protocol types shared by later backtest and simulation phases.

Importing this package does not start a run. Simulation launch still uses
``backend.shared.strategy_config.detect_strategy_runtime``.
"""

from backend.shared.strategy_runtime.dispatch import (
    StrategyDispatch,
    StrategyDispatchError,
    http_error_detail,
    pandas_backtest_enabled,
    pandas_vectorized_backtest_enabled,
    require_strategy_engine_enabled,
    resolve_strategy_dispatch,
    resolve_strategy_execution_mode,
)
from backend.shared.strategy_runtime.intent import OrderIntent
from backend.shared.strategy_runtime.pool_preflight import (
    StrategyPoolPreflightError,
    resolve_strategy_pool_snapshot,
)
from backend.shared.strategy_runtime.protocol import (
    ProtocolInspection,
    ProtocolKind,
    classify_strategy_protocol,
    detect_strategy_protocol,
)
from backend.shared.strategy_runtime.spec import (
    StrategyRunSpec,
    StrategyRunSpecError,
    build_strategy_run_spec,
    spec_from_source,
)
from backend.shared.strategy_runtime.targets import (
    TargetBook,
    TargetWeight,
    TargetWeightError,
    target_book_to_intents,
    validate_target_frame,
)

__all__ = [
    "OrderIntent",
    "StrategyDispatch",
    "StrategyDispatchError",
    "ProtocolInspection",
    "ProtocolKind",
    "StrategyPoolPreflightError",
    "StrategyRunSpec",
    "StrategyRunSpecError",
    "TargetBook",
    "TargetWeight",
    "TargetWeightError",
    "build_strategy_run_spec",
    "classify_strategy_protocol",
    "detect_strategy_protocol",
    "http_error_detail",
    "pandas_backtest_enabled",
    "pandas_vectorized_backtest_enabled",
    "require_strategy_engine_enabled",
    "resolve_strategy_dispatch",
    "resolve_strategy_execution_mode",
    "resolve_strategy_pool_snapshot",
    "spec_from_source",
    "target_book_to_intents",
    "validate_target_frame",
]
