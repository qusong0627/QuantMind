"""A-share execution convention shared by pandas backtests and paper trading.

Qlib backtests keep ``QlibBacktestRequest`` defaults (``deal_price=open``,
commission ``0.00025``, cash ``1e8``). Those curves stay in factor space and
are labeled ``price_basis=qlib_factor``.

Pandas backtests (backtest center, Strategy Lab, AI-IDE) and paper trading
use :class:`MatchConfig` so the same unadjusted bar produces the same fill:

- price mode ``close``
- commission ``0.0003``, minimum 5 yuan
- stamp duty ``0.0005`` (sell only), transfer fee ``0.00001``
- slippage 5 bps

A new pandas backtest that does not set cash uses ``1_000_000``. Paper
trading uses the simulation account, not this constant.

Enable the pandas product path with ``PANDAS_BACKTEST_ENABLED=true``. The
vectorized batch path stays behind ``PANDAS_BACKTEST_VECTORIZED_ENABLED``.
"""

from __future__ import annotations

from typing import Any

from backend.services.simulation.services.ashare_matcher import MatchConfig

PANDAS_INITIAL_CASH = 1_000_000.0
UNSPECIFIED_UNIVERSE = "all"


def pandas_match_config() -> MatchConfig:
    """The single A-share matcher configuration for pandas and paper fills."""

    return MatchConfig()


def pandas_execution_defaults() -> dict[str, Any]:
    """Field values applied when a pandas caller omits them."""

    config = pandas_match_config()
    return {
        "deal_price": config.price_mode,
        "commission": config.commission_rate,
        "min_commission": config.commission_min,
        "stamp_duty": config.stamp_duty_rate,
        "transfer_fee": config.transfer_fee_rate,
        "slippage": config.slippage_bps / 10_000,
        "initial_capital": PANDAS_INITIAL_CASH,
    }


def apply_pandas_request_defaults(request: Any) -> None:
    """Replace omitted Qlib schema defaults on one pandas request.

    Normalize slippage before the full schema crosses the queue. Fixed bps
    take precedence over the legacy coefficient, including explicit zero.
    """

    explicit = set(getattr(request, "model_fields_set", ()) or ())
    defaults = pandas_execution_defaults()
    if "deal_price" not in explicit:
        request.deal_price = defaults["deal_price"]
    if "commission" not in explicit:
        request.commission = defaults["commission"]
    if "min_commission" not in explicit:
        request.min_commission = defaults["min_commission"]
    if "stamp_duty" not in explicit:
        request.stamp_duty = defaults["stamp_duty"]
    if "transfer_fee" not in explicit:
        request.transfer_fee = defaults["transfer_fee"]
    if "initial_capital" not in explicit:
        request.initial_capital = defaults["initial_capital"]
    if "execution_slippage_bps" in explicit:
        if request.execution_slippage_bps == 0:
            request.impact_cost_coefficient = 0.0
    else:
        if "impact_cost_coefficient" not in explicit:
            request.impact_cost_coefficient = defaults["slippage"]
        request.execution_slippage_bps = request.impact_cost_coefficient * 10_000


def pandas_deal_price(value: Any | None) -> str:
    if value in {None, ""}:
        return str(pandas_execution_defaults()["deal_price"])
    return str(value)


def pandas_universe_argument(value: Any | None) -> Any:
    """``all`` means the strategy must declare the symbol list itself."""

    if value is None:
        return None
    if isinstance(value, str) and value.strip().lower() in {"", UNSPECIFIED_UNIVERSE}:
        return None
    return value
