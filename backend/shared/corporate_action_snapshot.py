"""Validated, immutable snapshots of public QuantDB corporate actions.

The QuantDB ``dividend_factors`` rows are candidates. A row becomes a supported
event only when its theoretical ex-reference factor matches the observed
HFQ/unadjusted factor step on the same trade date. This deliberately fails
closed for rows whose date or adjustment cannot be proven from the requested
market data.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import hashlib
import json
import math
from typing import Any

import pandas as pd

from backend.shared.qlib_multiplicative_factor import EVENT_TOL, board_limit
from backend.shared.stock_utils import StockCodeUtil

SNAPSHOT_VALIDATOR_VERSION = "quantdb-hfq-step-v2"
# QuantDB daily raw and backward-adjusted closes are stored to fen. Use one
# full fen as the conservative per-value uncertainty because the source does
# not specify whether values were rounded or truncated. A factor step is
# observable only when the resulting interval excludes 1.0.
QUANTDB_CLOSE_TICK = 0.01
FACTOR_JUMP_REL_TOLERANCE = 1e-3

_SOURCE_COLUMNS = (
    "interest",
    "stockBonus",
    "allotment",
    "allotPrice",
)


@dataclass(frozen=True, slots=True)
class CorporateActionEvent:
    action_id: str
    symbol: str
    source_date: date
    effective_date: date
    cash_dividend_per_share: float
    bonus_ratio: float
    rights_ratio: float
    rights_price: float
    factor_multiplier: float
    source_row_hash: str

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["source_date"] = self.source_date.isoformat()
        result["effective_date"] = self.effective_date.isoformat()
        return result


@dataclass(frozen=True, slots=True)
class CorporateActionSnapshot:
    start_date: date
    end_date: date
    events: tuple[CorporateActionEvent, ...]
    source_hashes: tuple[tuple[str, str], ...]
    factor_hashes: tuple[tuple[str, str], ...]
    snapshot_hash: str
    validator_version: str = SNAPSHOT_VALIDATOR_VERSION

    def to_dict(self, *, include_events: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "event_count": len(self.events),
            "source_hashes": dict(self.source_hashes),
            "factor_hashes": dict(self.factor_hashes),
            "snapshot_hash": self.snapshot_hash,
            "validator_version": self.validator_version,
        }
        if include_events:
            result["events"] = [event.to_dict() for event in self.events]
        return result


def _finite_nonnegative(value: Any, *, field: str, symbol: str) -> float:
    if value is None or pd.isna(value):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"invalid QuantDB corporate-action {field} for {symbol}"
        ) from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"invalid QuantDB corporate-action {field} for {symbol}")
    return number


def _as_date(value: Any, *, symbol: str) -> date:
    try:
        timestamp = pd.Timestamp(value)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"invalid QuantDB corporate-action date for {symbol}") from exc
    if pd.isna(timestamp):
        raise ValueError(f"invalid QuantDB corporate-action date for {symbol}")
    return timestamp.date()


def _canonical_hash(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _row_values_hash(
    *, symbol: str, source_date: date, values_per_10: dict[str, float]
) -> str:
    return _canonical_hash(
        {
            "symbol": symbol,
            "source_date": source_date.isoformat(),
            "values_per_10": values_per_10,
        }
    )


def _frame_source_hash(
    symbol: str, rows: pd.DataFrame, start_date: date, end_date: date
) -> str:
    records = []
    for row in rows.to_dict("records"):
        source_date = _as_date(row.get("trade_date", row.get("time")), symbol=symbol)
        if not start_date <= source_date <= end_date:
            continue
        try:
            row_type = int(str(row.get("type", "")).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid QuantDB corporate-action type for {symbol}") from exc
        values = {
            column: _finite_nonnegative(
                row.get(column), field=column, symbol=symbol
            )
            for column in _SOURCE_COLUMNS
        }
        records.append(
            {
                "source_date": source_date.isoformat(),
                "type": row_type,
                "values_per_10": values,
            }
        )
    return _canonical_hash(sorted(records, key=lambda item: (item["source_date"], item["type"], json.dumps(item["values_per_10"], sort_keys=True))))


def normalize_dividend_rows(
    symbol: str,
    rows: pd.DataFrame,
    *,
    start_date: date,
    end_date: date,
) -> tuple[list[CorporateActionEvent], str]:
    """Normalize supported type-1 rows and hash all in-window source rows.

    ``rows`` must come from ``QDB.dividend_rows``; fields are still in their
    source units (cash, bonus, and rights ratio per 10 shares; rights price per
    share). Type 15 is an unexecuted proposal and is excluded. Unknown event
    types in the requested interval are rejected when they carry action values.
    """
    normalized_symbol = StockCodeUtil.to_suffix(symbol)
    if end_date < start_date:
        raise ValueError("corporate-action snapshot end_date precedes start_date")
    required = {"trade_date", "type", *_SOURCE_COLUMNS}
    missing = required - set(rows.columns)
    if missing:
        raise ValueError(
            f"QuantDB dividend source has unsupported fields for {normalized_symbol}: "
            + ", ".join(sorted(missing))
        )

    source_hash = _frame_source_hash(
        normalized_symbol, rows, start_date, end_date
    )
    by_date: dict[date, tuple[str, CorporateActionEvent]] = {}
    for row in rows.to_dict("records"):
        event_date = _as_date(row["trade_date"], symbol=normalized_symbol)
        if not start_date <= event_date <= end_date:
            continue
        try:
            row_type = int(str(row["type"]).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"invalid QuantDB corporate-action type for {normalized_symbol}"
            ) from exc
        values = {
            column: _finite_nonnegative(
                row.get(column), field=column, symbol=normalized_symbol
            )
            for column in _SOURCE_COLUMNS
        }
        if row_type == 15:
            continue
        if row_type != 1:
            if any(value > 0 for value in values.values()):
                raise ValueError(
                    f"unsupported QuantDB corporate-action type {row_type} "
                    f"for {normalized_symbol} on {event_date.isoformat()}"
                )
            continue

        cash_per_share = values["interest"] / 10.0
        bonus_ratio = values["stockBonus"] / 10.0
        rights_ratio = values["allotment"] / 10.0
        rights_price = values["allotPrice"]
        if cash_per_share == 0 and bonus_ratio == 0 and rights_ratio == 0:
            continue
        if rights_ratio > 0 and rights_price <= 0:
            raise ValueError(
                f"QuantDB rights issue has no valid price for {normalized_symbol} "
                f"on {event_date.isoformat()}"
            )

        row_hash = _row_values_hash(
            symbol=normalized_symbol,
            source_date=event_date,
            values_per_10=values,
        )
        event = CorporateActionEvent(
            action_id=f"quantdb:{normalized_symbol}:{event_date.isoformat()}:{row_hash[:16]}",
            symbol=normalized_symbol,
            source_date=event_date,
            effective_date=event_date,
            cash_dividend_per_share=cash_per_share,
            bonus_ratio=bonus_ratio,
            rights_ratio=rights_ratio,
            rights_price=rights_price,
            factor_multiplier=0.0,
            source_row_hash=row_hash,
        )
        previous = by_date.get(event_date)
        if previous is not None and previous[0] != row_hash:
            raise ValueError(
                f"multiple ungrouped QuantDB actions exist for {normalized_symbol} "
                f"on {event_date.isoformat()}"
            )
        by_date[event_date] = (row_hash, event)

    return [by_date[day][1] for day in sorted(by_date)], source_hash


def theoretical_factor_multiplier(
    previous_close: float, event: CorporateActionEvent
) -> float:
    """Return p0 / theoretical ex-reference price for one combined action."""
    if not math.isfinite(previous_close) or previous_close <= 0:
        raise ValueError(f"invalid previous close for {event.symbol}")
    reference = (
        previous_close
        - event.cash_dividend_per_share
        + event.rights_price * event.rights_ratio
    ) / (1.0 + event.bonus_ratio + event.rights_ratio)
    if not math.isfinite(reference) or reference <= 0:
        raise ValueError(f"nonpositive ex-reference price for {event.symbol}")
    return previous_close / reference


def _close_by_date(frame: pd.DataFrame, symbol: str) -> dict[date, float]:
    if frame is None or frame.empty:
        return {}
    if not {"trade_date", "close"}.issubset(frame.columns):
        raise ValueError(f"QuantDB price data is missing required fields for {symbol}")
    chosen = frame
    if "symbol" in frame.columns:
        chosen = frame.loc[
            frame["symbol"].astype(str).map(StockCodeUtil.to_suffix).eq(symbol)
        ]
    result: dict[date, float] = {}
    for row in chosen[["trade_date", "close"]].to_dict("records"):
        day = _as_date(row["trade_date"], symbol=symbol)
        close = float(row["close"])
        if not math.isfinite(close) or close <= 0:
            continue
        if day in result:
            raise ValueError(f"duplicate QuantDB price row for {symbol} on {day}")
        result[day] = close
    return result


def _factor_step_bounds(
    *,
    previous_raw: float,
    previous_hfq: float,
    current_raw: float,
    current_hfq: float,
) -> tuple[float, float]:
    """Bound an adjacent HFQ/raw factor step under fen-precision closes."""

    uncertainty = QUANTDB_CLOSE_TICK

    def ratio_bounds(raw_close: float, hfq_close: float) -> tuple[float, float]:
        raw_low = raw_close - uncertainty
        hfq_low = hfq_close - uncertainty
        if raw_low <= 0 or hfq_low <= 0:
            raise ValueError("QuantDB close is too small for factor verification")
        lower = hfq_low / (raw_close + uncertainty)
        upper = (hfq_close + uncertainty) / raw_low
        return lower, upper

    previous_low, previous_high = ratio_bounds(previous_raw, previous_hfq)
    current_low, current_high = ratio_bounds(current_raw, current_hfq)
    return current_low / previous_high, current_high / previous_low


def verify_symbol_actions(
    symbol: str,
    events: list[CorporateActionEvent],
    *,
    raw_bars: pd.DataFrame,
    hfq_bars: pd.DataFrame,
    start_date: date,
    end_date: date,
    allow_missing_baseline: bool = False,
    allow_suspended_ex_date: bool = False,
) -> tuple[list[CorporateActionEvent], str]:
    """Verify every action and every factor step in one requested symbol range.

    For a supported M5 action, ``time`` must map to a quoted trade date. A
    suspended or otherwise shifted event is rejected until its accounting and
    settlement dates can be represented without changing cash availability or
    valuation semantics.
    """
    normalized_symbol = StockCodeUtil.to_suffix(symbol)
    raw = _close_by_date(raw_bars, normalized_symbol)
    hfq = _close_by_date(hfq_bars, normalized_symbol)
    raw_dates = set(raw)
    hfq_dates = set(hfq)
    requested_raw_dates = {day for day in raw_dates if start_date <= day <= end_date}
    requested_hfq_dates = {day for day in hfq_dates if start_date <= day <= end_date}
    if requested_raw_dates != requested_hfq_dates:
        raise ValueError(
            f"QuantDB adjusted and raw price coverage differs for {normalized_symbol}"
        )

    all_dates = sorted(raw_dates & hfq_dates)
    if (
        requested_raw_dates
        and not allow_missing_baseline
        and not any(day < start_date for day in all_dates)
    ):
        raise ValueError(
            f"QuantDB corporate-action factor baseline is unavailable for {normalized_symbol}"
        )
    factor_by_date = {
        day: hfq[day] / raw[day]
        for day in all_dates
        if raw[day] > 0 and hfq[day] > 0
    }
    date_index = {day: index for index, day in enumerate(all_dates)}
    verified: list[CorporateActionEvent] = []
    factor_steps: dict[date, float] = {}

    for event in events:
        event_date = event.source_date
        verify_date = event_date
        if event_date not in factor_by_date or event_date not in raw:
            if not allow_suspended_ex_date:
                raise ValueError(
                    f"QuantDB corporate action cannot be verified on its source date for "
                    f"{normalized_symbol} on {event_date.isoformat()}"
                )
            # Ex-date fell on a trading halt; verify on the first quoted resume session.
            resumed = [day for day in all_dates if day > event_date and day in factor_by_date and day in raw]
            if not resumed:
                # Still halted through the end of the requested range.
                continue
            verify_date = resumed[0]
        index = date_index[verify_date]
        if index <= 0:
            raise ValueError(
                f"QuantDB corporate action lacks a prior close for {normalized_symbol} "
                f"on {event_date.isoformat()}"
            )
        prior_date = all_dates[index - 1]
        previous_close = raw[prior_date]
        expected_multiplier = theoretical_factor_multiplier(previous_close, event)
        observed_multiplier = factor_by_date[verify_date] / factor_by_date[prior_date]
        action_magnitude = abs(expected_multiplier - 1.0)
        if action_magnitude <= 1e-7:
            raise ValueError(
                f"QuantDB corporate action is below factor verification precision for "
                f"{normalized_symbol} on {event_date.isoformat()}"
            )
        step_lower, step_upper = _factor_step_bounds(
            previous_raw=raw[prior_date],
            previous_hfq=hfq[prior_date],
            current_raw=raw[verify_date],
            current_hfq=hfq[verify_date],
        )
        if step_lower <= 1.0 <= step_upper:
            # Small cash dividends (e.g. ~0.4%) can fall inside the ±1 fen close
            # rounding envelope even when the HFQ/raw factor step matches the
            # source row accurately. Accept only when observed closely tracks
            # expected and is clearly closer to expected than to 1.0 (no step).
            small_step_matches = (
                abs(observed_multiplier / expected_multiplier - 1.0)
                <= FACTOR_JUMP_REL_TOLERANCE
                and abs(observed_multiplier - expected_multiplier)
                < abs(observed_multiplier - 1.0) * 0.25
            )
            if not small_step_matches:
                raise ValueError(
                    f"QuantDB corporate action has no HFQ/raw factor step for "
                    f"{normalized_symbol} on {event_date.isoformat()}"
                )
        if abs(observed_multiplier / expected_multiplier - 1.0) > FACTOR_JUMP_REL_TOLERANCE:
            raise ValueError(
                f"QuantDB corporate-action factor does not match its source row for "
                f"{normalized_symbol} on {event_date.isoformat()} "
                f"(expected {expected_multiplier:.8f}, observed {observed_multiplier:.8f})"
            )

        reference_price = previous_close / expected_multiplier
        price_ratio = raw[verify_date] / previous_close
        expected_price_ratio = reference_price / previous_close
        allowed_limit = board_limit(normalized_symbol)
        lower = expected_price_ratio * (1.0 - allowed_limit) - EVENT_TOL
        upper = expected_price_ratio * (1.0 + allowed_limit) + EVENT_TOL
        if not lower <= price_ratio <= upper:
            raise ValueError(
                f"QuantDB corporate-action raw price is inconsistent for "
                f"{normalized_symbol} on {event_date.isoformat()}"
            )

        factor_steps[verify_date] = observed_multiplier
        verified.append(
            CorporateActionEvent(
                **{
                    **asdict(event),
                    "effective_date": verify_date,
                    "factor_multiplier": observed_multiplier,
                }
            )
        )

    previous_date: date | None = None
    previous_factor: float | None = None
    for day in all_dates:
        current_factor = factor_by_date[day]
        if previous_date is not None and previous_factor is not None:
            observed = current_factor / previous_factor
            step_lower, step_upper = _factor_step_bounds(
                previous_raw=raw[previous_date],
                previous_hfq=hfq[previous_date],
                current_raw=raw[day],
                current_hfq=hfq[day],
            )
            if start_date <= day <= end_date and not (
                step_lower <= 1.0 <= step_upper
            ):
                expected = factor_steps.get(day)
                if expected is None:
                    raise ValueError(
                        f"unexplained HFQ/raw factor step for {normalized_symbol} "
                        f"on {day.isoformat()}"
                    )
                if abs(observed / expected - 1.0) > FACTOR_JUMP_REL_TOLERANCE:
                    raise ValueError(
                        f"HFQ/raw factor step does not match the corporate action for "
                        f"{normalized_symbol} on {day.isoformat()}"
                    )
        previous_date, previous_factor = day, current_factor

    factor_hash = _canonical_hash(
        [
            [day.isoformat(), raw[day], hfq[day], factor_by_date[day]]
            for day in all_dates
            if day <= end_date
        ]
    )
    return verified, factor_hash


def build_snapshot(
    *,
    start_date: date,
    end_date: date,
    events: list[CorporateActionEvent],
    source_hashes: dict[str, str],
    factor_hashes: dict[str, str],
) -> CorporateActionSnapshot:
    ordered_events = tuple(
        sorted(
            events,
            key=lambda event: (
                event.effective_date,
                event.symbol,
                event.source_date,
                event.action_id,
            ),
        )
    )
    sources = tuple(sorted(source_hashes.items()))
    factors = tuple(sorted(factor_hashes.items()))
    payload = {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "validator_version": SNAPSHOT_VALIDATOR_VERSION,
        "events": [event.to_dict() for event in ordered_events],
        "source_hashes": dict(sources),
        "factor_hashes": dict(factors),
    }
    return CorporateActionSnapshot(
        start_date=start_date,
        end_date=end_date,
        events=ordered_events,
        source_hashes=sources,
        factor_hashes=factors,
        snapshot_hash=_canonical_hash(payload),
    )
