"""QuantDB 三层统一只读入口（QDB）。

三层寻址 ``get(dataset, date, target)``：
- L1 dataset：逻辑名，屏蔽物理路径（注册表 ``DATASETS``）。
- L2 date：YYYYMMDD / YYYY-MM-DD / date / "latest" / (start, end)。
- L3 target：单个后缀式标的 / 指数代码 / 全市场 "*"。

铁律（见 docs/architecture/quantdb_usage.md §3）：
- 分区读只调 ``hub._read_partitioned`` / ``fetch_*`` / ``partition_columns`` /
  ``_partition_dates`` / ``latest_partition_date``。禁止 ``dt=*`` 全局视图，
  禁止手拼 SQL 直查 ``_get_duck_conn``。
- 每次 SELECT 前用 ``partition_columns`` 取列交集，缺列只降级该列。
- 分区枚举只用 ``_partition_dates`` / ``latest_partition_date``，不逐条 ``is_dir``。
- 分钟线委托 ``fetch_minute_kline``（生产 ``dt=`` 分区，旧 ``{SYM}.parquet`` 仅兼容）。
- ``history()`` 锁 ``daily_backward``，``day_bar()`` 锁 ``daily_unadjusted``。
- 只读公共数据：不写 ``data/quantdb``，不碰 ``.h5_cache`` / ``.panel_cache`` /
  ``.sync_state``，无租户维度，不走 ``owner_key``。
- ``l1`` 只读 ``dt=`` 分区，永不读根目录遗留快照。
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any
from collections.abc import Sequence

import pandas as pd

from backend.shared.stock_utils import StockCodeUtil

logger = logging.getLogger(__name__)

# layout: partition = dt=YYYYMMDD/data.parquet；symbol = 每标的一个 parquet；
#         minute = 生产按日分区，兼容旧单标的文件；single = 静态快照。
DATASETS: dict[str, dict[str, str]] = {
    "kline": {"rel": "1_kline_data/daily_backward", "layout": "partition"},
    "kline_hfq": {"rel": "1_kline_data/daily_backward", "layout": "partition"},
    "kline_qfq": {"rel": "1_kline_data/daily_forward", "layout": "partition"},
    "kline_none": {"rel": "1_kline_data/daily_unadjusted", "layout": "partition"},
    "index_kline": {"rel": "1_kline_data/index_daily", "layout": "partition"},
    "min1": {"rel": "1_kline_data/min1_kline", "layout": "minute"},
    "min5": {"rel": "1_kline_data/min5_kline", "layout": "minute"},
    "valuation": {"rel": "5_technical_derived/valuation", "layout": "partition"},
    "technical": {
        "rel": "5_technical_derived/technical_indicators",
        "layout": "partition",
    },
    "sentiment": {
        "rel": "5_technical_derived/market_sentiment",
        "layout": "partition",
    },
    "features": {"rel": "6_ml_datasets/features_daily", "layout": "partition"},
    # l1 只走 _partition_dates / _read_partitioned，不读根目录 l1_factors_*.parquet。
    "l1": {"rel": "6_ml_datasets/l1_factors", "layout": "partition"},
    "l2": {"rel": "6_ml_datasets/l2_factors", "layout": "partition"},
    "l1_l2": {"rel": "6_ml_datasets/l1_l2_factors", "layout": "partition"},
    "alpha": {"rel": "6_ml_datasets/alpha_library", "layout": "partition"},
    "dividend": {"rel": "3_financial_data/dividend_factors", "layout": "symbol"},
    "capital": {"rel": "3_financial_data/capital", "layout": "symbol"},
    "calendar": {"rel": "2_base_sector/trading_calendar", "layout": "single"},
    "sector": {"rel": "2_base_sector/sector_concept", "layout": "single"},
    "universe": {"rel": "2_base_sector/index_weights", "layout": "single"},
}

# 首版不进：未验证，调用直接拒绝，避免静默扫到不该读的目录。
EXCLUDED_DATASETS = frozenset({"margin_trading", "bond_etf", "hsgt"})

KLINE_OHLCV = ("symbol", "open", "high", "low", "close", "volume")
KLINE_DATASETS = frozenset(
    {"kline", "kline_hfq", "kline_qfq", "kline_none", "index_kline"}
)
RANGE_CHUNK_DAYS = 90
FACTOR_LIMIT = 20
_SYMBOL_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_STMT_RE = re.compile(r"^[A-Za-z0-9_]+$")
_ADJUST = {"hfq": "kline_hfq", "qfq": "kline_qfq", "none": "kline_none"}
_MINUTE_FREQ = {
    "min1": "1min",
    "min_1": "1min",
    "1min": "1min",
    "min5": "5min",
    "min_5": "5min",
    "5min": "5min",
}


def _hub() -> Any:
    from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

    return QuantDBDataHub.get_instance()


def _is_ident(name: str) -> bool:
    return bool(_IDENT_RE.fullmatch(name))


def _file_symbol(symbol: str) -> str:
    """文件名只接受后缀式代码，拒绝 ``..`` / 路径分隔符。"""
    sym = StockCodeUtil.to_suffix(symbol)
    return sym if _SYMBOL_RE.fullmatch(sym) else ""


def _normalize_day(value: str | date | datetime | None) -> str | None:
    """L2 归一化到 YYYYMMDD。``latest`` / None 原样留给调用方解析。"""
    if value is None or value == "latest":
        return "latest"
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    text = str(value).strip()
    if text == "latest":
        return "latest"
    digits = text.replace("-", "")
    if len(digits) == 8 and digits.isdigit():
        return digits
    raise ValueError(f"非法日期: {value!r}，期望 YYYYMMDD/YYYY-MM-DD/date/'latest'")


def _parse_day(value: str | date | datetime) -> date:
    norm = _normalize_day(value)
    if norm is None or norm == "latest":
        raise ValueError(f"非法日期: {value!r}")
    return date(int(norm[:4]), int(norm[4:6]), int(norm[6:8]))


def _as_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return _parse_day(value)


def _normalize_symbols(symbols: Sequence[str] | str | None) -> list[str]:
    if symbols is None or symbols == "*":
        return []
    if isinstance(symbols, str):
        symbols = [symbols]
    out = [StockCodeUtil.to_suffix(item) for item in symbols if item]
    return list(dict.fromkeys(out))


def _parse_timestamp_series(series: pd.Series) -> pd.Series:
    text = series.astype(str).str.replace(r"\.0$", "", regex=True)
    parsed = pd.to_datetime(text, format="%Y%m%d", errors="coerce")
    fallback = pd.to_datetime(text, errors="coerce")
    return parsed.fillna(fallback)


def _normalize_frame(df: pd.DataFrame) -> pd.DataFrame:
    """对外统一 ``DataFrame[symbol, trade_date, ...]``，``trade_date`` 为 datetime。

    kline / features 用 ``time``，l1/l2 用 ``date``。两者同时存在时以 ``date``
    为交易日（l1 分区末尾多余的 ``time`` 原样保留）。
    """
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy()
    rename: dict[str, str] = {}
    if "wind_code" in df.columns and "symbol" not in df.columns:
        rename["wind_code"] = "symbol"
    if "Symbol" in df.columns and "symbol" not in df.columns:
        rename["Symbol"] = "symbol"
    if rename:
        df = df.rename(columns=rename)
    if "trade_date" not in df.columns:
        if "date" in df.columns:
            df = df.rename(columns={"date": "trade_date"})
        elif "time" in df.columns:
            df = df.rename(columns={"time": "trade_date"})
        elif "dt" in df.columns:
            df = df.rename(columns={"dt": "trade_date"})
    if "trade_date" in df.columns and "dt" in df.columns:
        df = df.drop(columns=["dt"])
    if "symbol" in df.columns:
        df["symbol"] = df["symbol"].astype(str).map(StockCodeUtil.to_suffix)
    if "trade_date" in df.columns:
        df["trade_date"] = _parse_timestamp_series(df["trade_date"])
    df = df.drop(
        columns=[col for col in ("release_id", "published_at") if col in df.columns],
        errors="ignore",
    )
    front = [col for col in ("symbol", "trade_date") if col in df.columns]
    rest = [col for col in df.columns if col not in front]
    return df[front + rest]


def _prepare_columns(
    rel: str, dates: list[str], wanted: Sequence[str] | None
) -> tuple[list[str], list[str]]:
    """SELECT 前对每个分区取列交集。footer 读失败的分区跳过，不把整段吞空。"""
    hub = _hub()
    usable: list[str] = []
    shared: set[str] | None = None
    for dt in dates:
        try:
            cols = set(hub.partition_columns(rel, dt))
        except Exception as exc:
            logger.warning("partition_columns 失败 %s dt=%s: %s", rel, dt, exc)
            continue
        if not cols:
            continue
        usable.append(dt)
        shared = cols if shared is None else shared & cols
    if not usable or not shared:
        return [], []
    if wanted is None:
        chosen = sorted(col for col in shared if col != "dt" and _is_ident(col))
        if "symbol" in chosen:
            chosen = ["symbol", *[col for col in chosen if col != "symbol"]]
    else:
        chosen = [
            col for col in wanted if col in shared and col != "dt" and _is_ident(col)
        ]
    return chosen, usable


def _read_partition(
    rel: str,
    dates: list[str],
    wanted: Sequence[str] | None,
    symbols: list[str] | None = None,
    order_by: str = "symbol, dt",
) -> pd.DataFrame:
    if not dates:
        return pd.DataFrame()
    cols, usable = _prepare_columns(rel, dates, wanted)
    if not usable or not cols:
        return pd.DataFrame()
    if "symbol" not in cols and (wanted is None or "symbol" in (wanted or ())):
        logger.warning("分区缺少 symbol 列，跳过 %s dt=%s", rel, usable[-1])
        return pd.DataFrame()
    where_sql = ""
    bind: list | None = None
    if symbols:
        placeholders = ", ".join("?" for _ in symbols)
        where_sql = f"symbol IN ({placeholders})"
        bind = list(symbols)
    try:
        frame = _hub()._read_partitioned(
            rel,
            usable,
            cols=",".join(cols),
            where_sql=where_sql,
            bind=bind,
            order_by=order_by,
        )
    except Exception as exc:
        logger.warning("精确分区查询失败 %s: %s", rel, exc)
        return pd.DataFrame()
    return _normalize_frame(frame)


def _read_chunked(
    rel: str,
    dates: list[str],
    wanted: Sequence[str] | None,
    symbols: list[str] | None,
    order_by: str = "symbol, dt",
) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for offset in range(0, len(dates), RANGE_CHUNK_DAYS):
        chunk = dates[offset : offset + RANGE_CHUNK_DAYS]
        frames.append(_read_partition(rel, chunk, wanted, symbols, order_by))
    frames = [frame for frame in frames if frame is not None and not frame.empty]
    if not frames:
        return pd.DataFrame()
    df = frames[0] if len(frames) == 1 else pd.concat(frames, ignore_index=True)
    if {"symbol", "trade_date"}.issubset(df.columns):
        df = df.sort_values(["symbol", "trade_date"]).reset_index(drop=True)
    return df


def _resolve_dates(
    rel: str, day: str | date | datetime | tuple | list | None
) -> list[str]:
    hub = _hub()
    if isinstance(day, (tuple, list)) and len(day) == 2:
        start = _parse_day(day[0])
        end = _parse_day(day[1])
        if start > end:
            raise ValueError("start 必须 <= end")
        return hub._partition_dates(rel, start, end)
    norm = _normalize_day(day if day is not None else "latest")
    if norm == "latest":
        latest = hub.latest_partition_date(rel)
        return [latest] if latest else []
    dt = _parse_day(norm)  # type: ignore[arg-type]
    return hub._partition_dates(rel, dt, dt)


def _reject_excluded(dataset: str) -> None:
    name = str(dataset).split(":", 1)[0]
    if name in EXCLUDED_DATASETS or dataset in EXCLUDED_DATASETS:
        raise KeyError(f"数据集未纳入只读 SDK: {dataset}")


def _symbol_file(rel: str, symbol: str) -> Any:
    sym = _file_symbol(symbol)
    if not sym:
        return None
    hub = _hub()
    path = (hub.data_dir / rel / f"{sym}.parquet").resolve()
    root = (hub.data_dir / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return path


def _read_symbol_file(rel: str, symbol: str) -> pd.DataFrame:
    path = _symbol_file(rel, symbol)
    if path is None:
        return pd.DataFrame()
    try:
        return pd.read_parquet(path)
    except Exception as exc:
        logger.warning("读取 %s 失败: %s", path, exc)
        return pd.DataFrame()


def _minute_frames(
    freq: str,
    symbols: Sequence[str],
    start: date | None,
    end: date | None,
) -> pd.DataFrame:
    """分钟线一律走 ``fetch_minute_kline``。有分区时按 90 天分块，避免一次打开全部文件。"""
    rel = DATASETS[freq]["rel"]
    frames: list[pd.DataFrame] = []
    if start is None and end is None:
        windows: list[tuple[date | None, date | None]] = [(None, None)]
    else:
        dates = _hub()._partition_dates(rel, start, end)
        if not dates:
            windows = [(start, end)]
        else:
            windows = []
            for offset in range(0, len(dates), RANGE_CHUNK_DAYS):
                chunk = dates[offset : offset + RANGE_CHUNK_DAYS]
                windows.append((_parse_day(chunk[0]), _parse_day(chunk[-1])))
    for window_start, window_end in windows:
        for symbol in symbols:
            frame = QDB.minute(symbol, window_start, window_end, freq=freq)
            if frame is not None and not frame.empty:
                frames.append(frame)
    if not frames:
        return pd.DataFrame()
    df = frames[0] if len(frames) == 1 else pd.concat(frames, ignore_index=True)
    if {"symbol", "trade_date"}.issubset(df.columns):
        df = df.sort_values(["symbol", "trade_date"]).reset_index(drop=True)
    return df


class QDB:
    """策略友好的 QuantDB 只读 facade。无状态，全部静态方法。"""

    @staticmethod
    def symbols(dataset: str) -> list[str]:
        """List registered per-symbol files using the trusted dataset root."""
        name = str(dataset).strip()
        spec = DATASETS.get(name)
        if spec is None or spec["layout"] != "symbol":
            raise ValueError("symbols requires a registered per-symbol dataset")
        root = (_hub().data_dir / spec["rel"]).resolve()
        if not root.exists():
            return []
        symbols = []
        for path in root.glob("*.parquet"):
            symbol = _file_symbol(path.stem)
            if symbol and path.resolve().parent == root:
                symbols.append(symbol)
        return sorted(set(symbols))

    @staticmethod
    def symbol_file_exists(dataset: str, symbol: str) -> bool:
        """Return whether a registered per-symbol dataset is present."""
        spec = DATASETS.get(str(dataset).strip())
        if spec is None or spec["layout"] != "symbol":
            raise ValueError("symbol_file_exists requires a registered symbol dataset")
        return _symbol_file(spec["rel"], symbol) is not None

    @staticmethod
    def get(
        dataset: str,
        day: str | date | datetime | tuple | list | None = "latest",
        target: str | Sequence[str] | None = "*",
    ) -> pd.DataFrame:
        """三层寻址。允许逐层省略。空数据返回空表，不抛错。"""
        ds = str(dataset).strip()
        _reject_excluded(ds)
        if ds.startswith("financial:"):
            stmt = ds.split(":", 1)[1] or "income"
            syms = _normalize_symbols(target)
            if len(syms) != 1:
                return pd.DataFrame()
            if isinstance(day, (tuple, list)) and len(day) == 2:
                end: date | None = _parse_day(day[1])
            elif day in (None, "latest"):
                end = None
            else:
                end = _parse_day(day)  # type: ignore[arg-type]
            return QDB.financial(syms[0], stmt, end=end)
        if ds.startswith("universe:"):
            return QDB.universe(ds.split(":", 1)[1] or "csi300")
        if ds == "universe":
            pool = (
                target
                if isinstance(target, str) and target not in (None, "*")
                else "csi300"
            )
            return QDB.universe(str(pool))
        if ds == "calendar":
            if isinstance(day, (tuple, list)) and len(day) == 2:
                return QDB.calendar(_parse_day(day[0]), _parse_day(day[1]))
            return QDB.calendar()
        if ds == "sector":
            name = None if target in (None, "*") else str(target)
            return QDB.sector(name)
        if ds == "dividend":
            syms = _normalize_symbols(target)
            return QDB.dividend(syms[0]) if len(syms) == 1 else pd.DataFrame()
        if ds == "capital":
            syms = _normalize_symbols(target)
            return QDB.capital(syms[0]) if len(syms) == 1 else pd.DataFrame()

        spec = DATASETS.get(ds)
        if spec is None:
            raise KeyError(f"未知数据集: {dataset}")
        symbols = _normalize_symbols(target)
        if spec["layout"] == "minute":
            # range / latest / 单日都要显式标的，禁止默认全市场分钟扫描。
            if not symbols:
                return pd.DataFrame()
            if isinstance(day, (tuple, list)) and len(day) == 2:
                start, end = _parse_day(day[0]), _parse_day(day[1])
                if start > end:
                    raise ValueError("start 必须 <= end")
            elif day in (None, "latest"):
                start = end = None
            else:
                start = end = _parse_day(day)  # type: ignore[arg-type]
            return _minute_frames(ds, symbols, start, end)
        if spec["layout"] != "partition":
            raise ValueError(f"数据集 {ds} 必须使用专用读取方法")
        dates = _resolve_dates(spec["rel"], day)
        if not dates:
            return pd.DataFrame()
        return _read_partition(spec["rel"], dates, None, symbols or None)

    @staticmethod
    def range(
        dataset: str,
        start: str | date | datetime,
        end: str | date | datetime,
        symbols: Sequence[str] | None = None,
        adjust: str = "hfq",
        columns: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """区间批量读取，按 90 个分区日分块。kline 系按 ``adjust`` 选复权轨。"""
        ds = str(dataset).strip()
        _reject_excluded(ds)
        if ds.startswith("financial:") or ds in ("dividend", "capital"):
            raise ValueError("财务/分红请用 QDB.financial / QDB.dividend（单标的 PIT）")
        if ds == "kline":
            ds = _ADJUST.get(adjust, "kline_hfq")
        spec = DATASETS.get(ds)
        if spec is None:
            raise KeyError(f"未知数据集: {dataset}")
        if spec["layout"] not in {"partition", "minute"}:
            raise ValueError(f"数据集 {ds} 不是分区布局，不支持 range")
        syms = _normalize_symbols(symbols)
        start_day, end_day = _parse_day(start), _parse_day(end)
        if start_day > end_day:
            raise ValueError("start 必须 <= end")
        if spec["layout"] == "minute":
            if not syms:
                raise ValueError("分钟线 range 必须显式指定 symbols")
            return _minute_frames(ds, syms, start_day, end_day)
        dates = _hub()._partition_dates(spec["rel"], start_day, end_day)
        if not dates:
            return pd.DataFrame()
        if columns:
            wanted: Sequence[str] | None = ["symbol", *list(columns)]
        elif ds in KLINE_DATASETS:
            wanted = [*KLINE_OHLCV, "amount"]
        else:
            wanted = None
        return _read_chunked(spec["rel"], dates, wanted, syms or None)

    @staticmethod
    def history(
        symbols: Sequence[str],
        signal_date: date | datetime | str,
        bars: int = 60,
    ) -> pd.DataFrame:
        """已完成日线，锁死后复权。返回 ``[symbol, trade_date, OHLCV]``。

        窗口与在线快照一致：``signal_date`` 往前 ``bars * 2 + 40`` 个自然日，
        再按标的取最后 ``bars`` 根。空数据返回空表（快照层负责「整日无行情」报错）。
        """
        syms = _normalize_symbols(symbols)
        if not syms or bars <= 0:
            return pd.DataFrame()
        end = _as_date(signal_date)
        start = end - timedelta(days=bars * 2 + 40)
        rel = DATASETS["kline_hfq"]["rel"]
        dates = _hub()._partition_dates(rel, start, end)
        if not dates:
            return pd.DataFrame()
        frame = _read_chunked(rel, dates, list(KLINE_OHLCV), syms)
        if frame.empty or "trade_date" not in frame.columns:
            return frame
        frame = frame.loc[frame["trade_date"].dt.date <= end].copy()
        if frame.empty:
            return pd.DataFrame()
        parts = [
            group.tail(bars)
            for _, group in frame.sort_values("trade_date").groupby(
                "symbol", sort=False
            )
        ]
        if not parts:
            return pd.DataFrame()
        return (
            pd.concat(parts, ignore_index=True)
            .sort_values(["symbol", "trade_date"])
            .reset_index(drop=True)
        )

    @staticmethod
    def day_bar(
        symbols: Sequence[str], trade_date: date | datetime | str
    ) -> pd.DataFrame:
        """指定交易日单根不复权日线（执行价）。"""
        syms = _normalize_symbols(symbols)
        if not syms:
            return pd.DataFrame()
        day = _as_date(trade_date)
        rel = DATASETS["kline_none"]["rel"]
        dates = _hub()._partition_dates(rel, day, day)
        if not dates:
            return pd.DataFrame()
        return _read_partition(rel, dates, list(KLINE_OHLCV), syms, order_by="symbol")

    @staticmethod
    def minute(
        symbol: str,
        start: date | None,
        end: date | None,
        freq: str = "min1",
    ) -> pd.DataFrame:
        """委托 ``QuantDBDataHub.fetch_minute_kline``。不直接读 parquet。"""
        sym = _file_symbol(symbol)
        if not sym:
            return pd.DataFrame()
        normalized = _MINUTE_FREQ.get(freq)
        if normalized is None:
            raise ValueError(f"不支持的分钟频率: {freq}")
        try:
            df = _hub().fetch_minute_kline(sym, start, end, freq=normalized)
        except Exception as exc:
            logger.warning("分钟线读取失败 symbol=%s freq=%s: %s", sym, freq, exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        df = _normalize_frame(df)
        if (
            start is None
            and end is None
            and not df.empty
            and "trade_date" in df.columns
        ):
            latest_day = df["trade_date"].dropna().max()
            if pd.notna(latest_day):
                df = df.loc[df["trade_date"].dt.date == latest_day.date()].copy()
        if df.empty or "trade_date" not in df.columns:
            return df
        return df.sort_values("trade_date").reset_index(drop=True)

    @staticmethod
    def factors(
        symbols: Sequence[str],
        day: date | datetime | str,
        names: Sequence[str],
        dataset: str = "features",
    ) -> pd.DataFrame:
        """按交易日读取因子。只读单分区，最多 20 列；缺列只丢掉该列。"""
        syms = _normalize_symbols(symbols)
        wanted = [name for name in dict.fromkeys(names) if name and _is_ident(name)]
        wanted = wanted[:FACTOR_LIMIT]
        if not syms or not wanted:
            return pd.DataFrame()
        spec = DATASETS.get(dataset)
        if spec is None or spec["layout"] != "partition":
            raise KeyError(f"未知因子数据集: {dataset}")
        rel = spec["rel"]
        norm = _normalize_day(day)
        if norm == "latest":
            dt = _hub().latest_partition_date(rel)
        else:
            dt = norm
        if not dt:
            return pd.DataFrame()
        existing = _hub()._partition_dates(rel, _parse_day(dt), _parse_day(dt))
        if not existing:
            return pd.DataFrame()
        return _read_partition(
            rel, existing, ["symbol", *wanted], syms, order_by="symbol"
        )

    @staticmethod
    def financial(
        symbol: str,
        stmt: str = "income",
        end: date | datetime | str | None = None,
    ) -> pd.DataFrame:
        """财务报表 PIT：只保留 ``m_anntime <= end``。不用 ``m_timetag``。"""
        if not _STMT_RE.fullmatch(stmt or ""):
            return pd.DataFrame()
        df = _read_symbol_file(f"3_financial_data/{stmt}", symbol)
        if df.empty:
            return df
        if "Symbol" in df.columns and "symbol" not in df.columns:
            df = df.rename(columns={"Symbol": "symbol"})
        if end is None:
            return df.reset_index(drop=True)
        if "m_anntime" not in df.columns:
            return pd.DataFrame()
        cutoff = _as_date(end)
        announced = _parse_timestamp_series(df["m_anntime"])
        df = df.loc[announced.dt.date <= cutoff].copy()
        if df.empty:
            return pd.DataFrame()
        df["_pit_order"] = announced.loc[df.index]
        return (
            df.sort_values("_pit_order")
            .drop(columns=["_pit_order"])
            .reset_index(drop=True)
        )

    @staticmethod
    def dividend(symbol: str) -> pd.DataFrame:
        """只收 ``type==1``，per-10 口径除以 10。``type==15`` 永不入账。"""
        df = _read_symbol_file(DATASETS["dividend"]["rel"], symbol)
        if df.empty or "type" not in df.columns:
            return pd.DataFrame()
        df = df.loc[pd.to_numeric(df["type"], errors="coerce").fillna(-1).eq(1)].copy()
        if df.empty:
            return pd.DataFrame()
        for col in ("interest", "stockBonus", "allotment"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce") / 10.0
        return _normalize_frame(df)

    @staticmethod
    def dividend_rows(symbol: str) -> pd.DataFrame:
        """Read and validate the raw per-symbol dividend source for trusted runtimes.

        Unlike :meth:`dividend`, this preserves every source ``type`` and the
        source's per-10-share units. An absent file, unreadable parquet, missing
        required field, or invalid event date is an error instead of an empty
        frame, so callers can distinguish complete no-event data from missing
        coverage. The returned date column is normalized to ``trade_date``.
        """
        normalized_symbol = StockCodeUtil.to_suffix(symbol)
        path = _symbol_file(DATASETS["dividend"]["rel"], normalized_symbol)
        if path is None:
            raise ValueError(
                f"QuantDB dividend coverage is unavailable for {normalized_symbol}"
            )
        try:
            frame = pd.read_parquet(path)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"QuantDB dividend source is unreadable for {normalized_symbol}"
            ) from exc

        required = {
            "time",
            "type",
            "interest",
            "stockBonus",
            "allotment",
            "allotPrice",
        }
        missing = required - set(frame.columns)
        if missing:
            raise ValueError(
                f"QuantDB dividend source has unsupported fields for "
                f"{normalized_symbol}: {', '.join(sorted(missing))}"
            )
        if frame.empty:
            return pd.DataFrame(
                columns=[
                    "symbol",
                    "trade_date",
                    "type",
                    "interest",
                    "stockBonus",
                    "allotment",
                    "allotPrice",
                ]
            )

        frame = frame.copy()
        frame["trade_date"] = _parse_timestamp_series(frame["time"])
        if frame["trade_date"].isna().any():
            raise ValueError(
                f"QuantDB dividend source has invalid event dates for {normalized_symbol}"
            )
        if "Symbol" in frame.columns and "symbol" not in frame.columns:
            frame = frame.rename(columns={"Symbol": "symbol"})
        if "symbol" in frame.columns:
            frame["symbol"] = frame["symbol"].astype(str).map(StockCodeUtil.to_suffix)
            if not frame["symbol"].eq(normalized_symbol).all():
                raise ValueError(
                    f"QuantDB dividend source symbol mismatch for {normalized_symbol}"
                )
        else:
            frame["symbol"] = normalized_symbol
        return frame.sort_values(["trade_date", "type"]).reset_index(drop=True)

    @staticmethod
    def capital(symbol: str) -> pd.DataFrame:
        df = _read_symbol_file(DATASETS["capital"]["rel"], symbol)
        return _normalize_frame(df)

    @staticmethod
    def universe(pool: str = "csi300") -> pd.DataFrame:
        try:
            frame = _hub().fetch_universe_stocks(pool)
        except Exception as exc:
            logger.warning("股票池读取失败 %s: %s", pool, exc)
            return pd.DataFrame()
        if frame is None or frame.empty:
            return pd.DataFrame()
        return frame

    @staticmethod
    def calendar(start: date | None = None, end: date | None = None) -> pd.DataFrame:
        try:
            frame = _hub().fetch_calendar(start, end)
        except Exception as exc:
            logger.warning("日历读取失败: %s", exc)
            return pd.DataFrame()
        if frame is None:
            return pd.DataFrame()
        return frame

    @staticmethod
    def trading_days(
        start: str | date | datetime, end: str | date | datetime
    ) -> list[date]:
        """QuantDB 交易日。在线口径仍以 ``TradingCalendarService`` 为准。"""
        start_day, end_day = _parse_day(start), _parse_day(end)
        if start_day > end_day:
            raise ValueError("start 必须 <= end")
        df = QDB.calendar(start_day, end_day)
        if df.empty:
            return []
        date_col = next(
            (
                col
                for col in ("trade_date", "date", "time", "cal_date", "TradingDate")
                if col in df.columns
            ),
            None,
        )
        if date_col is None:
            return []
        flag_col = next(
            (col for col in ("IsTradingDay", "is_trading_day") if col in df.columns),
            None,
        )
        if flag_col is not None:
            keep = pd.to_numeric(df[flag_col], errors="coerce").fillna(0).ne(0)
            df = df.loc[keep]
        if df.empty:
            return []
        parsed = _parse_timestamp_series(df[date_col]).dropna()
        days = sorted({item.date() for item in parsed})
        return [item for item in days if start_day <= item <= end_day]

    @staticmethod
    def sector(sector_name: str | None = None) -> pd.DataFrame:
        try:
            frame = _hub().fetch_sector_members(sector_name)
        except Exception as exc:
            logger.warning("板块读取失败: %s", exc)
            return pd.DataFrame()
        if frame is None:
            return pd.DataFrame()
        return frame
