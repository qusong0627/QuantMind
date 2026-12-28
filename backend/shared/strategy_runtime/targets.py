"""Target-weight table produced by ``generate`` and consumed later by brokers.

Validation normalizes symbols to the suffix form and checks weights. It does
not place orders, size lots, or read market data.
"""

from __future__ import annotations

import math
import numbers
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pandas as pd

from backend.shared.stock_utils import StockCodeUtil
from backend.shared.strategy_runtime.intent import OrderIntent

_SYMBOL_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")
_ALLOWED_COLUMNS = frozenset(
    {"symbol", "target_weight", "score", "target_qty", "reason", "trade_date"}
)
_WEIGHT_TOLERANCE = 1e-8
_MAX_GROSS_LIMIT = 5.0
_REASON_LIMIT = 200
_QTY_LIMIT = 10_000_000


class TargetWeightError(ValueError):
    """The target table cannot be turned into broker intents."""


@dataclass(frozen=True, slots=True)
class TargetWeight:
    symbol: str
    target_weight: float
    score: float | None = None
    target_qty: int | None = None
    reason: str = ""
    trade_date: date | None = None


@dataclass(frozen=True, slots=True)
class TargetBook:
    """One or more daily target cross-sections."""

    rows: tuple[TargetWeight, ...]
    max_gross: float
    gross: float


def validate_target_frame(
    frame: Any,
    *,
    max_gross: float = 1.0,
    max_position_per_stock: float = 1.0,
    max_positions: int | None = None,
    allow_target_qty: bool = True,
) -> TargetBook:
    """Validate a ``generate`` result. Empty tables with the required columns pass."""

    limit = _max_gross(max_gross)
    per_stock_limit = _max_position(max_position_per_stock)
    if max_positions is not None and (
        isinstance(max_positions, bool)
        or not isinstance(max_positions, int)
        or max_positions <= 0
    ):
        raise TargetWeightError("max_positions must be a positive integer")
    if not isinstance(frame, pd.DataFrame):
        raise TargetWeightError("target table must be a DataFrame")
    if not allow_target_qty and "target_qty" in frame.columns:
        raise TargetWeightError("target_qty is not supported by this backtest protocol")
    if frame.columns.has_duplicates:
        raise TargetWeightError("target table has duplicate columns")
    unknown = [
        str(column) for column in frame.columns if column not in _ALLOWED_COLUMNS
    ]
    if unknown:
        raise TargetWeightError(
            "target table has unknown columns: " + ", ".join(unknown)
        )
    missing = [
        name for name in ("symbol", "target_weight") if name not in frame.columns
    ]
    if missing:
        raise TargetWeightError("target table requires columns: " + ", ".join(missing))

    rows: list[TargetWeight] = []
    seen: dict[date | None, set[str]] = {}
    gross_by_day: dict[date | None, float] = {}
    for position, record in enumerate(frame.to_dict(orient="records")):
        row = _row(record, position)
        symbols = seen.setdefault(row.trade_date, set())
        if row.symbol in symbols:
            raise TargetWeightError(
                f"duplicate symbol {row.symbol} on {_day_label(row.trade_date)}"
            )
        symbols.add(row.symbol)
        gross_by_day[row.trade_date] = (
            gross_by_day.get(row.trade_date, 0.0) + row.target_weight
        )
        rows.append(row)

    for day, gross in gross_by_day.items():
        if gross - limit > _WEIGHT_TOLERANCE:
            raise TargetWeightError(
                f"target weights on {_day_label(day)} sum to {gross:.6f}, "
                f"above max_gross {limit:.6f}"
            )
    for row in rows:
        if row.target_weight - per_stock_limit > _WEIGHT_TOLERANCE:
            raise TargetWeightError(
                f"target weight for {row.symbol} is {row.target_weight:.6f}, "
                f"above max_position_per_stock {per_stock_limit:.6f}"
            )
    if max_positions is not None:
        positive_counts: dict[date | None, int] = {}
        for row in rows:
            if row.target_weight > _WEIGHT_TOLERANCE:
                positive_counts[row.trade_date] = positive_counts.get(row.trade_date, 0) + 1
        for day, count in positive_counts.items():
            if count > max_positions:
                raise TargetWeightError(
                    f"target positions on {_day_label(day)} contain {count} symbols, "
                    f"above max_positions {max_positions}"
                )
    gross = max(gross_by_day.values(), default=0.0)
    return TargetBook(rows=tuple(rows), max_gross=limit, gross=gross)


