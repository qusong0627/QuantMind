"""Owner-scoped description of a strategy run.

Building a spec does not allocate a lease, contact billing, or start a
container. Callers must pass tenant and user from the session.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from backend.shared.stock_utils import StockCodeUtil
from backend.shared.strategy_runtime.protocol import (
    ProtocolKind,
    detect_strategy_protocol,
)
from backend.shared.strategy_runtime.quantdb_topk import MAX_PANDAS_SYMBOLS

EngineName = str
_ENGINES = frozenset({"qlib", "pandas", "auto"})
_QLIB_PROTOCOLS = frozenset({"compound_plan", "topk_config", "qlib"})
_PANDAS_PROTOCOLS = frozenset({"pandas_signal", "pandas_event", "sandbox_sdk"})
_DEAL_PRICES = frozenset({"open", "close", "vwap"})
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_POOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_POOL_CHECKSUM_RE = re.compile(r"^[0-9a-f]{16}$")
_SYMBOL_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")
_SYMBOL_LIMIT = 2000
_CAPITAL_LIMIT = 1_000_000_000_000.0


class StrategyRunSpecError(ValueError):
    """The run description is incomplete or asks for an incompatible engine."""


@dataclass(frozen=True, slots=True)
class StrategyRunSpec:
    tenant_id: str
    user_id: str
    engine: str
    protocol: ProtocolKind
    start: date | None = None
    end: date | None = None
    initial_capital: float = 1_000_000.0
    benchmark: str = "000300.SH"
    universe_ref: str | None = None
    symbols: tuple[str, ...] = ()
    pool_id: str | None = None
    pool_checksum: str | None = None
    deal_price: str = "close"
    signal_lag_days: int = 1
    commission_rate: float = 0.0003
    min_commission: float = 5.0
    stamp_duty_rate: float = 0.0005
    transfer_fee_rate: float = 0.00001
    slippage_bps: float = 5.0
    max_position_per_stock: float = 0.1
    max_positions: int = 10
    max_gross: float = 1.0
    source_sha256: str = ""


def build_strategy_run_spec(
    *,
    tenant_id: str,
    user_id: str,
    engine: str,
    protocol: ProtocolKind,
    start: Any = None,
    end: Any = None,
    initial_capital: float = 1_000_000.0,
    benchmark: str = "000300.SH",
    universe: Any = None,
    pool_id: str | None = None,
    pool_checksum: str | None = None,
    deal_price: str = "close",
    signal_lag_days: int = 1,
    commission_rate: float = 0.0003,
    min_commission: float = 5.0,
    stamp_duty_rate: float = 0.0005,
    transfer_fee_rate: float = 0.00001,
    slippage_bps: float = 5.0,
    max_position_per_stock: float = 0.1,
    max_positions: int = 10,
    max_gross: float = 1.0,
    source_sha256: str = "",
) -> StrategyRunSpec:
    """Validate one run description. Missing owner identity is rejected."""

    owner_tenant = _identity("tenant_id", tenant_id)
    owner_user = _identity("user_id", user_id)
    selected_engine = _choice("engine", engine, _ENGINES)
    selected_protocol = _protocol(protocol)
    selected_engine = _resolve_engine(selected_engine, selected_protocol)
    start_day = _day("start", start)
    end_day = _day("end", end)
    if start_day is not None and end_day is not None and start_day > end_day:
        raise StrategyRunSpecError("start must be on or before end")
    symbol_limit = MAX_PANDAS_SYMBOLS if selected_engine == "pandas" else _SYMBOL_LIMIT
    universe_ref, symbols = _universe(universe, limit=symbol_limit)
    return StrategyRunSpec(
        tenant_id=owner_tenant,
        user_id=owner_user,
        engine=selected_engine,
        protocol=selected_protocol,
        start=start_day,
        end=end_day,
        initial_capital=_bounded(
            "initial_capital",
            initial_capital,
            low=0.0,
            high=_CAPITAL_LIMIT,
            low_open=True,
        ),
        benchmark=_benchmark(benchmark),
        universe_ref=universe_ref,
        symbols=symbols,
        pool_id=_pool(pool_id),
        pool_checksum=_pool_checksum(pool_checksum),
        deal_price=(
            _choice("deal_price", deal_price, _DEAL_PRICES)
            if selected_engine == "pandas"
            else _choice("deal_price", deal_price, frozenset({"open", "close"}))
        ),
        signal_lag_days=_lag(signal_lag_days),
        commission_rate=_rate("commission_rate", commission_rate),
        min_commission=_bounded(
            "min_commission", min_commission, low=0.0, high=10_000.0
        ),
        stamp_duty_rate=_rate("stamp_duty_rate", stamp_duty_rate),
        transfer_fee_rate=_rate("transfer_fee_rate", transfer_fee_rate),
        slippage_bps=_bounded("slippage_bps", slippage_bps, low=0.0, high=1000.0),
        max_position_per_stock=_bounded(
            "max_position_per_stock", max_position_per_stock, low=0.0, high=1.0
        ),
        max_positions=_positive_integer("max_positions", max_positions, high=2000),
        max_gross=_bounded("max_gross", max_gross, low=0.0, high=5.0, low_open=True),
        source_sha256=_sha(source_sha256),
    )


def spec_from_source(
    code: str,
    *,
    tenant_id: str,
    user_id: str,
    engine: str = "auto",
    **overrides: Any,
) -> StrategyRunSpec:
    """Classify ``code`` and attach its sha256. The source is not executed."""

    protocol = detect_strategy_protocol(code)
    digest = ""
    if isinstance(code, str):
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
    return build_strategy_run_spec(
        tenant_id=tenant_id,
        user_id=user_id,
        engine=engine,
        protocol=protocol,
        source_sha256=digest,
        **overrides,
    )


def _resolve_engine(engine: str, protocol: ProtocolKind) -> str:
    if engine == "auto":
        if protocol in _QLIB_PROTOCOLS:
            return "qlib"
        if protocol in _PANDAS_PROTOCOLS:
            return "pandas"
        raise StrategyRunSpecError("protocol is not a runnable strategy protocol")
    if protocol in _QLIB_PROTOCOLS and engine != "qlib":
        raise StrategyRunSpecError(f"{protocol} strategies use the qlib engine")
    if protocol in _PANDAS_PROTOCOLS and engine != "pandas":
        raise StrategyRunSpecError(f"{protocol} strategies use the pandas engine")
    return engine


def _protocol(value: Any) -> ProtocolKind:
    allowed: frozenset[str] = _QLIB_PROTOCOLS | _PANDAS_PROTOCOLS
    if not isinstance(value, str) or value not in allowed:
        raise StrategyRunSpecError("protocol is not a runnable strategy protocol")
    return value  # type: ignore[return-value]


def _identity(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value.strip()):
        raise StrategyRunSpecError(f"{name} must come from the session")
    return value.strip()


def _choice(name: str, value: Any, allowed: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise StrategyRunSpecError(f"{name} must be one of {sorted(allowed)}")
    return value


def _day(name: str, value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise StrategyRunSpecError(f"{name} must be YYYY-MM-DD") from exc
    raise StrategyRunSpecError(f"{name} must be a date")


def _universe(value: Any, *, limit: int) -> tuple[str | None, tuple[str, ...]]:
    if value is None:
        return None, ()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise StrategyRunSpecError("universe is empty")
        suffix = StockCodeUtil.to_suffix(text)
        if _SYMBOL_RE.fullmatch(suffix):
            return None, (suffix,)
        if _POOL_RE.fullmatch(text):
            return text, ()
        raise StrategyRunSpecError("universe is not a pool reference or CN symbol")
    if isinstance(value, (list, tuple)):
        if not value or len(value) > limit:
            raise StrategyRunSpecError(
                f"universe list must contain 1 to {limit} symbols"
            )
        symbols: list[str] = []
        for item in value:
            suffix = StockCodeUtil.to_suffix(str(item))
            if not _SYMBOL_RE.fullmatch(suffix):
                raise StrategyRunSpecError(f"universe symbol is invalid: {item!r}")
            symbols.append(suffix)
        if len(set(symbols)) != len(symbols):
            raise StrategyRunSpecError("universe list has duplicate symbols")
        return None, tuple(symbols)
    raise StrategyRunSpecError("universe must be a pool reference or a symbol list")


def _benchmark(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StrategyRunSpecError("benchmark is required")
    suffix = StockCodeUtil.to_suffix(value.strip())
    if not _SYMBOL_RE.fullmatch(suffix):
        raise StrategyRunSpecError("benchmark must be a CN symbol")
    return suffix


def _pool(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _POOL_RE.fullmatch(value.strip()):
        raise StrategyRunSpecError("pool_id is invalid")
    if ".." in value:
        raise StrategyRunSpecError("pool_id is invalid")
    return value.strip()


def _lag(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 5:
        raise StrategyRunSpecError("signal_lag_days must be an integer from 0 to 5")
    return value


def _positive_integer(name: str, value: Any, *, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= high:
        raise StrategyRunSpecError(f"{name} must be an integer from 1 to {high}")
    return value


def _sha(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise StrategyRunSpecError("source_sha256 must be 64 hex characters")
    text = value.strip().lower()
    if text and not _SHA_RE.fullmatch(text):
        raise StrategyRunSpecError("source_sha256 must be 64 hex characters")
    return text


def _pool_checksum(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _POOL_CHECKSUM_RE.fullmatch(value):
        raise StrategyRunSpecError("pool_checksum must be 16 lowercase hex characters")
    return value


def _rate(name: str, value: Any) -> float:
    return _bounded(name, value, low=0.0, high=1.0)


def _bounded(
    name: str,
    value: Any,
    *,
    low: float,
    high: float,
    low_open: bool = False,
) -> float:
    if isinstance(value, bool) or value is None:
        raise StrategyRunSpecError(f"{name} is out of range")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise StrategyRunSpecError(f"{name} is out of range") from exc
    if not math.isfinite(number):
        raise StrategyRunSpecError(f"{name} is out of range")
    if low_open:
        if not low < number <= high:
            raise StrategyRunSpecError(f"{name} is out of range")
    elif not low <= number <= high:
        raise StrategyRunSpecError(f"{name} is out of range")
    return number
