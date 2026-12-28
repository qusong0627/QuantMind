"""Two-level QuantDB dictionary registry and reader for the backtest engine.

Level 1: ``dataset`` (must be registered in ``quantdb_backtest_dictionary.json``)
Level 2: ``fields`` under that dataset (must be registered in that dataset entry)

Any new QuantDB dataset or field only needs to be registered in
``backend/shared/quantdb_backtest_dictionary.json`` before it can be queried.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
import json
import os
from pathlib import Path
from typing import Any

import pandas as pd

from backend.shared.quantdb_reader import _parse_timestamp_series
from backend.shared.stock_utils import StockCodeUtil

DICTIONARY_PATH = Path(__file__).resolve().parents[1] / "quantdb_backtest_dictionary.json"


def reject_forward_return_fields(fields: Sequence[str]) -> None:
    if any(field.startswith("future_return_") for field in fields):
        raise ValueError("Forward-return labels are unavailable to historical strategies")


@dataclass(frozen=True)
class DatasetDictEntry:
    dataset: str
    title: str
    rel_dir: str
    layout: str  # "partition" | "symbol" | "single"
    symbol_col: str | None
    date_col: str | None
    pit_mode: str  # "same_day" | "announcement_date" | "static_snapshot"
    adjust: str  # "hfq" | "qfq" | "none" | "na"
    description: str
    fields: frozenset[str]


@lru_cache(maxsize=4)
def load_backtest_dictionary(
    dict_path: str | None = None,
) -> dict[str, DatasetDictEntry]:
    """Load and validate the two-level QuantDB backtest field dictionary."""
    path = Path(dict_path) if dict_path else DICTIONARY_PATH
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError(f"Unsupported QuantDB backtest dictionary schema: {path}")
    raw_datasets = payload.get("datasets")
    if not isinstance(raw_datasets, dict):
        raise ValueError("QuantDB backtest dictionary missing 'datasets' mapping")

    entries: dict[str, DatasetDictEntry] = {}
    for name, item in raw_datasets.items():
        if not isinstance(item, dict):
            raise ValueError(f"Invalid dataset entry for {name!r}")
        fields_raw = item.get("fields") or []
        entries[name] = DatasetDictEntry(
            dataset=name,
            title=str(item.get("title") or name),
            rel_dir=str(item["rel_dir"]),
            layout=str(item["layout"]),
            symbol_col=item.get("symbol_col"),
            date_col=item.get("date_col"),
            pit_mode=str(item.get("pit_mode") or "same_day"),
            adjust=str(item.get("adjust") or "na"),
            description=str(item.get("description") or ""),
            fields=frozenset(str(f) for f in fields_raw),
        )
    return entries


def list_datasets(*, dict_path: str | None = None) -> list[str]:
    """List all level-1 registered QuantDB dataset names."""
    return sorted(load_backtest_dictionary(dict_path).keys())


def get_dataset_spec(
    dataset: str, *, dict_path: str | None = None
) -> DatasetDictEntry:
    """Return the registered entry for a level-1 dataset name."""
    registry = load_backtest_dictionary(dict_path)
    if dataset not in registry:
        raise ValueError(
            f"Unregistered QuantDB dataset {dataset!r}; register it in {DICTIONARY_PATH.name} first"
        )
    return registry[dataset]


def list_fields(dataset: str, *, dict_path: str | None = None) -> list[str]:
    """List all level-2 registered field names under ``dataset``."""
    return sorted(get_dataset_spec(dataset, dict_path=dict_path).fields)


def validate_dataset_fields(
    dataset: str,
    fields: Sequence[str],
    *,
    dict_path: str | None = None,
) -> DatasetDictEntry:
    """Validate that ``dataset`` and every requested field are registered."""
    spec = get_dataset_spec(dataset, dict_path=dict_path)
    requested = [str(f) for f in fields]
    if not requested:
        raise ValueError(f"At least one field must be requested from dataset {dataset!r}")
    if not spec.fields:
        raise ValueError(
            f"Dataset {dataset!r} has no registered fields in {DICTIONARY_PATH.name}"
        )
    unknown = sorted(set(requested) - spec.fields)
    if unknown:
        raise ValueError(
            f"Unregistered field(s) in QuantDB dataset {dataset!r}: {', '.join(unknown)}"
        )
    return spec


def _default_quantdb_root() -> Path:
    env_dir = (
        os.getenv("QM_QUANTDB_DATA_DIR") or os.getenv("QUANTDB_DATA_DIR") or ""
    ).strip()
    return Path(env_dir) if env_dir else Path("/data/quantdb")


def _normalize_keys(
    df: pd.DataFrame,
    spec: DatasetDictEntry,
    *,
    selected_fields: list[str],
) -> pd.DataFrame:
    """Expose canonical ``symbol`` / ``trade_date`` columns alongside requested fields."""
    out = pd.DataFrame(index=df.index)
    if spec.symbol_col and spec.symbol_col in df.columns:
        out["symbol"] = df[spec.symbol_col].astype(str).map(StockCodeUtil.to_suffix)
    if spec.date_col and spec.date_col in df.columns:
        out["trade_date"] = _parse_timestamp_series(df[spec.date_col]).dt.date
    for field in selected_fields:
        if field in ("symbol", "trade_date") and field in out.columns:
            continue
        if field in df.columns:
            out[field] = df[field]
    return out


def _read_partitioned(
    root: Path,
    spec: DatasetDictEntry,
    cols: list[str],
    *,
    start: date | None,
    end: date | None,
    symbols: Sequence[str] | None,
) -> pd.DataFrame:
    base = root / spec.rel_dir
    if not base.is_dir():
        raise ValueError(f"QuantDB dataset directory not found: {base}")
    if start is not None and end is not None:
        requested_days = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
        paths = (base / f"dt={day:%Y%m%d}" / "data.parquet" for day in requested_days)
        chosen = [part for part in paths if part.is_file()]
    else:
        start_token = start.strftime("%Y%m%d") if start else "00000000"
        end_token = end.strftime("%Y%m%d") if end else "99999999"
        chosen = sorted(base.glob("dt=[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]/data.parquet"))
        chosen = [part for part in chosen if start_token <= part.parent.name[3:] <= end_token]
    if not chosen:
        return pd.DataFrame(columns=cols)

    sym_set = {StockCodeUtil.to_suffix(s) for s in symbols} if symbols else None
    frames: list[pd.DataFrame] = []
    for part in chosen:
        df = pd.read_parquet(part, columns=cols)
        if sym_set is not None and spec.symbol_col and spec.symbol_col in df.columns:
            df = df[df[spec.symbol_col].astype(str).map(StockCodeUtil.to_suffix).isin(sym_set)]
        if not df.empty:
            frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=cols)


def _read_symbol_files(
    root: Path,
    spec: DatasetDictEntry,
    cols: list[str],
    *,
    symbols: Sequence[str] | None,
) -> pd.DataFrame:
    base = root / spec.rel_dir
    if not base.is_dir():
        raise ValueError(f"QuantDB dataset directory not found: {base}")
    if symbols:
        targets = [base / f"{StockCodeUtil.to_suffix(s)}.parquet" for s in symbols]
    else:
        targets = sorted(base.glob("*.parquet"))
    frames: list[pd.DataFrame] = []
    for path in targets:
        if not path.is_file():
            continue
        import pyarrow.parquet as pq

        schema_names = list(pq.read_schema(path).names)
        keep = [c for c in cols if c in schema_names]
        df = pd.read_parquet(path, columns=keep or None)
        if not df.empty:
            frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=cols)


def _read_single(
    root: Path,
    spec: DatasetDictEntry,
    cols: list[str],
    *,
    symbols: Sequence[str] | None,
) -> pd.DataFrame:
    base = root / spec.rel_dir
    if not base.is_dir():
        raise ValueError(f"QuantDB dataset directory not found: {base}")
    files = sorted(base.glob("*.parquet"))
    if not files:
        raise ValueError(f"No parquet files found in QuantDB dataset: {base}")
    frames: list[pd.DataFrame] = []
    sym_set = {StockCodeUtil.to_suffix(s) for s in symbols} if symbols else None
    for path in files:
        df = pd.read_parquet(path)
        keep = [c for c in cols if c in df.columns]
        df = df[keep]
        if sym_set is not None and spec.symbol_col and spec.symbol_col in df.columns:
            df = df[df[spec.symbol_col].astype(str).map(StockCodeUtil.to_suffix).isin(sym_set)]
        if not df.empty:
            frames.append(df)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=cols)


def read_registered_fields(
    dataset: str,
    fields: Sequence[str],
    *,
    symbols: Sequence[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    as_of: date | None = None,
    quantdb_root: Path | str | None = None,
    dict_path: str | None = None,
) -> pd.DataFrame:
    """Read validated level-2 ``fields`` from a registered level-1 ``dataset``."""
    spec = validate_dataset_fields(dataset, fields, dict_path=dict_path)
    if as_of is not None:
        reject_forward_return_fields(fields)
        if not spec.date_col and (spec.layout != "partition" or spec.pit_mode == "static_snapshot"):
            raise ValueError(f"QuantDB dataset {dataset!r} has no historical date evidence")
        end = min(end, as_of) if end is not None else as_of
    requested = list(dict.fromkeys(str(f) for f in fields))
    read_cols: list[str] = []
    for key_col in (spec.symbol_col, spec.date_col):
        if key_col and key_col not in read_cols:
            read_cols.append(key_col)
    for field in requested:
        if field not in read_cols:
            read_cols.append(field)

    root = Path(quantdb_root) if quantdb_root is not None else _default_quantdb_root()
    if spec.layout == "partition":
        raw = _read_partitioned(
            root, spec, read_cols, start=start, end=end, symbols=symbols
        )
    elif spec.layout == "symbol":
        raw = _read_symbol_files(root, spec, read_cols, symbols=symbols)
    elif spec.layout == "single":
        raw = _read_single(root, spec, read_cols, symbols=symbols)
    else:
        raise ValueError(f"Unsupported QuantDB layout {spec.layout!r} for {dataset!r}")

    if as_of is not None and spec.date_col and not raw.empty:
        if spec.date_col not in raw.columns:
            raise ValueError(f"QuantDB dataset {dataset!r} lacks its registered date column")
        dates = _parse_timestamp_series(raw[spec.date_col]).dt.date.astype(object)
        raw = raw.loc[dates.le(as_of)]
    return _normalize_keys(raw, spec, selected_fields=requested)
