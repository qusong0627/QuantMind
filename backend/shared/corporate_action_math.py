"""Pure calculations shared by simulation, replay, and Pandas backtests."""

from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True, slots=True)
class CorporateActionEffects:
    eligible_quantity: float
    dividend_cash: float
    share_multiplier: float
    bonus_quantity_delta: float
    rights_quantity: float
    rights_cost: float
    rights_subscribed: bool
    rights_skip_reason: str | None


def _nonnegative(value: float, *, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"corporate action {name} must be numeric") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"corporate action {name} must be finite and nonnegative")
    return number


def share_action_multiplier(action_type: str, share_ratio: float) -> float:
    """Return the share multiplier for one supported share action."""
    normalized = str(action_type or "").strip().lower()
    ratio = _nonnegative(share_ratio, name="share_ratio")
    if normalized in {"bonus_share", "rights_issue"}:
        multiplier = 1.0 + ratio
    elif normalized in {"split", "reverse_split"}:
        if ratio <= 0:
            raise ValueError("corporate action split ratio must be positive")
        multiplier = ratio
    elif normalized in {"dividend", ""}:
        multiplier = 1.0
    else:
        raise ValueError(f"unsupported corporate action type: {normalized}")
    if not math.isfinite(multiplier) or multiplier <= 0:
        raise ValueError("corporate action produced a nonpositive share multiplier")
    return multiplier


def calculate_corporate_action_effects(
    *,
    eligible_quantity: float,
    cash_dividend_per_share: float = 0.0,
    bonus_ratio: float = 0.0,
    split_multiplier: float = 1.0,
    rights_ratio: float = 0.0,
    rights_price: float = 0.0,
    available_cash: float = 0.0,
    rights_auto_subscribe: bool = True,
) -> CorporateActionEffects:
    """Calculate a combined action once from the pre-action eligibility base.

    Cash dividends, bonus shares, and rights shares all use the same
    ``eligible_quantity`` captured before any component changes the lots.
    Rights are all-or-nothing, matching the existing simulation service.
    """
    quantity = _nonnegative(eligible_quantity, name="eligible_quantity")
    dividend = _nonnegative(
        cash_dividend_per_share, name="cash_dividend_per_share"
    )
    bonus = _nonnegative(bonus_ratio, name="bonus_ratio")
    split = _nonnegative(split_multiplier, name="split_multiplier")
    rights = _nonnegative(rights_ratio, name="rights_ratio")
    price = _nonnegative(rights_price, name="rights_price")
    cash = _nonnegative(available_cash, name="available_cash")
    if rights > 0 and price <= 0:
        raise ValueError("corporate action rights price must be positive")
    if split <= 0:
        raise ValueError("corporate action split multiplier must be positive")

    multiplier = split * (1.0 + bonus)
    dividend_cash = round(quantity * dividend, 4)
    bonus_delta = round(quantity * (multiplier - 1.0), 6)
    rights_quantity = round(quantity * rights, 6)
    rights_cost = round(rights_quantity * price, 4)
    cash_after_dividend = cash + dividend_cash
    subscribed = False
    skip_reason = None
    if rights_quantity > 0:
        if not rights_auto_subscribe:
            skip_reason = "auto_subscribe_disabled"
        elif cash_after_dividend + 1e-6 < rights_cost:
            skip_reason = "insufficient_cash"
        else:
            subscribed = True
    if not subscribed:
        rights_quantity = 0.0
        rights_cost = 0.0

    return CorporateActionEffects(
        eligible_quantity=quantity,
        dividend_cash=dividend_cash,
        share_multiplier=multiplier,
        bonus_quantity_delta=bonus_delta,
        rights_quantity=rights_quantity,
        rights_cost=rights_cost,
        rights_subscribed=subscribed,
        rights_skip_reason=skip_reason,
    )


def adjust_lot_cost_for_dividend(
    *,
    quantity_open: float,
    cost_price: float,
    cash_dividend_per_share: float,
) -> tuple[float, float]:
    """Apply the simulation's gross per-share cost reduction to one lot."""
    quantity = _nonnegative(quantity_open, name="quantity_open")
    price = _nonnegative(cost_price, name="cost_price")
    dividend = _nonnegative(
        cash_dividend_per_share, name="cash_dividend_per_share"
    )
    adjusted_price = round(max(0.0, price - dividend), 6)
    adjusted_amount = round(adjusted_price * quantity, 6)
    return adjusted_price, adjusted_amount


def adjust_lot_for_share_action(
    *,
    quantity_open: float,
    quantity_remaining: float,
    cost_amount: float,
    multiplier: float,
) -> tuple[float, float, float]:
    """Scale lot shares while preserving aggregate acquisition cost."""
    opened = _nonnegative(quantity_open, name="quantity_open")
    remaining = _nonnegative(quantity_remaining, name="quantity_remaining")
    amount = _nonnegative(cost_amount, name="cost_amount")
    ratio = _nonnegative(multiplier, name="share_multiplier")
    if ratio <= 0:
        raise ValueError("corporate action share multiplier must be positive")
    if remaining > opened + 1e-6:
        raise ValueError("corporate action remaining quantity exceeds open quantity")
    new_open = round(opened * ratio, 6)
    new_remaining = round(remaining * ratio, 6)
    new_cost_price = round(amount / new_open, 6) if new_open > 0 else 0.0
    return new_open, new_remaining, new_cost_price
