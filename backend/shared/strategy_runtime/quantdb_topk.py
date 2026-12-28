"""Fixed-pool TopK input shared by the Qlib and Pandas backtests."""

import base64
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import math
import os
import re

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.shared.stock_utils import StockCodeUtil


# The worker validates this exact source through the existing Pandas event
# protocol. The trusted runtime supplies the TopK decision and execution logic.
TOPK_EVENT_SOURCE = (
    "def setup(ctx):\n    pass\n\ndef on_universe(ctx, date, snapshot):\n    pass\n"
)
MAX_PANDAS_SYMBOLS = min(6000, int(os.getenv("QDB_MAX_UNIVERSE_SYMBOLS", "6000")))
MAX_FROZEN_PRED_BYTES = 16 * 1024 * 1024


class QuantDBTopKSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor: str | None = Field(None, pattern=r"^[A-Za-z_][A-Za-z_0-9]{0,63}$")
    model_id: str | None = Field(None, min_length=1, max_length=128)
    prediction_source: Literal["pit", "offline"] = "pit"
    universe: str | None = Field(None, pattern=r"^[A-Za-z0-9:._-]{1,64}$")
    symbols: list[str] = Field(default_factory=list, max_length=MAX_PANDAS_SYMBOLS)
    expected_signal_digest: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    require_full_coverage: bool = True

    @field_validator("model_id")
    @classmethod
    def check_model_id_safe(cls, model_id: str | None) -> str | None:
        if model_id is None:
            return None
        if (
            model_id in {".", ".."}
            or ".." in model_id
            or "/" in model_id
            or "\\" in model_id
            or "\x00" in model_id
            or any(ch.isspace() for ch in model_id)
        ):
            raise ValueError("QuantDB TopK model_id contains unsafe characters")
        return model_id

    @field_validator("factor")
    @classmethod
    def check_factor_column(cls, factor: str | None) -> str | None:
        if factor in {"symbol", "trade_date"}:
            raise ValueError("QuantDB TopK factor must be a score column")
        if factor is not None and factor.startswith("future_return_"):
            raise ValueError("Forward-return labels are unavailable to historical strategies")
        return factor

    @model_validator(mode="after")
    def validate_signal_source(self) -> "QuantDBTopKSpec":
        has_factor = self.factor is not None
        has_model = self.model_id is not None
        if has_factor == has_model:
            raise ValueError("QuantDB TopK requires exactly one of factor or model_id")
        if not self.symbols and not self.universe:
            raise ValueError("QuantDB TopK requires symbols or a stock pool reference")
        return self

    @field_validator("symbols")
    @classmethod
    def normalize_symbols(cls, symbols: list[str]) -> list[str]:
        if not symbols:
            return []
        normalized = [StockCodeUtil.to_suffix(symbol) for symbol in symbols]
        if any(
            not re.fullmatch(r"6[0-9]{5}\.SH|[03][0-9]{5}\.SZ", code)
            for code in normalized
        ):
            raise ValueError(
                "QuantDB TopK requires explicit Shanghai or Shenzhen stocks"
            )
        if len(normalized) != len(set(normalized)):
            raise ValueError("QuantDB TopK stock pool contains duplicates")
        return sorted(normalized)


@dataclass(frozen=True)
class FrozenTopKScores:
    days: list[date]
    scores: dict[date, dict[str, float]]
    digest: str


def decode_frozen_topk_parquet(encoded: str) -> bytes:
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_FROZEN_PRED_BYTES + 2) // 3):
        raise ValueError("Frozen model prediction exceeds the input limit")
    data = base64.b64decode(encoded, validate=True)
    if not data.startswith(b"PAR1") or not data.endswith(b"PAR1") or len(data) > MAX_FROZEN_PRED_BYTES:
        raise ValueError("Invalid frozen model prediction Parquet")
    return data


