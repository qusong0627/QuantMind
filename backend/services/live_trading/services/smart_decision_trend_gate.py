"""策略 101（CompoundPlanStrategy）趋势闸门 + 分数加权口径。

与 ``strategies.id=101`` 回测代码逐项对齐：

- 日线买点（``buy_mode="macd"``）：``close > MA(fast) > MA(slow)``、
  ``-9.5% < 1 日涨幅 < max_day_gain``、``close > min_price``、MACD DIF > DEA；
- 周线趋势：周线收盘 > 周线 MA(weekly_ma)，且周线 MA 相对 weekly_slope_lag 周前抬升；
- 闸门**不做硬过滤**：仅用于给通过闸门的标的在模型分上加
  ``trend_bonus × 截面标准差``（软加分），再按调整后的分数排序。

数据源：本地 QuantDB 后复权日线
``<data_dir>/1_kline_data/daily_backward/dt=YYYYMMDD/data.parquet``。
"""

from __future__ import annotations

import logging
import os
import statistics
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_CACHE_TTL_SEC = 600.0
_CACHE: dict[str, Any] = {"key": None, "ts": 0.0, "gate": None, "asof": None}
_FALLBACK_BASE = "/data/quantdb/1_kline_data/daily_backward"


def _daily_base_dir() -> str:
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        return str(Path(QuantDBDataHub().data_dir) / "1_kline_data" / "daily_backward")
    except Exception:  # noqa: BLE001
        return _FALLBACK_BASE


def _partition_dates(base: str, ref_date: str, need: int) -> list[str]:
    ref = ref_date.replace("-", "")
    try:
        names = sorted(
            entry.name
            for entry in os.scandir(base)
            if entry.is_dir() and entry.name.startswith("dt=")
        )
    except OSError:
        return []
    dts = [n[3:11] for n in names if len(n) == 11 and n[3:11].isdigit() and n[3:11] <= ref]
    return dts[-need:]


def compute_trend_gate(
    ref_date: str,
    *,
    weekly_ma: int = 26,
    weekly_slope_lag: int = 4,
    daily_fast: int = 3,
    daily_slow: int = 8,
    max_day_gain: float = 0.095,
    min_price: float = 2.0,
    lookback_days: int = 200,
) -> dict[str, bool]:
    """按策略 101 口径计算 ref_date 当日趋势闸门，返回 ``{symbol: passed}``。"""
    import duckdb
    import numpy as np
    import pandas as pd

    base = _daily_base_dir()
    dts = _partition_dates(base, ref_date, lookback_days)
    if len(dts) < max(weekly_ma, daily_slow) + 5:
        logger.warning("trend gate: not enough daily partitions for %s (%d)", ref_date, len(dts))
        return {}
    files = [os.path.join(base, f"dt={dt}", "data.parquet") for dt in dts]
    files = [f for f in files if os.path.exists(f)]
    if not files:
        return {}
    con = duckdb.connect()
    try:
        con.execute("PRAGMA threads=4")
        rows = con.execute(
            "SELECT symbol, dt, close FROM read_parquet(?) WHERE close IS NOT NULL",
            [files],
        ).fetchall()
    finally:
        con.close()
    if not rows:
        return {}

    frame = pd.DataFrame(rows, columns=["symbol", "dt", "close"])
    close = frame.pivot(index="dt", columns="symbol", values="close").sort_index()
    close = close.replace(0.0, np.nan)

    ma_fast = close.rolling(daily_fast, min_periods=max(2, daily_fast - 1)).mean()
    ma_slow = close.rolling(daily_slow, min_periods=max(2, daily_slow - 1)).mean()
    daily_ok = (close > ma_fast) & (ma_fast > ma_slow)
    ret1 = close.pct_change(fill_method=None)
    daily_ok &= (ret1 < max_day_gain) & (ret1 > -0.095) & (close > min_price)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    daily_ok &= dif > dea

    close.index = pd.to_datetime(close.index.astype(str), format="%Y%m%d")
    weekly = close.resample("W-FRI").last()
    wma = weekly.rolling(weekly_ma, min_periods=max(3, weekly_ma // 2)).mean()
    weekly_up = (weekly > wma) & (wma > wma.shift(weekly_slope_lag))
    weekly_daily = weekly_up.reindex(close.index, method="ffill").reindex(
        columns=close.columns, fill_value=False
    )

    gate = daily_ok.iloc[-1].eq(True).to_numpy() & weekly_daily.iloc[-1].eq(True).to_numpy()
    return {
        str(sym).upper(): bool(ok)
        for sym, ok in zip(daily_ok.columns, gate)
    }


def load_trend_gate(
    ref_date: str, policy: dict[str, Any] | None = None, *, use_cache: bool = True
) -> dict[str, bool]:
    p = dict(policy or {})
    key = (
        str(ref_date)[:10],
        int(p.get("weekly_ma", 26) or 26),
        int(p.get("weekly_slope_lag", 4) or 4),
        int(p.get("daily_fast", 3) or 3),
        int(p.get("daily_slow", 8) or 8),
        float(p.get("max_day_gain", 0.095) or 0.095),
        float(p.get("min_price", 2.0) or 2.0),
    )
    now = time.time()
    if use_cache and _CACHE["key"] == key and now - _CACHE["ts"] < _CACHE_TTL_SEC:
        return dict(_CACHE["gate"] or {})
    try:
        gate = compute_trend_gate(
            key[0],
            weekly_ma=key[1],
            weekly_slope_lag=key[2],
            daily_fast=key[3],
            daily_slow=key[4],
            max_day_gain=key[5],
            min_price=key[6],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("trend gate compute failed: %s", exc)
        return {}
    _CACHE.update({"key": key, "ts": now, "gate": gate, "asof": key[0]})
    return dict(gate)


def apply_trend_bonus(
    ranked: list[dict[str, Any]],
    gate: dict[str, bool],
    trend_bonus: float,
) -> list[dict[str, Any]]:
    """把通过闸门的标的加分 ``trend_bonus × 截面标准差`` 后重排；保留原始分。"""
    if not ranked:
        return ranked
    scores = [float(r.get("score") or 0.0) for r in ranked]
    std = statistics.pstdev(scores) if len(scores) > 1 else 0.0
    bonus = float(trend_bonus or 0.0) * std
    for item in ranked:
        raw = float(item.get("score") or 0.0)
        item["raw_score"] = raw
        passed = bool(gate.get(str(item.get("symbol") or "").upper(), False))
        item["trend_gate"] = passed
        item["score"] = raw + (bonus if passed and bonus > 0 else 0.0)
    ranked.sort(key=lambda r: (-float(r.get("score") or 0.0), str(r.get("symbol") or "")))
    for idx, item in enumerate(ranked, start=1):
        item["rank"] = idx
    return ranked
