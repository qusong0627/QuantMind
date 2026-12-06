"""事件信号的行情上下文：pre5（行业调整 5 日收益）与 volume_ratio。

纯函数 + 一个 QuantDB 读取入口。口径与 ``news_pre5`` 一致：

- ``pre5`` = 截至 **D-1** 收盘的 5 日累计收益（可选行业中性）；
- ``volume_ratio`` = **D-1** 成交量 / 前 20 日均量；
- 两者都只用 D 之前已知数据，避免把当天涨跌当“新闻前预期”。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

import pandas as pd

logger = logging.getLogger("news.market_context")


def compute_context(
    close: pd.DataFrame,
    volume: pd.DataFrame,
    sector: pd.Series | None = None,
) -> dict[pd.Timestamp, pd.DataFrame]:
    """宽表 close/volume → {trade_date: DataFrame[pre5, volume_ratio]}。"""
    if close.empty or volume.empty:
        return {}
    ret = close.pct_change()
    adjusted = ret.copy()
    if sector is not None:
        ind = sector.reindex(close.columns)
        for industry, cols in ind.groupby(ind, dropna=False).groups.items():
            if pd.isna(industry) or not len(cols):
                continue
            block = ret.loc[:, list(cols)]
            adjusted.loc[:, list(cols)] = block.sub(block.mean(axis=1), axis=0)
    pre5 = adjusted.rolling(5, min_periods=3).sum().shift(1)
    vol_ratio = (volume / volume.rolling(20, min_periods=5).mean()).shift(1)
    out: dict[pd.Timestamp, pd.DataFrame] = {}
    for day in close.index:
        frame = pd.DataFrame(
            {"pre5": pre5.loc[day], "volume_ratio": vol_ratio.loc[day]}
        ).dropna(how="all")
        if not frame.empty:
            out[pd.Timestamp(day)] = frame
    return out


def load_context(
    market: str,
    start: date,
    end: date,
    *,
    lookback_days: int = 40,
) -> dict[pd.Timestamp, pd.DataFrame]:
    """从 QuantDB daily_forward 读 close/volume + 行业映射，算上下文。"""
    from backend.services.engine.factor_research import data as frdata

    load_start = start - timedelta(days=lookback_days)
    load_end = end + timedelta(days=5)
    panel = frdata.load_daily_panel(
        load_start.strftime("%Y%m%d"),
        load_end.strftime("%Y%m%d"),
        fields=("close", "volume"),
        market=market,
    )
    close, volume = panel["close"], panel["volume"]
    sector = None
    try:
        sector_df = frdata.load_sector_map(market)
        if sector_df is not None and not sector_df.empty and "symbol" in sector_df:
            col = "industry" if "industry" in sector_df.columns else "sector"
            sector = (
                sector_df.drop_duplicates("symbol")
                .set_index("symbol")[col]
                .astype("object")
            )
    except Exception as exc:  # noqa: BLE001 - 行业缺失只影响中性化
        logger.warning("行业映射不可用，pre5 用原始收益: %s", exc)
    return compute_context(close, volume, sector)


def lookup(
    context: dict[pd.Timestamp, pd.DataFrame],
    trade_date: Any,
    instrument: str,
) -> dict[str, float | None]:
    """按 (trade_date, instrument) 取 pre5/volume_ratio；缺值返回 None。"""
    day = pd.Timestamp(trade_date)
    frame = context.get(day)
    if frame is None or instrument not in frame.index:
        return {"pre5": None, "volume_ratio": None}
    row = frame.loc[instrument]
    return {
        "pre5": None if pd.isna(row.get("pre5")) else float(row["pre5"]),
        "volume_ratio": None
        if pd.isna(row.get("volume_ratio"))
        else float(row["volume_ratio"]),
    }


__all__ = ["compute_context", "load_context", "lookup"]
