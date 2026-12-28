"""Unified strategy parameter classification across backtest, replay, and simulation.

One strategy file can declare both backtest-only settings (date window, fees,
slippage, initial cash) and simulation-only settings (rebalance time, live
quote hints). Each runtime mode enforces common parameters and automatically
ignores parameters belonging only to the other runtime, recording them in
``ctx.ignored_params`` for audit logs instead of crashing.
"""

from __future__ import annotations

VALID_RUNTIME_MODES: frozenset[str] = frozenset({"backtest", "replay", "simulation"})

COMMON_ATTRS: frozenset[str] = frozenset(
    {
        "universe",
        "stock_pool",
        "max_position_per_stock",
        "max_positions",
        "max_gross",
        "signal_lag_days",
        "freq",
    }
)

BACKTEST_ONLY_ATTRS: frozenset[str] = frozenset(
    {
        "start",
        "end",
        "cash",
        "benchmark",
        "commission",
        "slippage",
        "tax_sell",
        "transfer_fee",
        "deal_price",
        "engine",
        "execution_model",
    }
)

SIMULATION_ONLY_ATTRS: frozenset[str] = frozenset(
    {
        "rebalance_time",
        "live_quote",
        "order_timeout_seconds",
        "auto_reconnect",
    }
)


def normalize_runtime_mode(mode: str | None) -> str:
    value = str(mode or "backtest").strip().lower()
    if value not in VALID_RUNTIME_MODES:
        raise ValueError(
            f"runtime mode {mode!r} must be one of {sorted(VALID_RUNTIME_MODES)}"
        )
    return value


def should_ignore_attr(mode: str, key: str) -> bool:
    """Return True when ``key`` belongs solely to another runtime mode."""
    normalized = normalize_runtime_mode(mode)
    if normalized in {"replay", "simulation"} and key in BACKTEST_ONLY_ATTRS:
        return True
    if normalized == "backtest" and key in SIMULATION_ONLY_ATTRS:
        return True
    return False
