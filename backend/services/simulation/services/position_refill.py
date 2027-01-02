"""Cash and position accounting for A-share equal-weight simulation refills."""

import math

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.simulation.models.order import SimOrder
from backend.services.simulation.models.order_v2 import SimulationOrderV2
from backend.services.simulation.services.execution_engine import (
    cn_commission_and_transfer_fee,
)
from backend.services.simulation.services.market_rules import (
    infer_market,
    lot_size_for_symbol,
    market_fill_price,
)
from backend.services.simulation.services.rebalance_calculator import (
    Order,
    Quote,
    SimulationAccount,
    StrategyConfig,
    WeightMode,
)
from backend.services.trade_shared.trade_config import settings
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.utc_datetime import utc_now


def supports_position_refill(strategy: StrategyConfig, market: str) -> bool:
    return (
        market == "CN"
        and strategy.weight_mode == WeightMode.EQUAL
        and not strategy.dynamic_exposure
        and strategy.target_exposure >= 0.999
        and strategy.topk > 0
    )


def held_symbols(account: SimulationAccount) -> set[str]:
    return {
        StockCodeUtil.normalize(symbol)
        for symbol, position in account.positions.items()
        if float(position.get("volume") or 0) > 0
    }


def _buy_cost(quantity: float, price: float) -> float:
    gross = quantity * price
    return gross + sum(cn_commission_and_transfer_fee(gross))


def size_refill_order(
    symbol: str,
    quote: Quote,
    target_value: float,
    available_cash: float,
) -> tuple[Order | None, str | None]:
    fill_price = market_fill_price(
        quote.current_price,
        "buy",
        settings.SIMULATION_SLIPPAGE_BPS,
    )
    lot = lot_size_for_symbol(symbol)
    if available_cash <= 0:
        return None, "insufficient_cash"
    if not math.isfinite(fill_price) or fill_price <= 0 or target_value <= 0:
        return None, "lot_size"
    # Match the fee floor and proportional fee used at execution.
    gross_limit = min(
        (target_value - settings.SIMULATION_COMMISSION_MIN) / 1.00001,
        target_value / (1 + settings.SIMULATION_COMMISSION_RATE + 0.00001),
    )
    quantity = int(gross_limit // (fill_price * lot)) * lot
    if quantity > 0 and _buy_cost(quantity, fill_price) > target_value:
        quantity -= lot
    if quantity <= 0:
        return None, "lot_size"
    if _buy_cost(quantity, fill_price) > available_cash + 1e-8:
        return None, "insufficient_cash"
    return Order(symbol, "BUY", quantity, quote.current_price, "目标持仓补位"), None


async def pending_buy_reservations(
    db: AsyncSession,
    *,
    tenant_id: str,
    user_id: int,
    quotes: dict[str, Quote],
) -> tuple[set[str], float]:
    order = SimulationOrderV2
    rows = await db.execute(
        select(
            order.symbol,
            order.price,
            order.quantity,
            order.order_type,
            SimOrder.filled_quantity,
        )
        .outerjoin(SimOrder, SimOrder.id == order.legacy_order_id)
        .where(
            order.tenant_id == tenant_id,
            order.user_id == str(user_id),
            order.side == "buy",
            order.position_side == "long",
            order.status.in_(("pending", "submitted", "partially_filled")),
            or_(
                order.expires_at.is_(None),
                order.expires_at > utc_now().replace(tzinfo=None),
            ),
        )
    )
    pending = set()
    reserved = 0.0
    for symbol, limit_price, quantity, order_type, filled in rows:
        if infer_market(symbol).value != "CN":
            continue
        remaining = max(0.0, float(quantity or 0) - float(filled or 0))
        if not remaining:
            continue
        code = StockCodeUtil.normalize(symbol)
        pending.add(code)
        if order_type == "limit" and limit_price and limit_price > 0:
            price = float(limit_price)
        else:
            quote = quotes.get(code)
            reference = quote.current_price if quote else float(limit_price or 0)
            price = market_fill_price(
                reference, "buy", settings.SIMULATION_SLIPPAGE_BPS
            )
        reserved += _buy_cost(remaining, price) if price > 0 else float("inf")
    return pending, reserved
