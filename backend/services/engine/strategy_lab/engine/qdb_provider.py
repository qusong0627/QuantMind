"""Bounded QDB-only provider for PandasEngine.

Signals come from exact daily_backward partitions; execution and valuation
come from exact daily_unadjusted partitions. The provider never opens a
DuckDB connection or a wildcard partition view itself.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

import numpy as np
import pandas as pd

from backend.shared.corporate_action_snapshot import (
    CorporateActionSnapshot,
    build_snapshot,
    normalize_dividend_rows,
    theoretical_factor_multiplier,
    verify_symbol_actions,
)
from backend.shared.quantdb_reader import FACTOR_LIMIT, QDB
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.strategy_runtime.quantdb_topk import MAX_PANDAS_SYMBOLS

MAX_UNIVERSE_SYMBOLS = MAX_PANDAS_SYMBOLS
MAX_CALENDAR_DAYS = 2_520
MAX_ESTIMATED_ROWS = int(os.getenv("QDB_MAX_ESTIMATED_ROWS", "2000000"))
MAX_ACTION_VALIDATION_SESSIONS = 40
MAX_ACTION_VALIDATION_ROWS = int(os.getenv("QDB_MAX_ACTION_VALIDATION_ROWS", "500000"))
CORPORATE_ACTION_ALLOWLIST_PATH = Path(__file__).with_name(
    "qdb_backtest_allowlist.json"
)
_SIGNAL_COLUMNS = ("open", "high", "low", "close", "volume")
_EXECUTION_COLUMNS = ("open", "high", "low", "close", "volume", "amount")


def corporate_action_allowlist_required() -> bool:
    """Exact snapshot-hash pin. Off unless an operator opts in.

    Factor verification stays mandatory. The hash pin only admits the
    pre-audited Qcloud ranges in ``qdb_backtest_allowlist.json``. Generic
    symbols whose HFQ/raw factors and dividend file reconcile run without it.
    Set ``QDB_BACKTEST_REQUIRE_ALLOWLIST=true`` to restore the pin.
    """

    value = os.getenv("QDB_BACKTEST_REQUIRE_ALLOWLIST", "false").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _require_allowlisted_snapshot(
    snapshot: CorporateActionSnapshot,
    symbols: tuple[str, ...] | list[str],
    *,
    manifest: dict[str, Any] | None = None,
) -> None:
    """Permit only exact, audited QuantDB symbol/date snapshots.

    The factor/source reconciliation detects many data faults, but it cannot
    prove that a vendor source file is complete. This pin therefore bounds the
    initial supported data scope and rejects any changed snapshot.
    """
    if manifest is None:
        try:
            manifest = json.loads(
                CORPORATE_ACTION_ALLOWLIST_PATH.read_text(encoding="utf-8")
            )
        except Exception as exc:
            raise ValueError(
                "QuantDB corporate-action allowlist is unavailable"
            ) from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != 1
        or manifest.get("validator_version") != snapshot.validator_version
        or not isinstance(manifest.get("entries"), list)
    ):
        raise ValueError("QuantDB corporate-action allowlist is invalid")

    requested_symbols = sorted(StockCodeUtil.to_suffix(item) for item in symbols)
    requested_start = snapshot.start_date.isoformat()
    requested_end = snapshot.end_date.isoformat()
    matches = [
        entry
        for entry in manifest["entries"]
        if isinstance(entry, dict)
        and entry.get("status") == "approved"
        and entry.get("symbols") == requested_symbols
        and entry.get("start_date") == requested_start
        and entry.get("end_date") == requested_end
    ]
    if len(matches) != 1:
        raise ValueError(
            "QuantDB corporate-action range is outside the audited allowlist "
            f"for {','.join(requested_symbols)} {requested_start}..{requested_end}"
        )

    approved = matches[0]
    if (
        approved.get("snapshot_hash") != snapshot.snapshot_hash
        or approved.get("source_hashes") != dict(snapshot.source_hashes)
        or approved.get("factor_hashes") != dict(snapshot.factor_hashes)
    ):
        raise ValueError(
            "QuantDB corporate-action snapshot no longer matches its audited "
            f"allowlist entry for {','.join(requested_symbols)} "
            f"{requested_start}..{requested_end}"
        )


class QDBBacktestProvider:
    """Preload only the bounded symbols and dates required by one run."""

    def __init__(
        self,
        *,
        start: date,
        end: date,
        symbols: list[str],
        benchmark: str,
        require_historical_status: bool = False,
        require_full_coverage: bool = True,
    ) -> None:
        if start >= end:
            raise ValueError("backtest range must span at least two dates")
        normalized = [StockCodeUtil.to_suffix(item) for item in symbols]
        if not normalized or len(normalized) > MAX_UNIVERSE_SYMBOLS:
            raise ValueError(
                f"universe must contain 1 to {MAX_UNIVERSE_SYMBOLS} symbols"
            )
        if len(set(normalized)) != len(normalized):
            raise ValueError("universe contains duplicate symbols")
        self.start = start
        self.end = end
        self.symbols = tuple(sorted(normalized))
        self.benchmark = StockCodeUtil.to_suffix(benchmark)
        if (end - start).days > MAX_CALENDAR_DAYS:
            raise ValueError(
                f"backtest date range exceeds {MAX_CALENDAR_DAYS} calendar days"
            )

        self._calendar = QDB.trading_days(start, end)
        if len(self._calendar) < 2:
            raise ValueError("QuantDB has fewer than two trading days in the range")
        estimated_rows = len(self._calendar) * len(self.symbols)
        if estimated_rows > MAX_ESTIMATED_ROWS:
            raise ValueError(
                "backtest input exceeds the row budget; reduce the date range or universe"
            )

        self._signals = self._read(
            dataset="kline",
            adjust="hfq",
            columns=_SIGNAL_COLUMNS,
            symbols=list(self.symbols),
        )
        self._execution = self._read(
            dataset="kline_none",
            adjust="none",
            columns=_EXECUTION_COLUMNS,
            symbols=list(self.symbols),
        )
        self._require_full_coverage = bool(require_full_coverage)
        self.skipped_symbols: dict[str, str] = {}
        self._validate_requested_symbol_coverage(
            self._signals, "daily_backward", require_full=self._require_full_coverage
        )
        self._validate_requested_symbol_coverage(
            self._execution, "daily_unadjusted", require_full=self._require_full_coverage
        )
        self._previous_signals, self._previous_execution = (
            self._read_action_validation_history()
        )
        self._benchmark_frame = self._load_benchmark()
        self._financial_cache: dict[tuple[str, str], pd.DataFrame] = {}
        self._data_versions: dict[str, str] = {}
        stock_status = self._load_historical_status() if require_historical_status else None
        self.corporate_action_snapshot = self._validate_corporate_action_coverage()
        self._actions_by_symbol = {}
        for action in self.corporate_action_snapshot.events:
            self._actions_by_symbol.setdefault(action.symbol, []).append(action)
        for dataset, frame in (
            ("daily_backward", self._signals),
            ("daily_unadjusted", self._execution),
            ("daily_backward_warmup", self._previous_signals),
            ("daily_unadjusted_warmup", self._previous_execution),
            ("index_daily", self._benchmark_frame),
            ("trading_calendar", pd.DataFrame({"trade_date": self._calendar})),
        ):
            self._record_data_version(dataset, frame)
        self._bars = self._build_execution_bars(stock_status)
        self._raw_close_matrix = self._build_close_matrix(self._execution)
        self._hfq_close_matrix = self._build_close_matrix(self._signals)

    def _drop_symbols(self, reasons: dict[str, str]) -> None:
        if not reasons:
            return
        drop_set = set(reasons)
        if not hasattr(self, "skipped_symbols"):
            self.skipped_symbols = {}
        self.skipped_symbols.update(reasons)
        remaining = tuple(sym for sym in self.symbols if sym not in drop_set)
        if not remaining:
            sample = ", ".join(f"{k}({v})" for k, v in list(reasons.items())[:5])
            raise ValueError(
                f"All requested symbols were skipped due to missing QuantDB data: {sample}"
            )
        self.symbols = remaining
        for attr in ("_signals", "_execution", "_previous_signals", "_previous_execution"):
            frame = getattr(self, attr, None)
            if isinstance(frame, pd.DataFrame) and not frame.empty and "symbol" in frame.columns:
                setattr(self, attr, frame[~frame["symbol"].isin(drop_set)])
        sample = ", ".join(f"{k}:{v}" for k, v in list(reasons.items())[:10])
        logger.warning(
            "QDBBacktestProvider skipped %d symbol(s) with missing/invalid data: %s",
            len(reasons),
            sample,
        )

    def _record_data_version(self, dataset: str, frame: pd.DataFrame) -> None:
        dtype_payload = [(str(name), str(dtype)) for name, dtype in frame.dtypes.items()]
        version = sha256(json.dumps(dtype_payload).encode("utf-8"))
        version.update(pd.util.hash_pandas_object(frame, index=False).values.tobytes())
        digest = version.hexdigest()
        versions = getattr(self, "_data_versions", None)
        if versions is None:
            return
        if versions.setdefault(dataset, digest) != digest:
            raise ValueError(f"QuantDB data changed during backtest: {dataset}")

    def data_version(self) -> dict[str, Any]:
        sources = {
            **self._data_versions,
            "corporate_actions": self.corporate_action_snapshot.snapshot_hash,
        }
        payload = {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "symbols": self.symbols,
            "benchmark": self.benchmark,
            "sources": sources,
        }
        if self.skipped_symbols:
            payload["skipped_symbols"] = self.skipped_symbols
        digest = sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        return {**payload, "digest": digest}

    @staticmethod
    def _resolve_named_universe(name: str) -> list[str]:
        frame = QDB.universe(name)
        if frame is None or frame.empty:
            raise ValueError(f"QuantDB could not resolve universe {name!r}")
        symbol_col = next(
            (column for column in ("symbol", "Symbol", "wind_code") if column in frame),
            None,
        )
        if symbol_col is None:
            raise ValueError(f"QuantDB universe {name!r} has no symbol column")
        symbols = sorted(
            {
                StockCodeUtil.to_suffix(str(value))
                for value in frame[symbol_col].dropna().tolist()
            }
        )
        if len(symbols) > MAX_UNIVERSE_SYMBOLS:
            raise ValueError(
                f"universe exceeds {MAX_UNIVERSE_SYMBOLS} symbols; use a smaller pool"
            )
        return symbols

    @property
    def calendar(self) -> list[date]:
        return list(self._calendar)

    def signal_panel(
        self, signal_dates: list[pd.Timestamp] | tuple[pd.Timestamp, ...]
    ) -> pd.DataFrame:
        """Build the bounded cross-section supplied to ``generate_batch``.

        Each signal-date row uses the same last-observation-at-or-before-date
        rule as ``snapshot``. The panel is limited to this provider's requested
        symbols and dates; it never performs a new QuantDB read.
        """

        dates = [pd.Timestamp(value).normalize() for value in signal_dates]
        if not dates:
            return pd.DataFrame(columns=["symbol", "trade_date", *_SIGNAL_COLUMNS])
        if len(dates) * len(self.symbols) > MAX_ESTIMATED_ROWS:
            raise ValueError("vectorized signal panel exceeds the row budget")

        grid = pd.DataFrame(
            {
                "trade_date": [day for day in dates for _ in self.symbols],
                "symbol": list(self.symbols) * len(dates),
            }
        ).sort_values(["trade_date", "symbol"], kind="mergesort")
        source = self._signals.rename(columns={"trade_date": "source_date"}).sort_values(
            ["source_date", "symbol"], kind="mergesort"
        )
        panel = pd.merge_asof(
            grid,
            source,
            left_on="trade_date",
            right_on="source_date",
            by="symbol",
            direction="backward",
            allow_exact_matches=True,
        )
        panel = panel.loc[panel["source_date"].notna()].drop(columns="source_date")
        return panel[["symbol", "trade_date", *_SIGNAL_COLUMNS]].reset_index(drop=True)

    def _read(
        self,
        *,
        dataset: str,
        adjust: str,
        columns: tuple[str, ...],
        symbols: list[str],
    ) -> pd.DataFrame:
        frame = QDB.range(
            dataset,
            self.start,
            self.end,
            symbols=symbols,
            adjust=adjust,
            columns=columns,
        )
        if frame is None or frame.empty:
            raise ValueError(
                f"QuantDB {dataset} has no readable rows from {self.start} to {self.end}"
            )
        missing = {"symbol", "trade_date", *columns} - set(frame.columns)
        if missing:
            raise ValueError(
                f"QuantDB {dataset} is missing required columns: {', '.join(sorted(missing))}"
            )
        if len(frame) > MAX_ESTIMATED_ROWS:
            raise ValueError("QuantDB returned more rows than the backtest row budget")
        trade_dates = frame["trade_date"].dt.date
        frame = frame.loc[
            frame["symbol"].isin(self.symbols)
            & (trade_dates >= self.start)
            & (trade_dates <= self.end)
        ].copy()
        return frame.sort_values(["trade_date", "symbol"]).reset_index(drop=True)

    def _load_benchmark(self) -> pd.DataFrame:
        frame = QDB.range(
            "index_kline",
            self.start,
            self.end,
            symbols=[self.benchmark],
            adjust="none",
            columns=("close",),
        )
        if frame is None or frame.empty or "close" not in frame.columns:
            return pd.DataFrame(columns=["symbol", "trade_date", "close"])
        return frame.sort_values("trade_date").reset_index(drop=True)

    def resolve_universe(self, name: str) -> list[str]:
        return self._resolve_named_universe(name)

    def history(
        self,
        symbol: str | None = None,
        n: int = 20,
        field: str = "close",
        fields: list[str] | tuple[str, ...] | None = None,
        symbols: list[str] | tuple[str, ...] | None = None,
        today: pd.Timestamp | None = None,
    ) -> pd.Series | pd.DataFrame:
        requested = (
            [StockCodeUtil.to_suffix(item) for item in symbols]
            if symbols
            else [StockCodeUtil.to_suffix(symbol)]
            if symbol
            else []
        )
        if not requested or n <= 0:
            return pd.DataFrame() if symbols else pd.Series(dtype=float)
        cutoff = pd.Timestamp(today).date() if today is not None else self.end
        trade_dates = self._signals["trade_date"].dt.date
        frame = self._signals.loc[
            self._signals["symbol"].isin(requested)
            & (trade_dates <= cutoff)
        ].copy()
        if fields:
            chosen = [column for column in fields if column in frame.columns]
            frame = frame[["symbol", "trade_date", *chosen]]
        elif field in frame.columns:
            frame = frame[["symbol", "trade_date", field]]
        frame = (
            frame.sort_values(["symbol", "trade_date"])
            .groupby("symbol", sort=False, group_keys=False)
            .tail(n)
        )
        if symbols:
            if field in frame.columns and not fields:
                frame = frame.pivot(index="trade_date", columns="symbol", values=field)
            return frame
        if frame.empty:
            return pd.DataFrame() if fields else pd.Series(dtype=float)
        frame = frame.loc[frame["symbol"] == requested[0]].set_index("trade_date")
        if fields:
            return frame.drop(columns="symbol", errors="ignore")
        if field not in frame.columns:
            return pd.Series(dtype=float)
        return frame[field]

    def feature(
        self,
        symbol: str,
        name: str,
        n: int = 1,
        today: pd.Timestamp | None = None,
    ) -> float | pd.Series | None:
        column = str(name).lstrip("$")
        series = self.history(symbol=symbol, n=n, field=column, today=today)
        if not isinstance(series, pd.Series) or series.empty:
            return None
        return float(series.iloc[-1]) if n == 1 else series

    def factors(
        self, fields: list[str] | tuple[str, ...], *, today: date, source: str = "l1"
    ) -> pd.DataFrame:
        """Read one signal-day QuantDB factor partition for the frozen universe."""
        if today not in self._calendar:
            raise ValueError("QuantDB factor date must be a backtest trading day")
        if source not in {"features", "l1", "l2", "l1_l2"}:
            raise ValueError(f"Unsupported QuantDB factor source: {source}")
        if not isinstance(fields, (list, tuple)) or not 0 < len(fields) <= FACTOR_LIMIT:
            raise ValueError(f"Request 1 to {FACTOR_LIMIT} QuantDB factor fields")
        if any(not isinstance(field, str) or field in {"symbol", "trade_date"} for field in fields):
            raise ValueError("QuantDB factor fields must be column names")
        from backend.shared.strategy_runtime.quantdb_dict_reader import reject_forward_return_fields

        reject_forward_return_fields(fields)
        wanted = list(dict.fromkeys(fields))
        frame = QDB.factors(self.symbols, today, wanted, dataset=source)
        if frame.empty or set(wanted).difference(frame.columns):
            raise ValueError(f"QuantDB {source} factor coverage unavailable for {today}")
        frame = frame.loc[:, ["symbol", *wanted]].sort_values("symbol")
        self._record_data_version(f"{source}/{today}/{','.join(wanted)}", frame)
        frame = frame.set_index("symbol", verify_integrity=True)
        return frame

    def dataset(
        self,
        name: str,
        fields: list[str] | tuple[str, ...],
        *,
        today: date | pd.Timestamp | None = None,
        symbols: list[str] | tuple[str, ...] | None = None,
        start: date | pd.Timestamp | None = None,
        end: date | pd.Timestamp | None = None,
    ) -> pd.DataFrame:
        """Read registered level-2 fields from any level-1 QuantDB dataset.

        Enforces the run's frozen universe and point-in-time cutoff (``today``).
        """
        from backend.shared.strategy_runtime.quantdb_dict_reader import (
            get_dataset_spec,
            read_registered_fields,
        )

        spec = get_dataset_spec(name)
        cutoff = pd.Timestamp(today).date() if today is not None else self.end
        if cutoff > self.end:
            cutoff = self.end

        allowed_set = set(self.symbols)
        if symbols is not None:
            requested = [StockCodeUtil.to_suffix(s) for s in symbols]
            outside = sorted(set(requested) - allowed_set)
            if outside:
                raise ValueError(
                    f"Requested symbols outside frozen backtest universe: {', '.join(outside[:5])}"
                )
            chosen_symbols = requested
        else:
            chosen_symbols = list(self.symbols)

        if spec.layout == "partition":
            win_end = pd.Timestamp(end).date() if end is not None else cutoff
            if win_end > cutoff:
                win_end = cutoff
            win_start = pd.Timestamp(start).date() if start is not None else win_end
            if win_start > win_end:
                raise ValueError("dataset start date cannot exceed end/signal date")
            frame = read_registered_fields(
                name,
                fields,
                symbols=chosen_symbols,
                start=win_start,
                end=win_end,
                as_of=cutoff,
            )
        elif spec.layout == "symbol":
            frame = read_registered_fields(
                name,
                fields,
                symbols=chosen_symbols,
                as_of=cutoff,
            )
        else:
            frame = read_registered_fields(
                name,
                fields,
                symbols=chosen_symbols if spec.symbol_col else None,
                as_of=cutoff,
            )

        self._record_data_version(
            f"dict:{name}/{cutoff}/{','.join(fields)}", frame
        )
        return frame.copy(deep=True)

    def financial(
        self,
        symbol: str,
        statement: str = "income",
        *,
        today: pd.Timestamp | date | None = None,
        fields: list[str] | tuple[str, ...] | None = None,
    ) -> pd.DataFrame:
        """Return one symbol's financial rows announced by the signal date."""

        normalized = StockCodeUtil.to_suffix(symbol)
        if normalized not in self.symbols:
            raise ValueError(
                f"financial data requested outside the backtest universe: {normalized}"
            )
        cutoff = pd.Timestamp(today).date() if today is not None else self.end
        if cutoff < self.start or cutoff > self.end:
            raise ValueError("financial cutoff is outside the requested backtest range")

        key = (normalized, str(statement))
        if key not in self._financial_cache:
            frame = QDB.financial(normalized, statement, end=self.end)
            self._financial_cache[key] = (
                frame.copy() if isinstance(frame, pd.DataFrame) else pd.DataFrame()
            )
            self._record_data_version(
                f"financial/{statement}/{normalized}", self._financial_cache[key]
            )
        frame = self._financial_cache[key]
        if frame.empty or "m_anntime" not in frame.columns:
            return pd.DataFrame(columns=list(fields or ()))

        announced_text = frame["m_anntime"].astype(str).str.replace(
            r"\.0$", "", regex=True
        )
        announced = pd.to_datetime(
            announced_text, format="%Y%m%d", errors="coerce"
        )
        announced = announced.fillna(pd.to_datetime(announced_text, errors="coerce"))
        visible = frame.loc[announced.dt.date.le(cutoff)].copy()
        if fields is not None:
            selected = [column for column in fields if column in visible.columns]
            visible = visible[selected]
        return visible.reset_index(drop=True)

    def list_features(self) -> list[str]:
        return list(_SIGNAL_COLUMNS)

    def snapshot(
        self,
        date: pd.Timestamp | None = None,
        symbols: list[str] | tuple[str, ...] | None = None,
    ) -> pd.DataFrame:
        if date is None:
            return pd.DataFrame()
        chosen = {StockCodeUtil.to_suffix(item) for item in (symbols or self.symbols)}
        rows = self._signals.loc[
            self._signals["symbol"].isin(chosen)
            & self._signals["trade_date"].le(pd.Timestamp(date))
        ]
        if rows.empty:
            return pd.DataFrame()
        latest = rows.sort_values("trade_date").groupby("symbol", as_index=False).tail(1)
        return latest.set_index("symbol").drop(columns="trade_date")

    def benchmark_history(
        self, symbol: str, n: int, today: pd.Timestamp | None
    ) -> pd.Series:
        if self._benchmark_frame.empty:
            return pd.Series(dtype=float)
        cutoff = pd.Timestamp(today) if today is not None else pd.Timestamp(self.end)
        rows = self._benchmark_frame.loc[
            self._benchmark_frame["trade_date"].le(cutoff)
        ].tail(n)
        return pd.Series(
            rows["close"].to_numpy(), index=pd.DatetimeIndex(rows["trade_date"])
        )

    def benchmark_close_on(self, today: pd.Timestamp) -> float | None:
        rows = self._benchmark_frame.loc[
            self._benchmark_frame["trade_date"].eq(today), "close"
        ]
        if len(rows) != 1:
            return None
        close = _number(rows.iloc[0])
        return close if close > 0 else None

    def _build_close_matrix(self, frame: pd.DataFrame) -> np.ndarray:
        """Build a compact (n_dates, n_syms) float64 close matrix with NaN for missing."""
        n_dates = len(self._calendar)
        n_syms = len(self.symbols)
        mat = np.full((n_dates, n_syms), np.nan, dtype=np.float64)
        if frame is None or frame.empty:
            return mat
        d_idx = frame["trade_date"].dt.date.map(self._date_to_id)
        s_idx = frame["symbol"].map(self._sym_to_id)
        closes = pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype=np.float64)
        valid = d_idx.notna().to_numpy() & s_idx.notna().to_numpy()
        di = d_idx.to_numpy()[valid].astype(np.int64)
        si = s_idx.to_numpy()[valid].astype(np.int64)
        cv = closes[valid]
        seen = np.zeros((n_dates, n_syms), dtype=np.bool_)
        for r, c, val in zip(di.tolist(), si.tolist(), cv.tolist(), strict=True):
            if seen[r, c]:
                raise ValueError(
                    f"duplicate QuantDB close row for {self.symbols[c]} on {self._calendar[r]}"
                )
            seen[r, c] = True
            if math.isfinite(val) and val > 0:
                mat[r, c] = val
        return mat

    def execution_bar(self, symbol: str, trade_date: date):
        norm = StockCodeUtil.to_suffix(symbol)
        key = (norm, trade_date)
        cached = self._bars.get(key)
        if cached is not None:
            return cached
        si = self._sym_to_id.get(norm)
        di = self._date_to_id.get(trade_date)
        if si is None or di is None:
            return None
        mat = getattr(self, "_exec_mat", None)
        if mat is None or not bool(self._exec_present[di, si]):
            return None
        from backend.services.simulation.services.local_market_data import (
            DailyBar,
            compute_limits,
        )
        from backend.services.simulation.services.market_rules import lot_size_for_symbol

        raw_open, raw_high, raw_low, raw_close, raw_vol, raw_amt = mat[:, di, si]
        scale = self._scale_by_day.get(trade_date, 1.0)
        volume_factor = 100.0 if scale < 1.0 else 1.0
        amount_factor = 1.0 if scale < 1.0 else 10_000.0
        close = _positive(raw_close)
        volume = max(_number(raw_vol), 0.0) * volume_factor
        amount = max(_number(raw_amt), 0.0) * amount_factor
        pre_close = self._lookup_prev_close(norm, si, di)
        if self._stock_status is not None and key not in self._stock_status:
            raise ValueError(f"Missing historical ST status for {norm} on {trade_date}")
        is_st = (
            self._stock_status[(norm, trade_date)]
            if self._stock_status is not None
            else norm in self._st_symbols
        )
        limit_up, limit_down = compute_limits(
            norm, pre_close, is_st=is_st, trade_date=trade_date
        )
        bar = DailyBar(
            symbol=norm,
            trade_date=trade_date,
            open=_number(raw_open),
            high=_number(raw_high),
            low=_number(raw_low),
            close=close,
            volume=volume,
            amount=amount,
            vwap=amount / volume if amount > 0 and volume > 0 else close,
            pre_close=pre_close,
            limit_up=limit_up,
            limit_down=limit_down,
            is_st=is_st,
            suspended=volume <= 0,
            lot_size=lot_size_for_symbol(norm),
        )
        self._bars[key] = bar
        return bar

    def _lookup_prev_close(self, symbol: str, si: int, di: int) -> float:
        raw_mat = getattr(self, "_raw_close_matrix", None)
        previous = float(self._initial_prev_close.get(symbol, 0.0))
        last_session = None
        if raw_mat is not None and di > 0:
            col = raw_mat[:di, si]
            pos = np.flatnonzero(np.isfinite(col) & (col > 0))
            if pos.size > 0:
                previous = float(col[pos[-1]])
                last_session = self._calendar[pos[-1]]
        # A suspension can span the ex-date. Adjust only events since the last quote.
        for action in self._actions_by_symbol.get(symbol, ()):
            if (previous > 0 and action.effective_date <= self._calendar[di]
                    and (last_session is None or action.effective_date > last_session)):
                previous /= theoretical_factor_multiplier(previous, action)
        return previous

    def analysis_hfq_prices(
        self, symbol: str, trade_date: date
    ) -> tuple[float, float] | None:
        """Return the matched raw/HFQ closes used by the shadow NAV adapter."""
        si = self._sym_to_id.get(StockCodeUtil.to_suffix(symbol))
        di = self._date_to_id.get(trade_date)
        if si is None or di is None:
            return None
        raw = float(self._raw_close_matrix[di, si])
        hfq = float(self._hfq_close_matrix[di, si])
        if not (math.isfinite(raw) and math.isfinite(hfq) and raw > 0 and hfq > 0):
            return None
        return raw, hfq

    @staticmethod
    def _close_map(frame: pd.DataFrame) -> dict[tuple[str, date], float]:
        result: dict[tuple[str, date], float] = {}
        if frame is None or frame.empty:
            return result
        norm_cache: dict[str, str] = {}
        symbols = frame["symbol"].tolist()
        dates = frame["trade_date"].dt.date.tolist()
        closes = frame["close"].tolist()
        for raw_symbol, trade_date, raw_close in zip(
            symbols, dates, closes, strict=True
        ):
            symbol = norm_cache.get(raw_symbol)
            if symbol is None:
                symbol = StockCodeUtil.to_suffix(str(raw_symbol))
                norm_cache[raw_symbol] = symbol
            key = (symbol, trade_date)
            if key in result:
                raise ValueError(
                    f"duplicate QuantDB close row for {symbol} on {trade_date}"
                )
            close = _positive(raw_close)
            if close > 0:
                result[key] = close
        return result

    def is_st(self, symbol: str, today: pd.Timestamp | None = None) -> bool:
        if today is None:
            return False
        bar = self.execution_bar(symbol, pd.Timestamp(today).date())
        return bool(bar is not None and bar.is_st)

    def is_tradable(self, symbol: str, today: pd.Timestamp | None = None) -> bool:
        if today is None:
            return False
        bar = self.execution_bar(symbol, pd.Timestamp(today).date())
        return bool(bar is not None and not bar.suspended)

    def _load_historical_status(self) -> dict[tuple[str, date], bool]:
        fields = ("is_st",)
        status = self._read(
            dataset="features", adjust="none", columns=fields, symbols=list(self.symbols)
        )
        allow_skip = not getattr(self, "_require_full_coverage", True)
        self._validate_requested_symbol_coverage(
            status,
            "features_daily.is_st",
            require_full=not allow_skip,
        )
        if allow_skip and not status.empty:
            status = status[status["symbol"].isin(set(self.symbols))].copy()
        flags = pd.to_numeric(status["is_st"], errors="coerce")
        valid_mask = flags.isin([0, 1])
        if not valid_mask.all():
            if not allow_skip:
                raise ValueError("QuantDB features_daily.is_st contains unknown trading status")
            bad_syms = sorted(set(status.loc[~valid_mask, "symbol"].astype(str)))
            self._drop_symbols(dict.fromkeys(bad_syms, "invalid_features_daily_is_st"))
            keep = status["symbol"].isin(set(self.symbols)) & valid_mask
            status = status.loc[keep].copy()
            flags = flags.loc[keep]
        self._record_data_version("features_daily.is_st", status)
        keys = zip(status["symbol"], status["trade_date"].dt.date, strict=True)
        return dict(zip(keys, flags.astype(bool), strict=True))

    def _build_execution_bars(
        self, stock_status: dict[tuple[str, date], bool] | None = None
    ) -> dict[tuple[str, date], Any]:
        """Prepare compact raw execution index; construct DailyBar lazily on demand."""
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
        from backend.services.simulation.services.local_market_data import (
            _detect_amount_scale,
            extract_st_symbols,
        )

        self._st_symbols = set()
        if stock_status is None:
            detail = QuantDBDataHub.get_instance().fetch_stock_list()
            self._st_symbols = extract_st_symbols(detail)
            self._record_data_version(
                "instrument_detail.is_st", pd.DataFrame({"symbol": sorted(self._st_symbols)})
            )

        self._stock_status = stock_status
        self._initial_prev_close = (
            self._previous_execution.sort_values("trade_date")
            .loc[lambda rows: rows["close"] > 0]
            .drop_duplicates("symbol", keep="last")
            .set_index("symbol")["close"]
            .to_dict()
            if not self._previous_execution.empty
            else {}
        )
        self._sym_to_id = {s: i for i, s in enumerate(self.symbols)}
        self._date_to_id = {d: i for i, d in enumerate(self._calendar)}
        exec_dates = self._execution["trade_date"].dt.date
        self._scale_by_day = {
            day: _detect_amount_scale(frame)
            for day, frame in self._execution.groupby(exec_dates, sort=True)
        }
        n_dates = len(self._calendar)
        n_syms = len(self.symbols)
        exec_mat = np.full((6, n_dates, n_syms), np.nan, dtype=np.float64)
        exec_present = np.zeros((n_dates, n_syms), dtype=np.bool_)
        d_idx = exec_dates.map(self._date_to_id)
        s_idx = self._execution["symbol"].map(self._sym_to_id)
        valid = d_idx.notna().to_numpy() & s_idx.notna().to_numpy()
        di = d_idx.to_numpy()[valid].astype(np.int64)
        si = s_idx.to_numpy()[valid].astype(np.int64)
        exec_present[di, si] = True
        for k, col in enumerate(("open", "high", "low", "close", "volume", "amount")):
            vals = pd.to_numeric(self._execution[col], errors="coerce").to_numpy(dtype=np.float64)
            exec_mat[k, di, si] = vals[valid]
        self._exec_mat = exec_mat
        self._exec_present = exec_present
        return {}

    def _read_action_validation_history(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Read a bounded pre-start buffer to verify the first interval factor step."""
        previous_days = QDB.trading_days(
            self.start - timedelta(days=90), self.start - timedelta(days=1)
        )
        if not previous_days:
            return pd.DataFrame(), pd.DataFrame()
        previous_days = previous_days[-MAX_ACTION_VALIDATION_SESSIONS:]
        estimated_rows = len(previous_days) * len(self.symbols)
        if estimated_rows > MAX_ACTION_VALIDATION_ROWS:
            raise ValueError(
                "corporate-action validation history exceeds the row budget"
            )
        first_day = pd.Timestamp(previous_days[0]).date()
        last_day = pd.Timestamp(previous_days[-1]).date()
        signals = QDB.range(
            "kline",
            first_day,
            last_day,
            symbols=list(self.symbols),
            adjust="hfq",
            columns=("close",),
        )
        execution = QDB.range(
            "kline_none",
            first_day,
            last_day,
            symbols=list(self.symbols),
            adjust="none",
            columns=("close",),
        )
        return (
            signals if isinstance(signals, pd.DataFrame) else pd.DataFrame(),
            execution if isinstance(execution, pd.DataFrame) else pd.DataFrame(),
        )

    def _validate_requested_symbol_coverage(
        self, frame: pd.DataFrame, dataset: str, *, require_full: bool = True
    ) -> None:
        expected = set(self._calendar)
        if not expected:
            raise ValueError("QuantDB trading calendar is empty")
        by_symbol = frame["trade_date"].dt.date.groupby(frame["symbol"], sort=False)
        date_sets = by_symbol.agg(set)
        row_counts = by_symbol.size()
        missing_to_skip: dict[str, str] = {}
        for symbol in self.symbols:
            observed = date_sets.get(symbol, set())
            if row_counts.get(symbol, 0) > len(observed):
                raise ValueError(
                    f"QuantDB {dataset} has duplicate daily rows for {symbol}"
                )
            if not require_full:
                if not observed:
                    missing_to_skip[symbol] = f"missing_{dataset}"
                continue
            missing = sorted(expected - observed)
            if missing:
                sample = ", ".join(day.isoformat() for day in missing[:3])
                raise ValueError(
                    f"QuantDB {dataset} coverage is incomplete for {symbol}; "
                    f"missing {len(missing)} requested session(s), including {sample}"
                )
        if missing_to_skip:
            self._drop_symbols(missing_to_skip)

    def _validate_corporate_action_coverage(self) -> CorporateActionSnapshot:
        """Build a complete interval snapshot by reconciling source rows and factors."""
        raw_bars = pd.concat(
            [
                self._previous_execution,
                self._execution[["symbol", "trade_date", "close"]],
            ],
            ignore_index=True,
        )
        hfq_bars = pd.concat(
            [
                self._previous_signals,
                self._signals[["symbol", "trade_date", "close"]],
            ],
            ignore_index=True,
        )
        # Group once before checking corporate actions for every stock.
        raw_by_symbol = dict(iter(raw_bars.groupby("symbol", sort=False)))
        hfq_by_symbol = dict(iter(hfq_bars.groupby("symbol", sort=False)))
        allow_missing_optional = not getattr(self, "_require_full_coverage", True)

        def _has_factor_step(sym: str) -> bool:
            r = raw_by_symbol[sym]
            h = hfq_by_symbol[sym]
            if r.empty or h.empty:
                return False
            merged = r[["trade_date", "close"]].merge(
                h[["trade_date", "close"]], on="trade_date", suffixes=("_r", "_h")
            )
            rc = merged["close_r"].to_numpy(dtype=float)
            hc = merged["close_h"].to_numpy(dtype=float)
            valid = (rc > 0) & (hc > 0)
            if int(valid.sum()) < 2:
                return False
            ratios = hc[valid] / rc[valid]
            lo = float(ratios.min())
            hi = float(ratios.max())
            return lo > 0 and (hi / lo - 1.0) > 1e-5

        def _verify_one(symbol: str):
            # In dynamic/full-market mode for large universes, skip reading
            # per-symbol dividend parquet when HFQ/raw ratio is flat across the
            # entire requested window (no corporate action step occurred).
            if (
                allow_missing_optional
                and len(self.symbols) > 32
                and not _has_factor_step(symbol)
            ):
                return symbol, [], "skipped_flat_factor", "skipped_flat_factor", None
            try:
                if not QDB.symbol_file_exists("dividend", symbol):
                    if not allow_missing_optional:
                        raise ValueError(
                            f"QuantDB dividend coverage is unavailable for {symbol}; "
                            "cannot verify company actions"
                        )
                    candidates, source_hash = [], "missing_dividend_file_no_events"
                else:
                    source_rows = QDB.dividend_rows(symbol)
                    candidates, source_hash = normalize_dividend_rows(
                        symbol,
                        source_rows,
                        start_date=self.start,
                        end_date=self.end,
                    )
                verified, factor_hash = verify_symbol_actions(
                    symbol,
                    candidates,
                    raw_bars=raw_by_symbol[symbol],
                    hfq_bars=hfq_by_symbol[symbol],
                    start_date=self.start,
                    end_date=self.end,
                    allow_missing_baseline=allow_missing_optional,
                    allow_suspended_ex_date=allow_missing_optional,
                )
                return symbol, verified, source_hash, factor_hash, None
            except ValueError as exc:
                if not allow_missing_optional:
                    raise
                return symbol, [], "", "", f"corporate_action_unverified:{str(exc)[:120]}"

        events = []
        source_hashes: dict[str, str] = {}
        factor_hashes: dict[str, str] = {}
        ca_skipped: dict[str, str] = {}
        if len(self.symbols) > 8:
            with ThreadPoolExecutor(max_workers=min(8, len(self.symbols))) as pool:
                results = list(pool.map(_verify_one, self.symbols))
        else:
            results = [_verify_one(symbol) for symbol in self.symbols]
        for symbol, verified, source_hash, factor_hash, skip_reason in results:
            if skip_reason is not None:
                ca_skipped[symbol] = skip_reason
                continue
            events.extend(verified)
            source_hashes[symbol] = source_hash
            factor_hashes[symbol] = factor_hash
        if ca_skipped:
            self._drop_symbols(ca_skipped)

        snapshot = build_snapshot(
            start_date=self.start,
            end_date=self.end,
            events=events,
            source_hashes=source_hashes,
            factor_hashes=factor_hashes,
        )
        if corporate_action_allowlist_required():
            _require_allowlisted_snapshot(snapshot, self.symbols)
        return snapshot


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _positive(value: Any) -> float:
    number = _number(value)
    return number if number > 0 else 0.0
