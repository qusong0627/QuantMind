"""Index constituent resolver with explicit as-of history vs static-snapshot semantics.

This module never silently disguises a static latest snapshot as survivorship-
bias-free historical membership. When the underlying QuantDB ``index_weights``
parquet carries a date column, constituents are resolved strictly as of
``as_of`` (latest调样 date <= ``as_of``). When no date column exists (the
current QuantDB ``2_base_sector/index_weights`` layout), ``strict_as_of=True``
raises ``ValueError`` while ``strict_as_of=False`` returns the latest snapshot
with ``survivorship_bias_free=False`` and a clear warning.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import os
from pathlib import Path
import re
from typing import Any

import pandas as pd

from backend.shared.quantdb_reader import _parse_timestamp_series
from backend.shared.stock_utils import StockCodeUtil

_INDEX_ALIASES: dict[str, tuple[str, str]] = {
    "sse50": ("sse50", "000016.SH"),
    "sz50": ("sse50", "000016.SH"),
    "000016.sh": ("sse50", "000016.SH"),
    "csi300": ("csi300", "000300.SH"),
    "hs300": ("csi300", "000300.SH"),
    "000300.sh": ("csi300", "000300.SH"),
    "csi500": ("csi500", "000905.SH"),
    "zz500": ("csi500", "000905.SH"),
    "000905.sh": ("csi500", "000905.SH"),
    "csi800": ("csi800", "000906.SH"),
    "zz800": ("csi800", "000906.SH"),
    "000906.sh": ("csi800", "000906.SH"),
    "csi1000": ("csi1000", "000852.SH"),
    "zz1000": ("csi1000", "000852.SH"),
    "000852.sh": ("csi1000", "000852.SH"),
    "star": ("star", "000688.SH"),
    "kc50": ("star", "000688.SH"),
    "000688.sh": ("star", "000688.SH"),
    "gem": ("gem", "399006.SZ"),
    "cyb": ("gem", "399006.SZ"),
    "399006.sz": ("gem", "399006.SZ"),
}

_DATE_CANDIDATES = ("Enddt", "enddt", "trade_date", "date", "effective_date", "as_of_date", "end_date")
_SYMBOL_CANDIDATES = ("Symbol", "symbol", "con_code", "code")
_CN_STOCK_RE = re.compile(r"^(6\d{5}\.SH|[03]\d{5}\.SZ)$")


@dataclass(frozen=True)
class IndexUniverseSnapshot:
    universe_key: str
    index_symbol: str
    symbols: tuple[str, ...]
    mode: str  # "as_of_history" | "latest_snapshot"
    as_of_date: str | None
    survivorship_bias_free: bool
    source_file: str
    warning: str | None = None

    def to_meta(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["symbol_count"] = len(self.symbols)
        payload.pop("symbols", None)
        return payload


def normalize_index_universe(name: str) -> tuple[str, str]:
    """Map user-facing alias (e.g. ``all``/``hs300``/``csi500``) to ``(canonical_key, index_code)``."""
    raw = str(name or "").strip().lower()
    if raw.startswith("pool:"):
        raw = raw[5:].strip()
    if raw in {"all", "all_a", "a_share"}:
        return ("all_a", "ALL_A")
    if raw not in _INDEX_ALIASES:
        supported = ", ".join(sorted({"all", "sse50", "csi300", "csi500", "csi800", "csi1000", "star", "gem"}))
        raise ValueError(f"Unsupported index universe {name!r}; expected one of: {supported}")
    return _INDEX_ALIASES[raw]


def _default_quantdb_root() -> Path:
    env_dir = (os.getenv("QM_QUANTDB_DATA_DIR") or os.getenv("QUANTDB_DATA_DIR") or "").strip()
    return Path(env_dir) if env_dir else Path("/data/quantdb")


def _extract_symbols(frame: pd.DataFrame, symbol_col: str) -> tuple[str, ...]:
    normalized = {
        StockCodeUtil.to_suffix(str(value).strip())
        for value in frame[symbol_col].dropna().tolist()
        if str(value).strip()
    }
    cn_only = sorted(code for code in normalized if _CN_STOCK_RE.match(code))
    if not cn_only:
        raise ValueError("Index constituent snapshot resolved to zero SH/SZ stocks")
    return tuple(cn_only)


def filter_symbols_with_features_daily(
    symbols: list[str] | tuple[str, ...],
    *,
    start: date,
    end: date,
    quantdb_root: Path | str | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(kept, missing)`` symbols having at least one ``features_daily`` row in ``[start, end]``.

    Temporarily suspended constituents that resume within the window are kept.
    Stops scanning partitions as soon as every requested symbol has been seen.
    """
    root = Path(quantdb_root) if quantdb_root is not None else _default_quantdb_root()
    fd_dir = root / "6_ml_datasets" / "features_daily"
    if not fd_dir.is_dir():
        return list(symbols), []
    start_tok = start.strftime("%Y%m%d")
    end_tok = end.strftime("%Y%m%d")
    parts = [
        p
        for p in sorted(fd_dir.glob("dt=*/data.parquet"))
        if start_tok <= p.parent.name[3:] <= end_tok
    ]
    if not parts:
        return list(symbols), []
    missing = set(symbols)
    for part in parts:
        if not missing:
            break
        col = pd.read_parquet(part, columns=["symbol"])["symbol"].dropna().astype(str)
        present = {StockCodeUtil.to_suffix(s) for s in col.tolist()}
        missing -= present
    if not missing:
        return list(symbols), []
    kept = [s for s in symbols if s not in missing]
    return kept, sorted(missing)


