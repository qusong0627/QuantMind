"""Envelope normalization, symbol format and meta shaping."""

import json
import math
import time
from typing import Any

from backend.shared.stock_utils import StockCodeUtil

from .config import config

_ENVELOPE_STATUS = {"success", "ok", "succeeded"}


def to_suffix(code: Any) -> Any:
    if not code or not isinstance(code, str):
        return code
    return StockCodeUtil.to_suffix(code)


def normalize_symbol_arg(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("symbol 必须为非空字符串")
    suffix = StockCodeUtil.to_suffix(value.strip())
    if not suffix:
        raise ValueError(f"无法识别的标的代码: {value}")
    return suffix


def unwrap(payload: Any) -> Any:
    """Strip only explicit API envelopes, never business ``status`` fields."""
    if isinstance(payload, list) or not isinstance(payload, dict):
        return payload
    if "data" not in payload:
        return payload
    success = payload.get("success")
    code = payload.get("code")
    status = payload.get("status")
    explicit = success is True or (
        not isinstance(code, bool) and code in (0, 200, "0", "200")
    )
    if isinstance(code, int) and not isinstance(code, bool) and 200 <= code < 300:
        explicit = True
    if isinstance(status, str) and status.lower() in _ENVELOPE_STATUS:
        explicit = True
    if not explicit:
        return payload
    return payload["data"]


def pick(data: Any, *keys: str, default: Any = None) -> Any:
    if not isinstance(data, dict):
        return default
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def extract_list(data: Any, *keys: str) -> list[dict[str, Any]]:
    """Find a list in common upstream shapes without inventing data."""
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return []
    for key in keys or ("items", "list", "data", "results"):
        value = data.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = extract_list(value, *keys)
            if nested:
                return nested
    return []


def normalize_schema_arrays(
    arguments: dict[str, Any], schema: dict[str, Any]
) -> dict[str, Any]:
    """Accept comma-separated strings for array<string> controls."""
    if not isinstance(arguments, dict):
        return arguments
    properties = (schema or {}).get("properties") or {}
    out = dict(arguments)
    for name, spec in properties.items():
        types = spec.get("type")
        if not isinstance(types, list) or "string" not in types or "array" not in types:
            continue
        value = out.get(name)
        if isinstance(value, str):
            out[name] = [part.strip() for part in value.split(",") if part.strip()]
    return out


def validate_required(arguments: dict[str, Any], schema: dict[str, Any]) -> None:
    required = (schema or {}).get("required") or []
    missing = [name for name in required if arguments.get(name) in (None, "", [])]
    if missing:
        from .errors import McpError

        raise McpError(
            "INVALID_ARGUMENT",
            f"缺少必填参数: {', '.join(missing)}",
            details={"missing": missing},
        )


_TRUE_TEXT = {"1", "true", "yes", "y", "on"}
_FALSE_TEXT = {"0", "false", "no", "n", "off", ""}


def to_bool(value: Any, default: bool = False) -> bool:
    """Coerce JSON-ish booleans.

    MCP clients frequently serialize ``false`` as the string ``"false"``;
    ``bool("false")`` is ``True``, which silently inverts the control. Anything
    unrecognised falls back to the schema default instead of guessing.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in _TRUE_TEXT:
        return True
    if text in _FALSE_TEXT:
        return False
    return default


def sample_points(items: list[Any], count: int) -> list[Any]:
    """Evenly downsample a series, always keeping the first and last point."""
    if count <= 0:
        return []
    if len(items) <= count:
        return list(items)
    if count == 1:
        return [items[-1]]
    step = (len(items) - 1) / (count - 1)
    indexes = sorted({round(index * step) for index in range(count)})
    return [items[index] for index in indexes]


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def build_meta(
    *,
    as_of: str | None = None,
    market: str = "CN",
    units: dict[str, str] | None = None,
    degraded: bool = False,
    missing_sources: list[str] | None = None,
    notes: list[str] | None = None,
    warnings: list[str] | None = None,
    row_count: int | None = None,
    truncated: bool = False,
    poll_after_ms: int | None = None,
    task: dict[str, Any] | None = None,
) -> dict[str, Any]:
    merged_notes: list[str] = []
    for item in (*(notes or ()), *(warnings or ())):
        if item and item not in merged_notes:
            merged_notes.append(item)
    meta: dict[str, Any] = {
        "as_of": as_of,
        "market": market,
        "code_format": "suffix",
        "units": units or {},
        "degraded": degraded,
        "missing_sources": missing_sources or [],
        "truncated": truncated,
    }
    if row_count is not None:
        meta["row_count"] = row_count
    if merged_notes:
        meta["notes"] = merged_notes
        meta["warnings"] = list(merged_notes)
    if poll_after_ms is not None:
        meta["poll_after_ms"] = poll_after_ms
    if task:
        meta["task"] = task
    return meta


def poll_after_ms_for(created_at: float, now: float | None = None) -> int:
    clock = time.time() if now is None else now
    if clock - created_at <= config.poll_fast_window_s:
        return config.poll_after_ms_fast
    return config.poll_after_ms_slow


def json_text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