def target_book_to_intents(book: TargetBook) -> list[OrderIntent]:
    """Map each target row to a ``set_position`` intent. Zero weight is kept."""

    intents: list[OrderIntent] = []
    for row in book.rows:
        detail: dict[str, Any] = {}
        if row.score is not None:
            detail["score"] = row.score
        if row.trade_date is not None:
            detail["trade_date"] = row.trade_date.isoformat()
        intents.append(
            OrderIntent(
                symbol=row.symbol,
                side="set_position",
                weight=row.target_weight,
                qty=row.target_qty,
                reason=row.reason,
                detail=detail,
            )
        )
    return intents


def _row(record: dict[str, Any], position: int) -> TargetWeight:
    symbol = _symbol(record.get("symbol"), position)
    weight = _weight(record.get("target_weight"), position)
    return TargetWeight(
        symbol=symbol,
        target_weight=weight,
        score=_score(record.get("score"), position) if "score" in record else None,
        target_qty=(
            _qty(record.get("target_qty"), position) if "target_qty" in record else None
        ),
        reason=_reason(record.get("reason"), position) if "reason" in record else "",
        trade_date=(
            _trade_date(record.get("trade_date"), position)
            if "trade_date" in record
            else None
        ),
    )


def _symbol(value: Any, position: int) -> str:
    if _is_missing(value):
        raise TargetWeightError(f"row {position} symbol is empty")
    text = str(value).strip()
    if not text or text.lower() == "nan":
        raise TargetWeightError(f"row {position} symbol is empty")
    suffix = StockCodeUtil.to_suffix(text)
    if not _SYMBOL_RE.fullmatch(suffix):
        raise TargetWeightError(f"row {position} symbol is not a CN code: {text}")
    return suffix


def _weight(value: Any, position: int) -> float:
    number = _finite(value, position, "target_weight")
    if number < -_WEIGHT_TOLERANCE or number > 1.0 + _WEIGHT_TOLERANCE:
        raise TargetWeightError(
            f"row {position} target_weight must be in [0, 1], got {value!r}"
        )
    return float(number)


def _score(value: Any, position: int) -> float | None:
    if _is_missing(value):
        return None
    return _finite(value, position, "score")


def _qty(value: Any, position: int) -> int | None:
    if _is_missing(value):
        return None
    if _is_bool(value):
        raise TargetWeightError(f"row {position} target_qty must be an integer")
    if isinstance(value, numbers.Integral):
        qty = int(value)
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        qty = int(value)
    else:
        raise TargetWeightError(f"row {position} target_qty must be an integer")
    if qty < 0 or qty > _QTY_LIMIT:
        raise TargetWeightError(
            f"row {position} target_qty must be in [0, {_QTY_LIMIT}]"
        )
    return qty


def _reason(value: Any, position: int) -> str:
    if _is_missing(value):
        return ""
    if not isinstance(value, str):
        raise TargetWeightError(f"row {position} reason must be a string")
    if len(value) > _REASON_LIMIT:
        raise TargetWeightError(
            f"row {position} reason exceeds {_REASON_LIMIT} characters"
        )
    return value


def _trade_date(value: Any, position: int) -> date | None:
    if _is_missing(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError as exc:
            raise TargetWeightError(
                f"row {position} trade_date is invalid: {value!r}"
            ) from exc
    raise TargetWeightError(f"row {position} trade_date is invalid")


def _finite(value: Any, position: int, field: str) -> float:
    if _is_bool(value) or value is None:
        raise TargetWeightError(f"row {position} {field} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TargetWeightError(
            f"row {position} {field} must be a finite number"
        ) from exc
    if not math.isfinite(number):
        raise TargetWeightError(f"row {position} {field} must be a finite number")
    return number


def _is_bool(value: Any) -> bool:
    return isinstance(value, bool) or type(value).__name__ == "bool_"


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _max_gross(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        raise TargetWeightError("max_gross must be in (0, 5]")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TargetWeightError("max_gross must be in (0, 5]") from exc
    if (
        not math.isfinite(number)
        or number <= 0
        or number > _MAX_GROSS_LIMIT + _WEIGHT_TOLERANCE
    ):
        raise TargetWeightError("max_gross must be in (0, 5]")
    return float(number)


def _max_position(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        raise TargetWeightError("max_position_per_stock must be in [0, 1]")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TargetWeightError("max_position_per_stock must be in [0, 1]") from exc
    if not math.isfinite(number) or number < 0 or number > 1:
        raise TargetWeightError("max_position_per_stock must be in [0, 1]")
    return number


def _day_label(value: date | None) -> str:
    return "the cross-section" if value is None else value.isoformat()