def load_topk_scores(
    spec: QuantDBTopKSpec, start: date, end: date, *, read_factor=None
) -> FrozenTopKScores:
    """Read the exact L1 partitions used by this run and reject incomplete inputs."""
    import pandas as pd

    from backend.shared.quantdb_reader import QDB

    days = QDB.trading_days(start, end)
    if len(days) < 2:
        raise ValueError("QuantDB TopK requires at least two trading sessions")
    expected = set(spec.symbols)
    scores = {}
    for day in days[:-1]:
        frame = (
            read_factor(day)
            if read_factor is not None
            else QDB.factors(spec.symbols, day, [spec.factor], dataset="l1")
        )
        if not {"symbol", spec.factor}.issubset(frame.columns):
            raise ValueError(f"QuantDB TopK factor {spec.factor} is missing for {day}")
        if frame["symbol"].duplicated().any() or set(frame["symbol"]) != expected:
            raise ValueError(
                f"QuantDB TopK factor coverage does not match the fixed pool on {day}"
            )
        numbers = pd.to_numeric(frame[spec.factor], errors="coerce").to_numpy(
            dtype=float, na_value=float("nan")
        )
        if not all(map(math.isfinite, numbers)):
            raise ValueError(
                f"QuantDB TopK factor {spec.factor} contains invalid values on {day}"
            )
        values = dict(zip(frame["symbol"], map(float, numbers), strict=True))
        scores[day] = {symbol: values[symbol] for symbol in spec.symbols}

    canonical = {
        "source": "l1",
        "factor": spec.factor,
        "symbols": spec.symbols,
        "days": [day.isoformat() for day in days],
        "scores": [list(values.values()) for values in scores.values()],
    }
    digest = sha256(
        json.dumps(canonical, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    if (
        spec.expected_signal_digest is not None
        and digest != spec.expected_signal_digest
    ):
        raise ValueError("QuantDB TopK signal digest does not match the frozen input")
    return FrozenTopKScores(days, scores, digest)


def load_model_pred_scores(
    spec: QuantDBTopKSpec,
    pred_path: Path | str | None,
    days: list[date],
    *,
    frame: Any | None = None,
) -> FrozenTopKScores:
    """Load model inference scores from a verified ``pred.parquet`` artifact.

    Signal scores are aligned to ``days[:-1]`` so day ``t`` executes on ``t-1``
    close predictions. Missing/non-finite rows for symbols not yet listed or
    suspended are skipped when ``spec.require_full_coverage`` is ``False``,
    while duplicate ``(trade_date, symbol)`` rows are always rejected.
    """
    import pandas as pd

    if not spec.model_id:
        raise ValueError("Model prediction loader requires spec.model_id")
    if len(days) < 2:
        raise ValueError("Model prediction TopK requires at least two trading sessions")

    if frame is None:
        if pred_path is None:
            raise ValueError("Model prediction loader requires a frozen prediction input")
        path = Path(pred_path)
        if not path.is_file():
            raise ValueError(f"Model prediction artifact not found: {path.name}")
        min_day = min(days[:-1])
        max_day = max(days[:-1])
        try:
            raw = pd.read_parquet(
                path,
                columns=["symbol", "trade_date", "pred"],
                filters=[
                    ("trade_date", ">=", pd.Timestamp(min_day)),
                    ("trade_date", "<=", pd.Timestamp(max_day)),
                ],
            )
        except Exception:
            raw = pd.read_parquet(path, columns=["symbol", "trade_date", "pred"])
    else:
        raw = frame[["symbol", "trade_date", "pred"]].copy()

    if raw.empty:
        raise ValueError("Model prediction artifact contains no rows")

    raw["trade_date"] = pd.to_datetime(raw["trade_date"]).dt.date
    signal_days = days[:-1]
    signal_day_set = set(signal_days)
    symbol_set = set(spec.symbols)

    filtered = raw[raw["trade_date"].isin(signal_day_set)].copy()
    if filtered.empty:
        raise ValueError("Model prediction artifact has no rows in requested date range")
    filtered["symbol"] = filtered["symbol"].astype(str).map(StockCodeUtil.to_suffix)
    filtered = filtered[filtered["symbol"].isin(symbol_set)]
    if filtered.duplicated(subset=["trade_date", "symbol"]).any():
        raise ValueError("Model prediction artifact contains duplicate (date, symbol) rows")

    numeric = pd.to_numeric(filtered["pred"], errors="coerce").to_numpy(
        dtype=float, na_value=float("nan")
    )
    filtered = filtered.assign(pred=numeric)

    scores: dict[date, dict[str, float]] = {}
    for day in signal_days:
        day_rows = filtered[filtered["trade_date"] == day]
        if spec.require_full_coverage:
            if set(day_rows["symbol"]) != symbol_set:
                raise ValueError(
                    f"Model prediction coverage does not match fixed pool on {day}"
                )
            vals = day_rows["pred"].to_numpy(dtype=float)
            if not all(map(math.isfinite, vals)):
                raise ValueError(f"Model prediction contains invalid values on {day}")
            mapped = dict(zip(day_rows["symbol"], map(float, vals), strict=True))
            scores[day] = {symbol: mapped[symbol] for symbol in spec.symbols}
        else:
            valid = day_rows[day_rows["pred"].map(math.isfinite)]
            if valid.empty:
                raise ValueError(f"Model prediction has no valid scores on {day}")
            mapped = dict(zip(valid["symbol"], map(float, valid["pred"]), strict=True))
            scores[day] = {
                symbol: mapped[symbol] for symbol in spec.symbols if symbol in mapped
            }

    canonical = {
        "source": "model_pred",
        "model_id": spec.model_id,
        "symbols": spec.symbols,
        "days": [day.isoformat() for day in days],
        "scores": [
            [[sym, val] for sym, val in scores[day].items()] for day in signal_days
        ],
    }
    digest = sha256(
        json.dumps(canonical, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    if (
        spec.expected_signal_digest is not None
        and digest != spec.expected_signal_digest
    ):
        raise ValueError("Model prediction signal digest does not match frozen input")
    return FrozenTopKScores(days, scores, digest)


def topk_rotation(
    ranked: list[str], held: list[str], topk: int, n_drop: int
) -> tuple[list[str], list[str]]:
    """Return exits and new entries, leaving the size of retained positions alone."""
    held_set = set(held)
    if n_drop == 0:
        target = ranked[:topk]
        return [symbol for symbol in held if symbol not in target], [
            symbol for symbol in target if symbol not in held_set
        ]

    available_slots = max(0, topk - len(held))
    candidates = [symbol for symbol in ranked if symbol not in held_set][
        : available_slots + n_drop
    ]
    competing = held_set.union(candidates)
    combined = [symbol for symbol in ranked if symbol in competing]
    displaced = set(combined[-n_drop:])
    exits = [symbol for symbol in held if symbol in displaced]
    return exits, candidates[: available_slots + len(exits)]
