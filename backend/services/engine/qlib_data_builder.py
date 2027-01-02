"""
Qlib 数据构建器 — 从各市场 parquet 生成 Qlib 格式缓存。

Qlib binary 格式要求：
- calendars/day.txt: 每行一个日期 YYYY-MM-DD
- instruments/all.txt: tab 分隔 symbol\\tstart_date\\tend_date
- features/{symbol}/{field}.day.bin: 4-byte float32 start_idx + N*4-byte float32 values

各市场 parquet 是 single source of truth，Qlib 缓存是派生产物，可随时重建。
支持 CN / US / HK / CRYPTO / FUTURES 五市场，通过 Hub 注入实现通用化。
"""

from __future__ import annotations

import logging
import struct
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
from backend.shared.qlib_multiplicative_factor import (
    EventBook,
    board_limit,
    build_multiplicative_factor,
    covered_dates,
    unexplained_ex_dates,
)
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.stock_pool.constants import MARKET_CN, POOL_TYPE_SYSTEM_ETF

logger = logging.getLogger(__name__)

# Qlib 期望的字段列表（A 股额外补 change，CnExchange 靠它判定涨跌停）
QLIB_FIELDS = ["open", "high", "low", "close", "volume", "amount", "factor"]

# QuantDB parquet 列名 -> Qlib 字段名映射
_KLINE_COL_MAP = {
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "volume": "volume",
    "amount": "amount",
}

# 各市场的 Qlib symbol 前缀规则。
# A 股是 Qlib 原生格式 sh600036（exchange+code）；其他市场用 {market}_ 前缀
# + 原始 symbol（保留大小写与点号），反向剥离前缀即可无损还原。
_MARKET_QLIB_PREFIX: dict[str, str] = {
    "CN": "",  # 特殊：A 股用原生 exchange 前缀（sh600036），不走统一前缀
    "US": "us_",
    "HK": "hk_",
    "CRYPTO": "bc_",
    "FUTURES": "fut_",
}

INDEX_DAILY_REL = "1_kline_data/index_daily"
# ETF 日线数据集（不并入 daily_* 分区，需单独建 features）
ETF_KLINE_REL = "4_bond_etf/etf_kline"

_MARKET_HUB_FACTORY = {}


def _register_market_hub(market: str, builder_cls: type):
    """注册市场对应的 Hub 工厂（避免循环 import）。"""
    _MARKET_HUB_FACTORY[market.upper()] = builder_cls