def resolve_index_universe(
    name: str,
    *,
    as_of: date | None = None,
    strict_as_of: bool = False,
    quantdb_root: Path | str | None = None,
    frame: pd.DataFrame | None = None,
) -> IndexUniverseSnapshot:
    """Resolve an A-share index universe from QuantDB ``2_base_sector/index_weights``."""
    canonical_key, index_symbol = normalize_index_universe(name)
    root = Path(quantdb_root) if quantdb_root is not None else _default_quantdb_root()
    if canonical_key == "all_a" and frame is None:
        raw_dir = root / "1_kline_data" / "daily_unadjusted"
        parts = sorted(raw_dir.glob("dt=*/data.parquet"))
        if not parts:
            raise ValueError(f"QuantDB daily_unadjusted partitions not found: {raw_dir}")
        latest = parts[-1]
        if as_of is not None:
            target_token = as_of.strftime("%Y%m%d")
            eligible = [p for p in parts if p.parent.name[3:] <= target_token]
            if not eligible:
                raise ValueError(f"No QuantDB A-share universe partition on or before {as_of.isoformat()}")
            latest = eligible[-1]
        df_all = pd.read_parquet(latest, columns=["symbol"])
        syms = _extract_symbols(df_all, "symbol")
        tok = latest.parent.name[3:]
        fd_part = root / "6_ml_datasets" / "features_daily" / f"dt={tok}" / "data.parquet"
        excluded_missing_fd = 0
        if fd_part.is_file():
            fd_df = pd.read_parquet(fd_part, columns=["symbol"])
            fd_syms = set(_extract_symbols(fd_df, "symbol"))
            filtered = tuple(s for s in syms if s in fd_syms)
            if filtered:
                excluded_missing_fd = len(syms) - len(filtered)
                syms = filtered
        snap_date = f"{tok[:4]}-{tok[4:6]}-{tok[6:8]}" if len(tok) == 8 and tok.isdigit() else None
        warning = "Resolved SH/SZ A-share symbols from daily_unadjusted partition (excluding BJ)"
        if excluded_missing_fd:
            warning += f"; excluded {excluded_missing_fd} symbol(s) missing features_daily"
        return IndexUniverseSnapshot(
            universe_key="all_a",
            index_symbol="ALL_A",
            symbols=syms,
            mode="as_of_history" if as_of is not None else "latest_snapshot",
            as_of_date=snap_date,
            survivorship_bias_free=False,
            source_file=str(latest),
            warning=warning,
        )
    source_path = root / "2_base_sector" / "index_weights" / f"{index_symbol}.parquet"

    if frame is None:
        if not source_path.is_file():
            raise ValueError(f"QuantDB index weights file not found: {source_path}")
        import pyarrow.parquet as pq

        available_cols = list(pq.read_schema(source_path).names)
        sym_pick = next((col for col in _SYMBOL_CANDIDATES if col in available_cols), None)
        dt_pick = next((col for col in _DATE_CANDIDATES if col in available_cols), None)
        read_cols = [c for c in (sym_pick, dt_pick) if c is not None]
        df = pd.read_parquet(source_path, columns=read_cols or None)
    else:
        df = frame.copy()

    if df.empty:
        raise ValueError(f"QuantDB index weights file is empty for {index_symbol}")

    symbol_col = next((col for col in _SYMBOL_CANDIDATES if col in df.columns), None)
    if symbol_col is None:
        raise ValueError(
            f"QuantDB index weights for {index_symbol} is missing symbol column; got {list(df.columns)}"
        )

    date_col = next((col for col in _DATE_CANDIDATES if col in df.columns), None)
    if date_col is not None:
        parsed_dates = _parse_timestamp_series(df[date_col]).dt.date
        valid = df.assign(_as_of=parsed_dates).dropna(subset=["_as_of"])
        if valid.empty:
            raise ValueError(f"QuantDB index weights for {index_symbol} has no valid dates")
        if as_of is not None:
            eligible = valid[valid["_as_of"] <= as_of]
            if eligible.empty:
                raise ValueError(
                    f"No historical constituent snapshot for {index_symbol} on or before {as_of.isoformat()}"
                )
            chosen_date = eligible["_as_of"].max()
            selected = eligible[eligible["_as_of"] == chosen_date]
        else:
            chosen_date = valid["_as_of"].max()
            selected = valid[valid["_as_of"] == chosen_date]
        return IndexUniverseSnapshot(
            universe_key=canonical_key,
            index_symbol=index_symbol,
            symbols=_extract_symbols(selected, symbol_col),
            mode="as_of_history",
            as_of_date=chosen_date.isoformat(),
            survivorship_bias_free=True,
            source_file=str(source_path),
        )

    # Static snapshot without historical rebalance dates
    if strict_as_of:
        raise ValueError(
            f"QuantDB index_weights for {index_symbol} lacks a historical date column; "
            "cannot perform strict survivorship-bias-free as-of resolution"
        )
    return IndexUniverseSnapshot(
        universe_key=canonical_key,
        index_symbol=index_symbol,
        symbols=_extract_symbols(df, symbol_col),
        mode="latest_snapshot",
        as_of_date=None,
        survivorship_bias_free=False,
        source_file=str(source_path),
        warning=(
            f"QuantDB index_weights/{index_symbol}.parquet has no historical date column; "
            "using latest static snapshot (potential survivorship bias)"
        ),
    )
