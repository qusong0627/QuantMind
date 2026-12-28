"""Pure decision kernel for the CompoundPlan daily simulation strategy.

This module consumes an explicit, as-of-fenced price snapshot and account state.
It performs no IO and never executes uploaded strategy source.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

from backend.shared.stock_utils import StockCodeUtil


# Qlib may represent adjusted-share quantities as floats. Tiny representation
# residue must not keep a completely sold position occupying a portfolio slot.
_QUANTITY_EPSILON = 1e-6


def compound_plan_client_order_id(decision_id: Any, symbol: str, side: str) -> str:
    """Stable order id shared by execution and decision report reconstruction."""
    normalized_symbol = StockCodeUtil.to_suffix(str(symbol or ""))
    normalized_side = str(side or "").strip().upper()
    if normalized_side not in {"BUY", "SELL"}:
        raise ValueError("compound plan order side must be BUY or SELL")
    return hashlib.sha256(
        f"compound-plan:v1:{decision_id}:{normalized_symbol}:{normalized_side}".encode()
    ).hexdigest()


@dataclass(frozen=True)
class CompoundPlanConfig:
    max_positions: int = 25
    daily_buy: int = 5
    hold_days: int = 5
    weekly_ma: int = 20
    weekly_slope_lag: int = 4
    daily_fast: int = 5
    daily_slow: int = 10
    max_day_gain: float = 0.095
    min_day_loss: float = -0.095
    min_price: float = 2.0
    trend_bonus: float = 1.5
    base_risk: float = 1.0
    dd_trigger: float = 0.12
    dd_cut: float = 0.7
    dd_stop: float = 0.18
    dd_stop_cut: float = 0.4
    weight_by_score: bool = True
    min_order_value: float = 1000.0


COMPOUND_PLAN_CONFIG_KEYS = frozenset(
    {
        "max_positions",
        "daily_buy",
        "hold_days",
        "weekly_ma",
        "weekly_slope_lag",
        "daily_fast",
        "daily_slow",
        "max_day_gain",
        "min_day_loss",
        "min_price",
        "trend_bonus",
        "weight_by_score",
        "risk_degree",
        "dd_trigger",
        "dd_cut",
        "dd_stop",
        "dd_stop_cut",
    }
)
COMPOUND_PLAN_COMPATIBILITY_KEYS = frozenset(
    {
        "simulation_runtime",
        "market",
        "signal",
        "topk",
        "n_drop",
        "hold_thresh",
        "rebalance_days",
        "only_tradable",
        "account_stop_loss",
        "buy_mode",
        "index_filter",
        "position_stop_loss",
        "cooldown_days",
        "exit_on_weekly_break",
    }
)


def compound_plan_config_from_kwargs(
    kwargs: Mapping[str, Any],
) -> CompoundPlanConfig:
    """Translate reviewed v4 kwargs and reject settings this adapter cannot honor."""
    supported = COMPOUND_PLAN_CONFIG_KEYS
    compatibility = {
        "simulation_runtime": "compound_plan",
        "market": "CN",
        "signal": "<PRED>",
        "topk": 25,
        "n_drop": 5,
        "hold_thresh": 1,
        "rebalance_days": 1,
        "only_tradable": True,
        "account_stop_loss": 0.0,
        "buy_mode": "macd",
        "index_filter": False,
        "position_stop_loss": 0.0,
        "cooldown_days": 0,
        "exit_on_weekly_break": False,
    }
    unknown = set(kwargs).difference(supported | compatibility.keys())
    if unknown:
        raise ValueError(f"unsupported CompoundPlan settings: {sorted(unknown)}")
    for key, expected in compatibility.items():
        actual = kwargs.get(key)
        if key == "market" and isinstance(actual, str):
            actual = actual.upper()
        if key == "market" and actual == "A":
            continue
        if key in kwargs and actual != expected:
            raise ValueError(f"unsupported CompoundPlan setting: {key}")

    values = {key: kwargs[key] for key in supported if key in kwargs}
    if "risk_degree" in values:
        values["base_risk"] = values.pop("risk_degree")
    for key in {
        "max_positions",
        "daily_buy",
        "hold_days",
        "weekly_ma",
        "weekly_slope_lag",
        "daily_fast",
        "daily_slow",
    } & values.keys():
        raw = values[key]
        try:
            parsed = int(raw)
            if isinstance(raw, bool) or float(raw) != parsed:
                raise ValueError
            values[key] = parsed
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{key} must be an integer") from exc
    for key in {
        "max_day_gain",
        "min_day_loss",
        "min_price",
        "trend_bonus",
        "base_risk",
        "dd_trigger",
        "dd_cut",
        "dd_stop",
        "dd_stop_cut",
    } & values.keys():
        try:
            values[key] = float(values[key])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be numeric") from exc
    if "weight_by_score" in values and not isinstance(values["weight_by_score"], bool):
        raw = str(values["weight_by_score"]).strip().lower()
        if raw not in {"true", "1", "yes", "false", "0", "no"}:
            raise ValueError("weight_by_score must be a boolean")
        values["weight_by_score"] = raw in {"true", "1", "yes"}
    config = CompoundPlanConfig(**values)
    _validate_config(config)
    return config


@dataclass(frozen=True)
class CompoundPlanDecision:
    trade_date: date
    signal_date: date
    risk_degree: float
    peak_equity: float
    trend_gate_std: float
    selected_symbols: tuple[str, ...]
    sell_intents: tuple[dict[str, Any], ...]
    buy_intents: tuple[dict[str, Any], ...]
    skipped: tuple[dict[str, str], ...]
    next_state: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["trade_date"] = self.trade_date.isoformat()
        value["signal_date"] = self.signal_date.isoformat()
        value["selected_symbols"] = list(self.selected_symbols)
        value["sell_intents"] = list(self.sell_intents)
        value["buy_intents"] = list(self.buy_intents)
        value["skipped"] = list(self.skipped)
        return value


def _to_date(value: Any, label: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return pd.Timestamp(value).date()
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"{label} must be a valid date") from exc


def _finite(value: Any, label: str, *, minimum: float | None = None) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be numeric") from exc
    if not math.isfinite(result) or (minimum is not None and result < minimum):
        raise ValueError(f"{label} is outside its valid range")
    return result


def _validate_config(config: CompoundPlanConfig) -> None:
    integer_fields = (
        "max_positions",
        "daily_buy",
        "hold_days",
        "weekly_ma",
        "weekly_slope_lag",
        "daily_fast",
        "daily_slow",
    )
    for field in integer_fields:
        value = getattr(config, field)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{field} must be an integer")
        if (field == "weekly_slope_lag" and value < 0) or (
            field != "weekly_slope_lag" and value <= 0
        ):
            if field == "weekly_slope_lag":
                raise ValueError("weekly_slope_lag must not be negative")
            raise ValueError(f"{field} must be positive")
    if config.daily_fast >= config.daily_slow:
        raise ValueError(
            "weekly_slope_lag and daily moving-average windows are invalid"
        )
    if config.min_day_loss >= config.max_day_gain:
        raise ValueError("min_day_loss must be below max_day_gain")
    for field in (
        "max_day_gain",
        "min_day_loss",
        "min_price",
        "trend_bonus",
        "base_risk",
        "dd_trigger",
        "dd_cut",
        "dd_stop",
        "dd_stop_cut",
        "min_order_value",
    ):
        _finite(
            getattr(config, field),
            field,
            minimum=0.0 if field != "min_day_loss" else None,
        )
    if config.base_risk > 1 or config.dd_cut > 1 or config.dd_stop_cut > 1:
        raise ValueError("risk multipliers cannot exceed 1")
    if config.dd_trigger >= config.dd_stop:
        raise ValueError("dd_trigger must be below dd_stop")


def _build_trend_gate(
    price_history: pd.DataFrame,
    *,
    signal_date: date,
    symbols: Sequence[str],
    config: CompoundPlanConfig,
) -> pd.Series:
    required = {"trade_date", "symbol", "high", "low", "close"}
    missing = required.difference(price_history.columns)
    if missing:
        raise ValueError(f"price history missing columns: {sorted(missing)}")
    if price_history.empty:
        raise ValueError("price history is empty")

    data = price_history.loc[:, ["trade_date", "symbol", "high", "low", "close"]].copy()
    data["trade_date"] = pd.to_datetime(
        data["trade_date"], errors="coerce"
    ).dt.normalize()
    data["symbol"] = data["symbol"].map(StockCodeUtil.to_suffix)
    for field in ("high", "low", "close"):
        data[field] = pd.to_numeric(data[field], errors="coerce")
    data = data.dropna(subset=["trade_date", "symbol", "close"])
    data = data[data["trade_date"] <= pd.Timestamp(signal_date)]
    data = data[data["symbol"].isin(symbols)]
    data = data.sort_values(["trade_date", "symbol"], kind="stable")
    if data.empty or data["trade_date"].max().date() != signal_date:
        raise ValueError("price history does not contain the exact signal date")
    if data.duplicated(["trade_date", "symbol"]).any():
        raise ValueError("price history has duplicate symbol/date rows")

    close = data.pivot(
        index="trade_date", columns="symbol", values="close"
    ).sort_index()
    close = close.replace(0.0, np.nan)

    ma_fast = close.rolling(
        config.daily_fast, min_periods=max(2, config.daily_fast - 1)
    ).mean()
    ma_slow = close.rolling(
        config.daily_slow, min_periods=max(2, config.daily_slow - 1)
    ).mean()
    ret1 = close.pct_change(fill_method=None)
    daily_ok = (
        (close > ma_fast)
        & (ma_fast > ma_slow)
        & (ret1 < config.max_day_gain)
        & (ret1 > config.min_day_loss)
        & (close > config.min_price)
    )

    dif = (
        close.ewm(span=12, adjust=False).mean()
        - close.ewm(span=26, adjust=False).mean()
    )
    dea = dif.ewm(span=9, adjust=False).mean()
    daily_ok &= dif > dea

    weekly = close.resample("W-FRI").last()
    weekly_ma = weekly.rolling(
        config.weekly_ma,
        min_periods=max(3, config.weekly_ma // 2),
    ).mean()
    weekly_up = (weekly > weekly_ma) & (
        weekly_ma > weekly_ma.shift(config.weekly_slope_lag)
    )
    weekly_daily = weekly_up.reindex(close.index, method="ffill")
    gate = daily_ok & weekly_daily.reindex(
        index=close.index, columns=close.columns, fill_value=False
    )
    return (
        gate.loc[pd.Timestamp(signal_date)].reindex(symbols).fillna(False).astype(bool)
    )


def decide_compound_plan(
    *,
    signals: Sequence[Mapping[str, Any]],
    price_history: pd.DataFrame,
    signal_date: date,
    trade_date: date,
    trading_dates: Sequence[date],
    positions: Mapping[str, Mapping[str, Any]],
    fill_batches: Sequence[Mapping[str, Any]],
    tradable_symbols: Sequence[str],
    buy_tradable_symbols: Sequence[str] | None = None,
    sell_tradable_symbols: Sequence[str] | None = None,
    reserved_symbols: Sequence[str] = (),
    execution_prices: Mapping[str, float] | None = None,
    cash: float,
    total_asset: float,
    equity: float,
    state: Mapping[str, Any] | None = None,
    config: CompoundPlanConfig = CompoundPlanConfig(),
) -> CompoundPlanDecision:
    """Return a deterministic order plan and JSON state proposal.

    Signals must contain the complete declared universe. Prices are clipped to
    ``signal_date`` before indicators are computed; the current execution quote
    is supplied separately by the trusted simulation execution layer.
    """
    _validate_config(config)
    asof = _to_date(signal_date, "signal_date")
    target = _to_date(trade_date, "trade_date")
    if target <= asof:
        raise ValueError("trade_date must follow signal_date")

    calendar = [_to_date(day, "trading_date") for day in trading_dates]
    if calendar != sorted(set(calendar)):
        raise ValueError("trading_dates must be unique and ascending")
    day_index = {day: index for index, day in enumerate(calendar)}
    if asof not in day_index or target not in day_index:
        raise ValueError("signal_date and trade_date must be in the trading calendar")

    normalized_signals: dict[str, float] = {}
    for row in signals:
        symbol = StockCodeUtil.to_suffix(str(row.get("symbol") or ""))
        score = _finite(row.get("score"), f"score[{symbol}]")
        if symbol in normalized_signals:
            raise ValueError(f"duplicate signal symbol: {symbol}")
        normalized_signals[symbol] = score
    if not normalized_signals:
        normalized_signals = {}
    symbols = sorted(normalized_signals)
    if symbols:
        gate = _build_trend_gate(
            price_history,
            signal_date=asof,
            symbols=symbols,
            config=config,
        )
        score_values = np.asarray(list(normalized_signals.values()), dtype=float)
        std = float(np.std(score_values, ddof=0))
        if not math.isfinite(std) or std <= 0:
            std = 0.0
        adjusted = {
            symbol: score
            + (config.trend_bonus * std if bool(gate.get(symbol, False)) else 0.0)
            for symbol, score in normalized_signals.items()
        }
    else:
        gate = pd.Series(dtype=bool)
        std = 0.0
        adjusted = {}

    tenant_positions: dict[str, Mapping[str, Any]] = {}
    for raw_symbol, position in positions.items():
        symbol = StockCodeUtil.to_suffix(str(raw_symbol))
        if symbol in tenant_positions:
            raise ValueError(f"duplicate position symbol: {symbol}")
        tenant_positions[symbol] = position
    held = {
        symbol
        for symbol, position in tenant_positions.items()
        if _finite(
            position.get("volume", position.get("quantity", 0)),
            f"position[{symbol}]",
            minimum=0,
        )
        > 0
    }

    sell_quantities: dict[str, float] = {}
    skipped: list[dict[str, str]] = []
    for batch in fill_batches:
        symbol = StockCodeUtil.to_suffix(str(batch.get("symbol") or ""))
        remaining = _finite(
            batch.get("remaining_quantity", batch.get("quantity", 0)),
            f"batch[{symbol}].remaining_quantity",
            minimum=0,
        )
        if remaining <= 0:
            continue
        entry_date = _to_date(batch.get("entry_trade_date"), "entry_trade_date")
        if entry_date not in day_index:
            if entry_date > target:
                raise ValueError(f"entry date follows trade date: {entry_date}")
            # Old batches outside the bounded history window are already due.
            if entry_date < calendar[0]:
                sell_quantities[symbol] = sell_quantities.get(symbol, 0.0) + remaining
                continue
            raise ValueError(
                f"entry date is missing from trading calendar: {entry_date}"
            )
        if day_index[target] - day_index[entry_date] >= config.hold_days:
            sell_quantities[symbol] = sell_quantities.get(symbol, 0.0) + remaining

    legacy_tradable = {StockCodeUtil.to_suffix(symbol) for symbol in tradable_symbols}
    buy_tradable = {
        StockCodeUtil.to_suffix(symbol)
        for symbol in (
            buy_tradable_symbols
            if buy_tradable_symbols is not None
            else legacy_tradable
        )
    }
    sell_tradable = {
        StockCodeUtil.to_suffix(symbol)
        for symbol in (
            sell_tradable_symbols
            if sell_tradable_symbols is not None
            else legacy_tradable
        )
    }
    sell_intents: list[dict[str, Any]] = []
    fully_sold: set[str] = set()
    for symbol in sorted(sell_quantities):
        if symbol not in sell_tradable:
            skipped.append({"symbol": symbol, "reason": "due_exit_not_tradable"})
            continue
        position = tenant_positions.get(symbol)
        volume = _finite(
            (position or {}).get("volume", (position or {}).get("quantity", 0)),
            f"position[{symbol}].volume",
            minimum=0,
        )
        available = _finite(
            (position or {}).get(
                "available_volume",
                (position or {}).get("available_quantity", volume),
            ),
            f"position[{symbol}].available_volume",
            minimum=0,
        )
        quantity = min(sell_quantities[symbol], volume, available)
        if quantity <= 0:
            skipped.append({"symbol": symbol, "reason": "due_exit_not_available_t1"})
            continue
        sell_intents.append(
            {
                "symbol": symbol,
                "side": "SELL",
                "quantity": quantity,
                "reason": "T+5到期",
            }
        )
        if volume > 0 and quantity >= volume - _QUANTITY_EPSILON:
            fully_sold.add(symbol)

    reserved = {StockCodeUtil.to_suffix(symbol) for symbol in reserved_symbols}
    outstanding_for_slots = held - fully_sold
    held_slots = len(outstanding_for_slots | (reserved - held))
    free_slots = max(0, config.max_positions - held_slots)
    prior_today = (
        state.get("daily_buy_symbols", {}) if isinstance(state, Mapping) else {}
    )
    today_key = target.isoformat()
    already_reserved = {
        StockCodeUtil.to_suffix(symbol)
        for symbol in (
            prior_today.get(today_key, []) if isinstance(prior_today, Mapping) else []
        )
    }
    capacity = max(0, min(config.daily_buy - len(already_reserved), free_slots))
    buy_candidates = [
        symbol
        for symbol in normalized_signals
        if symbol not in held
        and symbol not in reserved
        and symbol not in already_reserved
    ]
    buy_candidates = [symbol for symbol in buy_candidates if symbol in buy_tradable]
    buy_candidates.sort(key=lambda symbol: (-adjusted[symbol], symbol))
    selected = buy_candidates[:capacity]

    cash_value = _finite(cash, "cash", minimum=0)
    asset_value = _finite(total_asset, "total_asset", minimum=0)
    equity_value = _finite(equity, "equity", minimum=0)
    prior_peak = 0.0
    if isinstance(state, Mapping) and state.get("peak_equity") is not None:
        prior_peak = _finite(state["peak_equity"], "peak_equity", minimum=0)
    peak = max(prior_peak, equity_value)
    drawdown = 0.0 if peak <= 0 else max(0.0, 1.0 - equity_value / peak)
    risk = config.base_risk
    if drawdown >= config.dd_stop:
        risk = min(risk, config.base_risk * config.dd_stop_cut)
    elif drawdown >= config.dd_trigger:
        risk = min(risk, config.base_risk * config.dd_cut)

    slot_budget = asset_value * risk / config.max_positions
    weights = [max(adjusted[symbol], 0.0) + 1e-9 for symbol in selected]
    if selected and config.weight_by_score:
        total_weight = sum(weights)
        budgets = [
            slot_budget * len(selected) * weight / total_weight for weight in weights
        ]
    else:
        budgets = [slot_budget for _ in selected]
    price_by_symbol = {
        StockCodeUtil.to_suffix(symbol): _finite(
            price, f"execution_price[{symbol}]", minimum=0
        )
        for symbol, price in (execution_prices or {}).items()
    }
    expected_sale_proceeds = sum(
        float(intent["quantity"]) * price_by_symbol.get(str(intent["symbol"]), 0.0)
        for intent in sell_intents
    )
    cash_cap = (
        (cash_value + expected_sale_proceeds) / len(selected) if selected else 0.0
    )
    buy_intents = []
    for symbol, budget in zip(selected, budgets, strict=True):
        requested_cash = min(budget, cash_cap)
        if requested_cash <= config.min_order_value:
            skipped.append({"symbol": symbol, "reason": "budget_below_minimum"})
            continue
        buy_intents.append(
            {
                "symbol": symbol,
                "side": "BUY",
                "requested_cash": float(requested_cash),
                "adjusted_score": float(adjusted[symbol]),
                "trend_gate": bool(gate.get(symbol, False)),
                "reason": "复利计划趋势加权选股",
            }
        )

    next_daily = dict(prior_today) if isinstance(prior_today, Mapping) else {}
    next_daily[today_key] = sorted(
        already_reserved | {item["symbol"] for item in buy_intents}
    )
    next_state = {
        **(dict(state) if isinstance(state, Mapping) else {}),
        "schema_version": 1,
        "peak_equity": float(peak),
        "daily_buy_symbols": next_daily,
    }
    return CompoundPlanDecision(
        trade_date=target,
        signal_date=asof,
        risk_degree=float(risk),
        peak_equity=float(peak),
        trend_gate_std=float(std),
        selected_symbols=tuple(selected),
        sell_intents=tuple(sell_intents),
        buy_intents=tuple(buy_intents),
        skipped=tuple(skipped),
        next_state=next_state,
    )