class QlibDataBuilder:
    """从各市场 parquet 构建 Qlib binary 缓存。

    用法：
        builder = QlibDataBuilder(hub, qlib_dir="data/quantdb/.qlib_cache/cn_data")
        builder.build_all()
    """

    def __init__(
        self,
        hub: QuantDBDataHub,
        qlib_dir: str | Path,
        market: str = "CN",
    ) -> None:
        self._hub = hub
        self._qlib_dir = Path(qlib_dir)
        self._market = market.upper()
        self._qlib_prefix = _MARKET_QLIB_PREFIX.get(self._market, "")
        self._events: EventBook | None = None  # 除权事件表（仅 CN 需要）

    @classmethod
    def for_market(
        cls,
        market: str,
        data_dir: str | Path | None = None,
        qlib_dir: str | Path | None = None,
    ) -> QlibDataBuilder:
        """根据市场创建对应数据中枢的构建器。

        market: CN / US / HK / CRYPTO / FUTURES
        data_dir: 数据目录（默认按市场解析）
        qlib_dir: Qlib 输出目录（默认 {data_dir}/.qlib_cache/{market}_data）
        """
        from backend.services.engine.data_platform import quantus_hub, quanthk_hub, quantbc_hub, quantfutures_hub

        market_upper = market.upper()
        if market_upper == "CN":
            if data_dir is None:
                data_dir = _resolve_cn_data_dir()
            hub = QuantDBDataHub(data_dir)
            default_qlib = Path("/data/qlib/cn_data")
        elif market_upper == "US":
            if data_dir is None:
                data_dir = quantus_hub._resolve_quantus_data_dir()
            hub = quantus_hub.QuantUSDataHub(data_dir)
            default_qlib = Path("/data/qlib/us_data")
        elif market_upper == "HK":
            if data_dir is None:
                data_dir = quanthk_hub._resolve_quanthk_data_dir()
            hub = quanthk_hub.QuantHKDataHub(data_dir)
            default_qlib = Path("/data/qlib/hk_data")
        elif market_upper == "CRYPTO":
            if data_dir is None:
                data_dir = quantbc_hub._resolve_quantbc_data_dir()
            hub = quantbc_hub.QuantBCDataHub(data_dir)
            default_qlib = Path("/data/qlib/bc_data")
        elif market_upper == "FUTURES":
            if data_dir is None:
                data_dir = quantfutures_hub._resolve_quantfutures_data_dir()
            hub = quantfutures_hub.QuantFuturesDataHub(data_dir)
            default_qlib = Path("/data/qlib/futures_data")
        else:
            raise ValueError(f"未知市场: {market_upper}")

        return cls(hub, qlib_dir or default_qlib, market=market_upper)

    @property
    def qlib_dir(self) -> Path:
        return self._qlib_dir

    @property
    def hub(self) -> QuantDBDataHub:
        return self._hub

    def build_all(
        self,
        *,
        incremental: bool = True,
        symbols: list[str] | None = None,
        progress_cb=None,
    ) -> dict:
        """构建全部 Qlib 数据。

        Args:
            progress_cb: 可选 `progress_cb(progress:int)`（0-100），按阶段与特征批次回调，
                         供上层展示进度与维持任务心跳。回调异常被吞掉，不影响构建。

        Returns:
            {"calendar": int, "instruments": int, "features": int, "skipped": int}
        """
        def _notify(p: int) -> None:
            if callable(progress_cb):
                try:
                    progress_cb(max(0, min(100, p)))
                except Exception:  # noqa: BLE001 - 进度回调非关键路径
                    pass

        if not self._hub.available:
            raise RuntimeError(f"数据目录不可用: {self._hub.data_dir}")

        result: dict = {}

        # 1. 构建交易日历
        _notify(2)
        result["calendar"] = self.build_calendar()

        # 2. 构建标的列表
        _notify(5)
        result["instruments"] = self.build_instruments()

        # 3. 构建特征 binary
        _notify(8)
        feat_result = self.build_features(
            symbols=symbols, incremental=incremental, progress_cb=progress_cb
        )
        result["features"] = feat_result["updated"]
        result["skipped"] = feat_result["skipped"]
        _notify(95)

        logger.info(
            "QlibDataBuilder[%s] 完成: calendar=%d, instruments=%d, features=%d, skipped=%d",
            self._market, result["calendar"], result["instruments"],
            result["features"], result["skipped"],
        )
        return result

    # ------------------------------------------------------------------
    # 日历与标的（通用化：优先 hub 专用方法，缺失则从 parquet 推导）
    # ------------------------------------------------------------------
    def build_calendar(self) -> int:
        """从交易日历或 parquet 日期列生成 calendars/day.txt。"""
        cal_dir = self._qlib_dir / "calendars"
        cal_dir.mkdir(parents=True, exist_ok=True)
        cal_file = cal_dir / "day.txt"

        df = self._hub.fetch_calendar()
        dates = self._extract_dates(df) if not df.empty else None

        # 上游日历发布可能滞后于行情分区（如 QuantDB trading_calendar 落后 daily_forward 1-2 天）。
        # 取日历与行情日期的并集，保证日历覆盖最新行情，避免回测区间截断。
        parquet_dates = self._dates_from_recent_parquet()
        if dates and parquet_dates:
            merged = set(dates) | set(parquet_dates)
            if merged != set(dates):
                logger.info(
                    "Qlib[%s] 日历补齐行情日期: %d -> %d",
                    self._market, len(dates), len(merged),
                )
            dates = sorted(merged)
        elif not dates:
            # hub 日历缺失时（US/HK/BC/FUTURES 首次构建），全量行情推导
            dates = self._dates_from_parquet()

        if not dates:
            logger.warning("%s 交易日历为空", self._market)
            return 0

        # 上游交易日历是交易所按全年预先发布的（如 SSE 年初即发布到 12-31），
        # 其中晚于最新行情分区的未来交易日没有任何数据可写。若不裁剪，
        # day.txt 末日期会超出真实覆盖（回测/推理/管理台都会误判“数据已有到该日”）。
        cap = self._data_coverage_end()
        if cap:
            kept = [d for d in dates if d <= cap]
            if kept and len(kept) != len(dates):
                logger.info(
                    "Qlib[%s] 日历裁剪未来交易日至行情覆盖 %s: %d -> %d",
                    self._market, cap, len(dates), len(kept),
                )
                dates = kept

        with open(cal_file, "w") as f:
            f.write("\n".join(dates) + "\n")

        logger.info("Qlib[%s] calendar: %d trading days -> %s", self._market, len(dates), cal_file)
        return len(dates)

    def _data_coverage_end(self) -> str | None:
        """已有行情的最大日期（YYYY-MM-DD），取股票与 ETF 日线分区的较晚者。

        分区目录名 dt=YYYYMMDD 即上游真实同步到的交易日；目录不可用时返回
        None（不裁剪，保持旧行为，如首次构建前行情尚未落地）。
        """
        latest: str | None = None
        for rel in ("1_kline_data/daily_forward", ETF_KLINE_REL):
            d = self._hub.data_dir / rel
            if not d.is_dir():
                continue
            parts = [p.name[len("dt="):] for p in d.glob("dt=*") if len(p.name) == len("dt=YYYYMMDD")]
            if parts:
                latest = max(parts) if latest is None else max(latest, max(parts))
        if not latest:
            return None
        try:
            return f"{latest[:4]}-{latest[4:6]}-{latest[6:]}"
        except Exception:  # noqa: BLE001 - 目录名异常则放弃裁剪
            return None

    def _extract_dates(self, df: pd.DataFrame) -> list[str] | None:
        """从 hub fetch_calendar 返回的 DataFrame 提取日期列表。"""
        date_col = None
        for col in ("trade_date", "date", "time", "cal_date", "TradingDate", "trading_date"):
            if col in df.columns:
                date_col = col
                break
        if date_col is None:
            return None
        dates = pd.to_datetime(df[date_col]).dt.strftime("%Y-%m-%d").unique()
        return sorted(dates.tolist()) if len(dates) else None

    def _dates_from_recent_parquet(self, recent_days: int = 14) -> list[str]:
        """从 daily_forward 最近分区推导交易日（只扫最新分区，避免全表扫描）。"""
        fwd = self._hub.data_dir / "1_kline_data" / "daily_forward"
        if not fwd.is_dir():
            return []
        import duckdb

        partitions = sorted(p.name for p in fwd.glob("dt=*"))[-recent_days:]
        if not partitions:
            return []
        files = ",".join(f"'{fwd / p / 'data.parquet'}'" for p in partitions)
        try:
            con = duckdb.connect(config={"memory_limit": "4GB", "threads": "2"})
            try:
                df = con.execute(
                    f"SELECT DISTINCT CAST(time AS DATE) d FROM read_parquet([{files}])"
                ).fetchdf()
            finally:
                con.close()
            if df.empty:
                return []
            return sorted(df["d"].astype(str).tolist())
        except Exception as exc:  # noqa: BLE001
            logger.warning("从最近分区推导日历失败: %s", exc)
            return []

    def _dates_from_parquet(self) -> list[str]:
        """从 daily_forward 分区的 time 列推导全部交易日。"""
        fwd = self._hub.data_dir / "1_kline_data" / "daily_forward"
        if not fwd.is_dir():
            return []
        import duckdb

        try:
            con = duckdb.connect(config={"memory_limit": "4GB", "threads": "2"})
            try:
                df = con.execute(
                    f"SELECT DISTINCT CAST(time AS DATE) d FROM read_parquet('{fwd / 'dt=*' / 'data.parquet'}', hive_partitioning=1)"
                ).fetchdf()
            finally:
                con.close()
            if df.empty:
                return []
            return sorted(df["d"].astype(str).tolist())
        except Exception as exc:  # noqa: BLE001
            logger.warning("从 parquet 推导日历失败: %s", exc)
            return []

    def build_instruments(self) -> int:
        """从标的列表或 parquet symbol 列生成 instruments/all.txt。"""
        inst_dir = self._qlib_dir / "instruments"
        inst_dir.mkdir(parents=True, exist_ok=True)
        inst_file = inst_dir / "all.txt"

        raw_symbols = self._collect_raw_symbols()

        cal_dates = self._load_calendar()
        if not cal_dates:
            logger.warning("请先构建日历 (build_calendar)")
            return 0

        start_date = cal_dates[0]
        end_date = cal_dates[-1]

        spans = {sym: (start_date, end_date) for sym in raw_symbols if sym}
        if self._market == "CN":
            index_daily = self._read_index_daily(cal_dates)
            if not index_daily.empty:
                index_spans = index_daily.groupby("symbol")["d"].agg(["min", "max"])
                for symbol, first, last in index_spans.itertuples():
                    spans[StockCodeUtil.to_qlib(symbol)] = (first, last)

        with open(inst_file, "w") as f:
            for sym, (first, last) in sorted(spans.items()):
                f.write(f"{sym}\t{first}\t{last}\n")

        logger.info("Qlib[%s] instruments: %d symbols -> %s", self._market, len(spans), inst_file)

        # 各市场股票池成分文件（P2：仅 A 股有内置指数池，其他市场跳过；
        # ETF 池（system_etf）走同一套产物，Qlib 侧同样按 instruments/<pool>.txt 读）
        if self._market == "CN":
            from backend.shared.stock_pool.builtins import BUILTIN_POOLS, cn_index_symbols

            known_set = set(spans)
            has_etf_pool = any(p.pool_type == POOL_TYPE_SYSTEM_ETF for p in BUILTIN_POOLS)
            if cn_index_symbols() or has_etf_pool:
                self._build_universe_instruments(
                    inst_dir, start_date, end_date, known_set, cal_dates=cal_dates
                )
            # 两融标的池（宽松口径：出现在 2_base_sector/margin_trading 即纳入，按交易日连续区间写入）
            self._build_margin_instruments(inst_dir, cal_dates, known_set)
        return len(spans)

    def _collect_raw_symbols(self) -> set[str]:
        """收集原生 symbol 列表：优先 hub.fetch_stock_list，其次从行情 parquet 全量推导。"""
        symbols: set[str] = set()

        # 1) 优先基础股票列表（如 2_base_sector/instrument_detail），记录是否取到真正的股票
        stock_list_loaded = False
        try:
            df = self._hub.fetch_stock_list()
            if df is not None and not df.empty:
                symbol_col = None
                for col in ("Symbol", "symbol", "instrument"):
                    if col in df.columns:
                        symbol_col = col
                        break
                if symbol_col:
                    for sym in df[symbol_col].dropna().unique():
                        qs = self._to_qlib_symbol(str(sym))
                        if qs:
                            symbols.add(qs)
                    stock_list_loaded = len(symbols) > 0
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s fetch_stock_list 失败，改从行情 parquet 推导: %s", self._market, exc)

        # 2) 基础列表缺失/为空时，从 daily_forward 行情分区全量推导（依赖 K 线，不受基础表缺失影响）
        if not stock_list_loaded:
            fwd = self._hub.data_dir / "1_kline_data" / "daily_forward"
            if fwd.is_dir():
                import duckdb

                try:
                    con = duckdb.connect(config={"memory_limit": "4GB", "threads": "2"})
                    try:
                        df = con.execute(
                            f"SELECT DISTINCT symbol FROM read_parquet('{fwd / 'dt=*' / 'data.parquet'}', hive_partitioning=1)"
                        ).fetchdf()
                    finally:
                        con.close()
                    for sym in df["symbol"].dropna().unique():
                        qs = self._to_qlib_symbol(str(sym))
                        if qs:
                            symbols.add(qs)
                    logger.info(
                        "%s 基础股票列表缺失，已从行情 parquet 推导 %d 个标的",
                        self._market, len(symbols),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("从 parquet 推导标的失败: %s", exc)

        # ETF 只纳入有实际日线的标的。
        if self._market == "CN":
            symbols.update(self._etf_qlib_symbols())

        return symbols

    def _etf_qlib_symbols(self) -> list[str]:
        """etf_kline 中出现过的 ETF（qlib 小写格式），按实例缓存。"""
        cached = getattr(self, "_etf_symbol_cache", None)
        if cached is not None:
            return cached
        out: list[str] = []
        root = self._hub.data_dir / ETF_KLINE_REL
        if root.is_dir() and any(root.glob("dt=*")):
            import duckdb

            try:
                con = duckdb.connect(config={"memory_limit": "4GB", "threads": "2"})
                try:
                    df = con.execute(
                        f"SELECT DISTINCT symbol FROM read_parquet('{root / 'dt=*' / '*.parquet'}', hive_partitioning=1)"
                    ).fetchdf()
                finally:
                    con.close()
                out = sorted(
                    {
                        self._to_qlib_symbol(str(s))
                        for s in df["symbol"].dropna().unique()
                        if str(s).strip()
                    }
                )
                logger.info("Qlib[CN] etf_kline 标的: %d 只", len(out))
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取 etf_kline 标的失败: %s", exc)
        self._etf_symbol_cache = out
        return out

    @staticmethod
    def _normalize_enddt_to_iso(series: pd.Series) -> pd.Series:
        """把 Enddt（20261225 / '20261225' / '2026-12-25' / Timestamp）统一为 YYYY-MM-DD。"""
        if pd.api.types.is_datetime64_any_dtype(series):
            return series.dt.strftime("%Y-%m-%d")
        s = series.astype(str).str.strip()
        # 8 位纯数字（如 20261225）或带时间前缀
        digits8 = s.str.fullmatch(r"\d{8}")
        if digits8.all():
            return s.str.slice(0, 4) + "-" + s.str.slice(4, 6) + "-" + s.str.slice(6, 8)
        return pd.to_datetime(s, errors="coerce").dt.strftime("%Y-%m-%d")

    def _build_pit_index_lines(
        self,
        index_symbol: str,
        cal_dates: list[str],
        known: set[str],
    ) -> tuple[list[str], int, str | None, str | None]:
        """从 V1 `index_weights/{index_symbol}.parquet` 构建 PIT 多段区间。

        返回 (lines, symbol_count, min_dt, max_dt)。无历史日期列或文件缺失时返回空列表。
        若交易日历最新日晚于 `max(Enddt)`，仅将最后一期在榜成分顺延至日历末尾，
        不向 `min(Enddt)` 之前回填（如科创50始于 2020-07-31）。
        """
        import pyarrow.parquet as pq

        parquet_path = self._hub.data_dir / "2_base_sector" / "index_weights" / f"{index_symbol}.parquet"
        if not parquet_path.is_file():
            return [], 0, None, None

        names = pq.read_schema(parquet_path).names
        date_col = next(
            (c for c in ("Enddt", "enddt", "trade_date", "date", "dt") if c in names),
            None,
        )
        sym_col = next(
            (c for c in ("Symbol", "symbol", "wind_code", "ConstituentCode") if c in names),
            None,
        )
        if not date_col or not sym_col:
            return [], 0, None, None

        df = pd.read_parquet(parquet_path, columns=[sym_col, date_col])
        if df.empty:
            return [], 0, None, None

        df = df.dropna(subset=[sym_col, date_col]).copy()
        if df.empty:
            return [], 0, None, None

        df["_dt"] = self._normalize_enddt_to_iso(df[date_col])
        df = df.dropna(subset=["_dt"])
        if df.empty:
            return [], 0, None, None

        # 先映射 symbol -> qlib 格式（按 unique 值映射以降低 266 万行开销）
        sym_map = {
            raw: qs
            for raw in df[sym_col].unique()
            if (qs := self._to_qlib_symbol(str(raw))) and (not known or qs in known)
        }
        if not sym_map:
            return [], 0, None, None

        cal_index = {d: i for i, d in enumerate(cal_dates)}
        dt_map = {d: idx for d in df["_dt"].unique() if (idx := cal_index.get(d)) is not None}
        if not dt_map:
            return [], 0, None, None

        df["_qs"] = df[sym_col].map(sym_map)
        df["_idx"] = df["_dt"].map(dt_map)
        df = df.dropna(subset=["_qs", "_idx"])
        if df.empty:
            return [], 0, None, None

        df["_idx"] = df["_idx"].astype(int)
        max_snapshot_idx = int(df["_idx"].max())
        min_snapshot_idx = int(df["_idx"].min())
        cal_last_idx = len(cal_dates) - 1

        # 去重排序后按连续交易日下标聚合多段区间
        grouped = df[["_qs", "_idx"]].drop_duplicates().sort_values(["_qs", "_idx"])
        lines: list[str] = []
        sym_count = 0
        for qs, idxs_series in grouped.groupby("_qs", sort=True)["_idx"]:
            idxs = idxs_series.to_numpy()
            if len(idxs) == 0:
                continue
            sym_count += 1
            seg_start = int(idxs[0])
            seg_prev = seg_start
            for raw_cur in idxs[1:]:
                cur = int(raw_cur)
                if cur == seg_prev + 1:
                    seg_prev = cur
                else:
                    end_i = cal_last_idx if seg_prev == max_snapshot_idx else seg_prev
                    lines.append(f"{qs}\t{cal_dates[seg_start]}\t{cal_dates[end_i]}\n")
                    seg_start = cur
                    seg_prev = cur
            end_i = cal_last_idx if seg_prev == max_snapshot_idx else seg_prev
            lines.append(f"{qs}\t{cal_dates[seg_start]}\t{cal_dates[end_i]}\n")

        return lines, sym_count, cal_dates[min_snapshot_idx], cal_dates[cal_last_idx]

    def _build_universe_instruments(
        self,
        inst_dir: Path,
        start_date: str,
        end_date: str,
        known: set[str],
        cal_dates: list[str] | None = None,
    ) -> None:
        """为内置 A 股股票池（指数池 + ETF 池）生成 Qlib instruments 文件。

        P2：池目录直读 shared.stock_pool.builtins（唯一事实源），
        不再依赖 hub 上的 UNIVERSE_MAP 属性；只处理 CN 池，
        避免把 HK/US 池写进 A 股 qlib 缓存。

        指数池优先从 V1 `index_weights/{index}.parquet` 的历史 `Enddt`
        构建 PIT 多段 `(symbol, start_date, end_date)` 区间，消除历史回测前视偏差；
        无历史日期列或非指数池（all_a / etf_all）回退静态全段写入。
        """
        from backend.shared.stock_pool.builtins import BUILTIN_POOLS

        resolved_cal = cal_dates if cal_dates else self._load_calendar()
        pools = [
            p
            for p in BUILTIN_POOLS
            if p.market == MARKET_CN
            and (p.pool_type == POOL_TYPE_SYSTEM_ETF or not p.optional_source)
        ]
        for builtin in pools:
            universe = builtin.code
            try:
                out = inst_dir / f"{universe}.txt"
                tmp = inst_dir / f"{universe}.txt.tmp"
                if builtin.index_symbol and resolved_cal:
                    pit_lines, sym_count, min_dt, max_dt = self._build_pit_index_lines(
                        builtin.index_symbol, resolved_cal, known
                    )
                    if pit_lines:
                        with open(tmp, "w", encoding="utf-8") as f:
                            f.writelines(pit_lines)
                        tmp.replace(out)
                        logger.info(
                            "Qlib universe %s (PIT): %d symbols, %d intervals (%s..%s) -> %s",
                            universe,
                            sym_count,
                            len(pit_lines),
                            min_dt,
                            max_dt,
                            out,
                        )
                        continue

                df = self._hub.fetch_universe_stocks(universe)
                if df is None or df.empty or "symbol" not in df.columns:
                    logger.warning("股票池 %s 无成分数据，跳过", universe)
                    continue
                syms = set()
                for sym in df["symbol"].dropna().unique():
                    qs = self._to_qlib_symbol(str(sym))
                    # 只保留有行情数据的标的，否则 Qlib 读 features 时会报缺文件
                    if qs and qs in known:
                        syms.add(qs)
                if not syms:
                    logger.warning("股票池 %s 成分与行情数据无交集，跳过", universe)
                    continue
                with open(tmp, "w", encoding="utf-8") as f:
                    for s in sorted(syms):
                        f.write(f"{s}\t{start_date}\t{end_date}\n")
                tmp.replace(out)
                logger.info("Qlib universe %s: %d symbols -> %s", universe, len(syms), out)
            except Exception as e:
                logger.warning("生成股票池 %s 成分文件失败: %s", universe, e)

    def _build_margin_instruments(
        self, inst_dir: Path, cal_dates: list[str], known: set[str]
    ) -> int:
        """从 QuantDB `2_base_sector/margin_trading` 构建 `instruments/margin.txt`。

        采用宽松两融口径：只要某交易日出现在 margin_trading 分区中即视为当日两融标的。
        按交易日历将每只股票在榜日期聚合成连续的 `(symbol, start_date, end_date)` 多段区间，
        避免调出两融名单后的前视偏差；写入采用 tmp + replace 保证原子性。
        """
        margin_dir = self._hub.data_dir / "2_base_sector" / "margin_trading"
        if not margin_dir.is_dir():
            logger.info("未找到 %s，跳过 instruments/margin.txt 构建", margin_dir)
            return 0

        import duckdb

        cal_index = {d: i for i, d in enumerate(cal_dates)}
        glob_pat = str(margin_dir / "dt=*" / "data.parquet")
        try:
            con = duckdb.connect(config={"memory_limit": "4GB", "threads": "2"})
            try:
                rows = con.execute(
                    f"""
                    SELECT DISTINCT symbol, strftime(CAST(time AS DATE), '%Y-%m-%d') AS dt
                    FROM read_parquet('{glob_pat}', hive_partitioning=1)
                    WHERE symbol IS NOT NULL AND time IS NOT NULL
                    ORDER BY symbol, dt
                    """
                ).fetchall()
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 margin_trading 构建 margin.txt 失败: %s", exc)
            return 0

        if not rows:
            logger.warning("margin_trading 无有效记录，跳过 margin.txt 构建")
            return 0

        # 按 symbol 分组，转换为交易日历下标并合并连续区间（允许 1 天偶发缺数不切碎区间：gap <= 1）
        per_sym: dict[str, list[int]] = {}
        for raw_sym, dt_str in rows:
            idx = cal_index.get(dt_str)
            if idx is None:
                continue
            qs = self._to_qlib_symbol(str(raw_sym))
            if not qs or (known and qs not in known):
                continue
            per_sym.setdefault(qs, []).append(idx)

        lines: list[str] = []
        for qs in sorted(per_sym.keys()):
            idxs = sorted(set(per_sym[qs]))
            seg_start = idxs[0]
            seg_prev = idxs[0]
            for cur in idxs[1:]:
                if cur <= seg_prev + 1:
                    seg_prev = cur
                else:
                    lines.append(f"{qs}\t{cal_dates[seg_start]}\t{cal_dates[seg_prev]}\n")
                    seg_start = cur
                    seg_prev = cur
            lines.append(f"{qs}\t{cal_dates[seg_start]}\t{cal_dates[seg_prev]}\n")

        if not lines:
            logger.warning("margin_trading 与 Qlib 行情标的/交易日历无交集，跳过 margin.txt")
            return 0

        out = inst_dir / "margin.txt"
        tmp = inst_dir / "margin.txt.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines)
        tmp.replace(out)
        logger.info(
            "Qlib margin.txt 构建完成（宽松两融口径）: %d symbols, %d intervals -> %s",
            len(per_sym),
            len(lines),
            out,
        )
        return len(per_sym)

    # ------------------------------------------------------------------
    # 特征构建
    # ------------------------------------------------------------------
    def build_features(
        self,
        symbols: list[str] | None = None,
        *,
        incremental: bool = True,
        batch_size: int = 100,
        progress_cb=None,
    ) -> dict:
        """从 parquet 后复权 K 线生成 features/*.day.bin。

        CN 与非 CN 一律走批量构建（一次读入全市场再按标的分组写 bin），
        比逐标的串行快 1~2 个量级。`incremental` 参数保留以兼容调用方，
        批量构建是整库重写，天然与上游 FULL_REWRITE（分红复权）保持一致。
        """
        if symbols is None:
            symbols = self._get_all_symbols()

        if not symbols:
            return {"updated": 0, "skipped": 0}

        result = self.build_features_bulk(symbols=symbols, progress_cb=progress_cb)

        # 指数和 ETF 使用各自的行情分区。
        if self._market == "CN":
            result["updated"] += self.build_index_features()

            # ETF 同样不在 daily_* 分区，单独从 etf_kline 建 features
            if self._hub.data_dir.joinpath(ETF_KLINE_REL).is_dir():
                etf_subset = None
                if symbols is not None:
                    etf_all = set(self._etf_qlib_symbols())
                    etf_subset = [s for s in symbols if s in etf_all]
                if etf_subset != []:
                    try:
                        etf_res = self.build_etf_features(etf_subset)
                        result["updated"] += etf_res["updated"]
                        result["skipped"] += etf_res["skipped"]
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("构建 ETF features 失败: %s", exc)

        return result

    def build_etf_features(self, symbols: list[str] | None = None) -> dict:
        """从 ``4_bond_etf/etf_kline`` 分区写入 ETF 的 features/*.day.bin。

        ETF 日线不在 ``daily_*`` 分区内，复用与股票相同的字段集
        （open/high/low/close/volume/amount/factor/change）：

        - 价格写成 ``未复权价 × 后复权因子``，``$factor`` 即该因子，
          保证 ``$close / $factor == 原始终价``，与 A 股口径一致；
        - 因子来自 ``4_bond_etf/etf_adjust_factors``（兼容旧 ``3_financial_data/etf_adjust_factors``，逐标每日累计因子），
          缺文件/缺行时该标的按 1.0 处理（未复权）；
        - ``$change`` 用复权价计算，除息日分母自然换成参考价。
        """
        import duckdb

        root = self._hub.data_dir / ETF_KLINE_REL
        if not root.is_dir() or next(root.glob("dt=*"), None) is None:
            return {"updated": 0, "skipped": 0}

        cal_dates = self._load_calendar()
        if not cal_dates:
            logger.warning("请先构建日历 (build_calendar)")
            return {"updated": 0, "skipped": 0}
        cal_index = {d: i for i, d in enumerate(cal_dates)}

        glob_path = str(root / "dt=*" / "*.parquet")
        con = duckdb.connect(config={"memory_limit": "4GB", "threads": "2"})
        try:
            df = con.execute(
                f"""
                SELECT symbol, CAST(time AS DATE) AS d,
                       open, high, low, close, volume, amount
                FROM read_parquet('{glob_path}', hive_partitioning=1)
                WHERE close > 0
                ORDER BY symbol, d
                """
            ).fetchdf()

            # 后复权因子（逐标每日累计）：优先 4_bond_etf，兼容旧 3_financial_data；有则乘、无则 1.0
            adj_dir = self._hub.data_dir / "4_bond_etf" / "etf_adjust_factors"
            if not (adj_dir.is_dir() and next(adj_dir.glob("*.parquet"), None)):
                legacy_adj_dir = self._hub.data_dir / "3_financial_data" / "etf_adjust_factors"
                if legacy_adj_dir.is_dir() and next(legacy_adj_dir.glob("*.parquet"), None):
                    adj_dir = legacy_adj_dir
            adj = pd.DataFrame()
            if adj_dir.is_dir() and next(adj_dir.glob("*.parquet"), None):
                adj_glob = str(adj_dir / "*.parquet")
                adj = con.execute(
                    f"""
                    SELECT Symbol AS symbol, CAST(time AS DATE) AS d,
                           CAST(adj_factor AS DOUBLE) AS adj_factor
                    FROM read_parquet('{adj_glob}', union_by_name=true)
                    """
                ).fetchdf()
        finally:
            con.close()

        if df.empty:
            return {"updated": 0, "skipped": 0}

        if not adj.empty:
            df = df.merge(adj, on=["symbol", "d"], how="left")
            # 因子发布可能滞后一两天：按标的向前填充，避免除息日后突然跳回 1.0
            df = df.sort_values(["symbol", "d"])
            df["adj_factor"] = (
                df.groupby("symbol")["adj_factor"].ffill().fillna(1.0)
            )
        else:
            df["adj_factor"] = 1.0

        df["ci"] = df["d"].astype(str).map(cal_index)
        df = df[df["ci"].notna()]
        if df.empty:
            return {"updated": 0, "skipped": 0}
        df["ci"] = df["ci"].astype(np.int64)

        if symbols is not None:
            wanted = set(symbols)
            df = df[df["symbol"].map(self._to_qlib_symbol).isin(wanted)]
            if df.empty:
                return {"updated": 0, "skipped": 0}

        updated = skipped = 0
        factorized = 0
        for qdb_sym, group in df.groupby("symbol", sort=False):
            qlib_sym = self._to_qlib_symbol(qdb_sym)
            positions = group["ci"].values
            start_idx = int(positions.min())
            span = int(positions.max()) - start_idx + 1
            offsets = positions - start_idx

            feat_dir = self._qlib_dir / "features" / self._feat_dir_name(qlib_sym)
            feat_dir.mkdir(parents=True, exist_ok=True)
            try:
                f_mult = np.asarray(group["adj_factor"].values, dtype=np.float64)
                aligned: dict[str, np.ndarray] = {}
                for field in ("open", "high", "low", "close"):
                    raw = np.asarray(group[field].values, dtype=np.float64)
                    arr = np.full(span, np.nan, dtype=np.float32)
                    arr[offsets] = np.where(np.isfinite(raw) & (raw > 0), raw * f_mult, np.nan)
                    aligned[field] = arr
                for field in ("volume", "amount"):
                    arr = np.full(span, np.nan, dtype=np.float32)
                    arr[offsets] = np.asarray(group[field].values, dtype=np.float32)
                    aligned[field] = arr
                f_aligned = np.full(span, 1.0, dtype=np.float32)
                f_aligned[offsets] = f_mult.astype(np.float32)
                aligned["factor"] = f_aligned
                for field, arr in aligned.items():
                    self._write_bin_file(feat_dir / f"{field}.day.bin", start_idx, arr)

                close_arr = aligned["close"]
                chg = np.full(span, np.nan, dtype=np.float32)
                with np.errstate(invalid="ignore", divide="ignore"):
                    chg[1:] = close_arr[1:] / close_arr[:-1] - 1.0
                self._write_bin_file(feat_dir / "change.day.bin", start_idx, chg)
                updated += 1
                if float(f_mult.max()) != 1.0:
                    factorized += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("构建 ETF %s features 失败: %s", qlib_sym, exc)
                skipped += 1

        logger.info(
            "Qlib[CN] ETF features: updated=%d, skipped=%d, 带复权因子=%d",
            updated, skipped, factorized,
        )
        return {"updated": updated, "skipped": skipped}

    def _factor_book(self) -> EventBook:
        if self._events is None:
            self._events = EventBook()
        return self._events

    def _multiplicative_factor(
        self, qlib_sym: str, dates, raw_close, hfq_close
    ) -> np.ndarray | None:
        """A 股的 ``$factor`` 必须是阶梯型乘法因子：qlib 拿它换算真实股数
        （``real_shares = adjusted_amount * factor``）。上游的
        ``hfq_close/unadjusted_close`` 是加法口径、逐日漂移，会让整仓卖出的
        股数偏离买入股数（实测买 3300 卖 3305）。

        返回 None 表示不采信乘法因子（事件表缺失 / 可用行太少 / 事件表漏行），
        调用方回退到上游比值：与离线重建工具对这些标的「拒写、保持原样」的
        口径一致，总比写进一个缺阶跃的因子、把复权价砸出一个假跳空要好。
        """
        events = self._factor_book().for_symbol(qlib_sym)
        if events is None or events.empty:
            return None
        idx = pd.DatetimeIndex(pd.to_datetime(np.asarray(dates)))
        if bool(idx.has_duplicates):
            logger.warning("Qlib[%s] %s 日期重复，跳过乘法因子", self._market, qlib_sym)
            return None
        raw = pd.Series(np.asarray(raw_close, dtype=np.float64), index=idx)
        raw = raw.where(np.isfinite(raw) & (raw > 0)).ffill()
        if int(raw.notna().sum()) < 30:
            return None
        limit = board_limit(qlib_sym)
        f, _applied, problems, _notes, steps = build_multiplicative_factor(
            raw, events, limit
        )
        # 反向闸门：裸价跌穿涨停、后复权价却明显抗跌的日子，事件表里查无此日。
        # 说明除权日期错位或漏行，此时整标的不改写（与离线工具拒写一致）。
        hfq = pd.Series(np.asarray(hfq_close, dtype=np.float64), index=idx)
        hfq = hfq.where(np.isfinite(hfq) & (hfq > 0)).ffill()
        missing = unexplained_ex_dates(raw, hfq, covered_dates(events, steps), limit)
        if missing:
            logger.warning(
                "Qlib[%s] %s 事件表缺行(%d)，$factor 保持上游口径: %s",
                self._market,
                qlib_sym,
                len(missing),
                "; ".join(missing[:2]),
            )
            return None
        for msg in problems[:5]:
            logger.warning("Qlib[%s] %s 除权事件异常: %s", self._market, qlib_sym, msg)
        return f.to_numpy(dtype=np.float64)

    def build_features_bulk(
        self,
        symbols: list[str] | None = None,
        progress_cb=None,
    ) -> dict:
        """一次扫描全市场 parquet，按标的分组写 bin。

        - CN: ``close_bin = 未复权价 x 乘法因子``，因子由 dividend_factors 除权
          事件累乘 ``PROD(p0/ref)`` 得到（阶梯型、单调不降）。daily_backward 只
          提供 volume/amount 与事件表缺失时的回退因子。
        - 非 CN（US/HK/CRYPTO/FUTURES）: 只有 daily_forward，factor 恒为 1.0。

        整体读入再 groupby，避免逐标的全库扫描导致 OOM / 数小时耗时。

        symbols: 可选子集（qlib 格式）；None 则覆盖 parquet 中全部标的。
        """
        import duckdb

        cal_dates = self._load_calendar()
        if not cal_dates:
            logger.warning("请先构建日历 (build_calendar)")
            return {"updated": 0, "skipped": 0}
        cal_index = {d: i for i, d in enumerate(cal_dates)}

        is_cn = self._market == "CN"
        kline_sub = "daily_backward" if is_cn else "daily_forward"
        kline_glob = str(self._hub.data_dir / f"1_kline_data/{kline_sub}/dt=*/data.parquet")

        con = duckdb.connect(config={"memory_limit": "8GB", "threads": "4"})
        try:
            if is_cn:
                # 未复权价单独取回：close_bin 要写成 raw x 乘法因子，不能再拿 hfq 当价格
                unadj_glob = str(self._hub.data_dir / "1_kline_data/daily_unadjusted/dt=*/data.parquet")
                df = con.execute(
                    f"""
                    SELECT k.symbol,
                           CAST(k.time AS DATE) AS d,
                           k.open, k.high, k.low, k.close, k.volume, k.amount,
                           u.open AS raw_open, u.high AS raw_high, u.low AS raw_low,
                           u.close AS raw_close,
                           k.close / NULLIF(u.close, 0.0) AS factor
                    FROM read_parquet('{kline_glob}', hive_partitioning=1) k
                    LEFT JOIN read_parquet('{unadj_glob}', hive_partitioning=1) u
                      ON u.symbol = k.symbol AND CAST(u.time AS DATE) = CAST(k.time AS DATE)
                    WHERE k.close > 0 AND u.close > 0
                    ORDER BY k.symbol, d
                    """
                ).fetchdf()
            else:
                df = con.execute(
                    f"""
                    SELECT symbol, CAST(time AS DATE) d,
                           open, high, low, close, volume, amount
                    FROM read_parquet('{kline_glob}', hive_partitioning=1)
                    ORDER BY symbol, d
                    """
                ).fetchdf()
                if not df.empty:
                    df["factor"] = np.ones(len(df), dtype=np.float64)
        finally:
            con.close()

        if df.empty:
            return {"updated": 0, "skipped": 0}

        df["ci"] = df["d"].astype(str).map(cal_index)
        df = df[df["ci"].notna()]
        df["ci"] = df["ci"].astype(np.int64)

        if symbols is not None:
            # all.txt 中的 symbol 已小写（_feat_dir_name 规则），而 parquet 原生
            # symbol 保留大小写，非 CN 市场过滤需两侧都小写比较
            if not is_cn:
                qlib_wanted = {s.lower() for s in symbols}
                df = df[df["symbol"].map(self._to_qlib_symbol).str.lower().isin(qlib_wanted)]
            else:
                qlib_wanted = set(symbols)
                df = df[df["symbol"].map(self._to_qlib_symbol).isin(qlib_wanted)]

        updated = skipped = 0
        factor_fallback = 0
        total_syms = int(df["symbol"].nunique()) if not df.empty else 0
        processed = 0
        for qdb_sym, group in df.groupby("symbol", sort=False):
            processed += 1
            # 特征阶段占据总耗时主体（8~95%）：按批次上报进度，让上层看到"在动"并续心跳
            if callable(progress_cb) and total_syms and (processed % 20 == 0 or processed == total_syms):
                try:
                    progress_cb(int(8 + 87 * processed / total_syms))
                except Exception:  # noqa: BLE001 - 进度回调非关键路径
                    pass
            qlib_sym = self._to_qlib_symbol(qdb_sym)
            positions = group["ci"].values
            start_idx = int(positions.min())
            span = int(positions.max()) - start_idx + 1
            offsets = positions - start_idx

            # qlib 的 FileFeatureStorage 强制 instrument.lower() 拼路径，
            # 目录必须小写否则读取静默为空
            feat_dir = self._qlib_dir / "features" / self._feat_dir_name(qlib_sym)
            feat_dir.mkdir(parents=True, exist_ok=True)

            try:
                cols = {
                    field: group[field].values
                    for field in ("open", "high", "low", "close", "volume", "amount")
                }
                factor = group["factor"].values if is_cn else np.ones(len(group))
                if is_cn:
                    f_mult = self._multiplicative_factor(
                        qlib_sym, group["d"].values, group["raw_close"].values,
                        group["close"].values,
                    )
                    if f_mult is not None:
                        # 价格序列整体换成 未复权价 x 乘法因子，保证 close/factor == raw
                        for field in ("open", "high", "low", "close"):
                            raw = group[f"raw_{field}"].values.astype(np.float64)
                            cols[field] = np.where(
                                np.isfinite(raw) & (raw > 0), raw * f_mult, np.nan
                            )
                        factor = f_mult
                    else:
                        factor_fallback += 1
                aligned: dict[str, np.ndarray] = {}
                for field, values in cols.items():
                    arr = np.full(span, np.nan, dtype=np.float32)
                    arr[offsets] = np.asarray(values, dtype=np.float32)
                    aligned[field] = arr
                f_aligned = np.full(span, 1.0, dtype=np.float32)
                f_aligned[offsets] = np.asarray(factor, dtype=np.float32)
                aligned["factor"] = f_aligned
                for field, arr in aligned.items():
                    self._write_bin_file(feat_dir / f"{field}.day.bin", start_idx, arr)
                if is_cn:
                    # $change = pct_change(close)：qlib Exchange 的 necessary field，
                    # 除权日分母自然换成参考价。涨跌停过滤已由
                    # CnExchange.check_stock_limit 按精确成交价判断，不再读这一列。
                    close_arr = aligned["close"]
                    chg = np.full(span, np.nan, dtype=np.float32)
                    with np.errstate(invalid="ignore", divide="ignore"):
                        chg[1:] = close_arr[1:] / close_arr[:-1] - 1.0
                    self._write_bin_file(feat_dir / "change.day.bin", start_idx, chg)
                updated += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("构建 %s features 失败: %s", qlib_sym, exc)
                skipped += 1

        if is_cn and factor_fallback:
            logger.warning(
                "Qlib[CN] %d 个标的查无除权事件表，$factor 回退为 hfq/raw 比值"
                "（该口径会逐日漂移）",
                factor_fallback,
            )
        logger.info("Qlib[%s] features (bulk): updated=%d, skipped=%d", self._market, updated, skipped)
        return {"updated": updated, "skipped": skipped}

    def _load_calendar(self) -> list[str]:
        """加载已构建的 Qlib 日历。"""
        cal_file = self._qlib_dir / "calendars" / "day.txt"
        if not cal_file.exists():
            return []
        with open(cal_file) as f:
            return [line.strip() for line in f if line.strip()]

    def _get_all_symbols(self) -> list[str]:
        """获取所有 Qlib 格式的 symbol。"""
        inst_file = self._qlib_dir / "instruments" / "all.txt"
        if not inst_file.exists():
            return []
        symbols = []
        with open(inst_file) as f:
            for line in f:
                parts = line.strip().split("\t")
                if parts:
                    symbols.append(parts[0])
        return symbols

    def _read_index_daily(self, cal_dates: list[str]) -> pd.DataFrame:
        import duckdb

        pattern = self._hub.data_dir / INDEX_DAILY_REL
        if not cal_dates or next(pattern.glob("dt=*/*.parquet"), None) is None:
            return pd.DataFrame()

        with duckdb.connect(config={"threads": "2"}) as con:
            frame = con.execute(
                """
                SELECT symbol, CAST(CAST(time AS DATE) AS VARCHAR) AS d,
                       open, high, low, close, volume, amount
                FROM read_parquet(?, hive_partitioning=true, union_by_name=true)
                WHERE symbol IS NOT NULL AND close IS NOT NULL
                """,
                [str(pattern / "dt=*" / "*.parquet")],
            ).fetchdf()
        frame = frame[frame["d"].isin(cal_dates)]
        if frame.duplicated(["symbol", "d"]).any():
            raise ValueError("QuantDB index_daily has duplicate symbol and trading dates")
        return frame

    def build_index_features(self) -> int:
        """将 QuantDB 指数日线按 Qlib 交易日历写入二进制文件，保留缺失日期。"""
        if self._market != "CN":
            return 0
        cal_dates = self._load_calendar()
        frame = self._read_index_daily(cal_dates)
        if frame.empty:
            return 0

        cal_index = {day: pos for pos, day in enumerate(cal_dates)}
        for symbol, group in frame.groupby("symbol"):
            feat_dir = self._qlib_dir / "features" / StockCodeUtil.to_qlib(symbol)
            feat_dir.mkdir(parents=True, exist_ok=True)
            positions = group["d"].map(cal_index).to_numpy()
            start = int(positions.min())
            span = int(positions.max()) - start + 1
            offsets = positions - start
            for field in QLIB_FIELDS:
                values = np.full(span, np.nan, dtype=np.float32)
                values[offsets] = 1.0 if field == "factor" else group[field].to_numpy()
                self._write_bin_file(feat_dir / f"{field}.day.bin", start, values)
        return frame["symbol"].nunique()

    # ------------------------------------------------------------------
    # Symbol 转换（多市场）
    # ------------------------------------------------------------------
    def _to_qlib_symbol(self, symbol: str) -> str:
        """原生 symbol -> Qlib 格式（保留原始大小写，保证无损往返）。

        - A 股: 600519.SH -> sh600519（原生 exchange 前缀）
        - 美股: AAPL -> us_AAPL
        - 港股: 00700.HK -> hk_00700.HK
        - 加密货币: BTCUSDT -> bc_BTCUSDT
        - 期货: CL.FUT -> fut_CL.FUT, Au99.99 -> fut_Au99.99
        """
        s = symbol.strip()
        if self._market == "CN":
            if "." in s:
                code, exchange = s.split(".", 1)
                if exchange.upper() in ("SH", "SZ", "BJ"):
                    return f"{exchange.lower()}{code}"
            return s.lower() if not s.lower().startswith(("sh", "sz", "bj")) else s.lower()
        # 非 A 股：统一前缀 + 原始 symbol（含点号，保留大小写）
        prefix = _MARKET_QLIB_PREFIX.get(self._market, "mkt_")
        # 幂等：已是该市场前缀则直接返回
        if s.startswith(prefix):
            return s
        return f"{prefix}{s}"

    def _feat_dir_name(self, qlib_symbol: str) -> str:
        """feature 目录名。qlib 的 FileFeatureStorage 强制 instrument.lower()
        拼路径，非 A 股市场 symbol 含大写（fut_CL.FUT / hk_00700.HK /
        us_AAPL），目录必须小写，否则 feature 读取静默返回空。"""
        return qlib_symbol if self._market == "CN" else qlib_symbol.lower()

    def _to_qdb_symbol(self, qlib_symbol: str) -> str:
        """Qlib 格式 -> 原生 symbol。必须与 _to_qlib_symbol 完全对称。"""
        s = qlib_symbol.strip()
        # A 股：exchange 前缀还原（委托中枢，大小写不敏感）
        if self._market == "CN":
            return StockCodeUtil.to_suffix(s)
        # 非 A 股：剥离市场前缀
        prefix = _MARKET_QLIB_PREFIX.get(self._market, "mkt_")
        if s.startswith(prefix):
            return s[len(prefix):]
        # 可能已经是原生格式
        return s

    # ------------------------------------------------------------------
    # 通用工具
    # ------------------------------------------------------------------
    def is_built(self) -> bool:
        """检查 Qlib 缓存是否已构建。"""
        cal_file = self._qlib_dir / "calendars" / "day.txt"
        inst_file = self._qlib_dir / "instruments" / "all.txt"
        feat_dir = self._qlib_dir / "features"
        return (
            cal_file.exists()
            and inst_file.exists()
            and feat_dir.exists()
            and any(feat_dir.iterdir())
        )

    def get_status(self) -> dict:
        """返回 Qlib 缓存状态。"""
        cal_file = self._qlib_dir / "calendars" / "day.txt"
        inst_file = self._qlib_dir / "instruments" / "all.txt"
        feat_dir = self._qlib_dir / "features"

        status: dict = {
            "qlib_dir": str(self._qlib_dir),
            "market": self._market,
            "calendar_built": cal_file.exists(),
            "instruments_built": inst_file.exists(),
            "features_built": feat_dir.exists(),
        }

        if cal_file.exists():
            with open(cal_file) as f:
                dates = [l.strip() for l in f if l.strip()]
            status["calendar_count"] = len(dates)
            if dates:
                status["calendar_range"] = f"{dates[0]} ~ {dates[-1]}"

        if inst_file.exists():
            with open(inst_file) as f:
                status["instrument_count"] = sum(1 for _ in f)

        if feat_dir.exists():
            status["feature_symbol_count"] = sum(
                1 for d in feat_dir.iterdir() if d.is_dir()
            )

        return status

    @staticmethod
    def _write_bin_file(path: Path, start_idx: int, values: np.ndarray) -> None:
        """写入 Qlib binary 文件。

        格式: 4-byte float32 start_idx + N * 4-byte float32 values
        """
        with open(path, "wb") as f:
            f.write(struct.pack("f", float(start_idx)))
            f.write(values.astype(np.float32).tobytes())

    @staticmethod
    def _read_bin_file(path: Path) -> tuple[int, np.ndarray]:
        """读取 Qlib binary 文件。返回 (start_idx, values)。"""
        with open(path, "rb") as f:
            raw = f.read()
        if len(raw) < 4:
            return 0, np.array([], dtype=np.float32)
        start_idx = int(struct.unpack("f", raw[:4])[0])
        values = np.frombuffer(raw[4:], dtype=np.float32)
        return start_idx, values


def _resolve_cn_data_dir() -> Path:
    """解析 A 股数据目录（兼容容器/宿主机）。"""
    import os

    env_val = os.getenv("QM_QUANTDB_DATA_DIR", "").strip()
    if env_val:
        return Path(env_val)
    for candidate in (
        Path("/data/quantdb"),
        Path(__file__).resolve().parents[3] / "data" / "quantdb",
    ):
        if candidate.is_dir():
            return candidate
    return Path("/data/quantdb")


def ensure_qlib_cache(
    market: str = "CN",
    quantdb_dir: str | Path | None = None,
    qlib_dir: str | Path | None = None,
) -> str:
    """确保指定市场的 Qlib 缓存可用，返回 provider_uri。

    如果缓存不存在或过期，从该市场 parquet 构建。

    Args:
        market: 市场名 CN/US/HK/CRYPTO/FUTURES，或兼容旧调用的数据目录路径。
                当第一个位置参数是存在的目录时视为 quantdb_dir（A 股）。
        quantdb_dir: 数据目录（默认按市场解析）
        qlib_dir: Qlib 输出目录（默认按 resolve_qlib_provider_uri 解析）
    """
    # 向后兼容：旧调用 ensure_qlib_cache("/data/quantdb") 把路径当 market
    if isinstance(market, (str, Path)) and str(market).startswith(("/", "~", ".")):
        p = Path(str(market))
        if p.is_dir() or "/quantdb" in str(market):
            quantdb_dir = quantdb_dir or p
            market = "CN"

    if qlib_dir is None:
        # 写回系统实际读取的那份缓存：否则会在 for_market 默认目录再建一份
        # 影子缓存，而 resolve_qlib_provider_uri 优先返回它，静默遮蔽已有数据。
        from backend.shared.qlib_paths import resolve_qlib_provider_uri

        qlib_dir = resolve_qlib_provider_uri(market)

    builder = QlibDataBuilder.for_market(market, data_dir=quantdb_dir, qlib_dir=qlib_dir)

    if not builder.is_built():
        logger.info("Qlib[%s] 缓存不存在，开始构建...", market)
        builder.build_all(incremental=False)
    else:
        # 增量更新：先重建日历（数据可能已更新），再增量更新 instruments 和 features
        builder.build_calendar()
        builder.build_instruments()
        builder.build_features(incremental=True)

    return str(builder.qlib_dir)
