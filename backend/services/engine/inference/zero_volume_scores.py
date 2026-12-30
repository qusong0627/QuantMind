"""Find listed A-shares with an explicit zero-volume bar on the data date."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from datetime import date
from pathlib import Path

import pandas as pd

from backend.services.engine.data_platform.quantdb_factor_reader import market_data_dir
from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
from backend.shared.stock_utils import StockCodeUtil

from .data_loader import _exclude_st_enabled

logger = logging.getLogger(__name__)


def zero_volume_symbols(
    model_dir: Path, trade_dates: Iterable[str]
) -> dict[str, set[str]]:
    """Read daily bars independently of the model's factor universe."""
    metadata_path = model_dir / "metadata.json"
    if not metadata_path.is_file():
        return {}

    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        market = str((metadata.get("context") or {}).get("market") or "CN").upper()
        factor_source = metadata.get("factor_source") or "l1_l2_factors"
        if (
            market not in {"A", "A_SHARE", "SSE", "CN"}
            or metadata.get("data_source") != "quantdb_factors"
            or factor_source not in {"l1_factors", "l1_l2_factors", "factor_dictionary"}
        ):
            return {}

        days = {date.fromisoformat(day).strftime("%Y%m%d"): day for day in trade_dates}
        if not days:
            return {}
        hub = QuantDBDataHub(market_data_dir("CN"))
        bars = hub._read_partitioned(
            "1_kline_data/daily_unadjusted",
            sorted(days),
            cols="symbol, close, volume",
        )
        if bars.empty:
            return {}

        bars["symbol"] = bars["symbol"].fillna("").map(StockCodeUtil.normalize)
        bars["volume"] = pd.to_numeric(bars["volume"], errors="coerce")
        zero_volume = bars["volume"].eq(0)
        # A conflicting trade or unknown volume in another copy makes the bar ambiguous.
        zero_volume = zero_volume.groupby([bars["dt"], bars["symbol"]]).transform("all")
        bars = bars.loc[
            zero_volume
            & pd.to_numeric(bars["close"], errors="coerce").gt(0)
            & bars["symbol"].str.fullmatch(r"(?:6\d{5}\.SH|(?:00|30)\d{4}\.SZ)")
        ]
        if bars.empty:
            return {}

        instruments = hub.fetch_stock_list()
        if not {"symbol", "IsQuitGP"} <= set(instruments.columns):
            return {}
        instruments["symbol"] = (
            instruments["symbol"].fillna("").map(StockCodeUtil.normalize)
        )
        active = pd.to_numeric(instruments["IsQuitGP"], errors="coerce").eq(0)
        if _exclude_st_enabled():
            if "IsSTGP" in instruments:
                active &= pd.to_numeric(instruments["IsSTGP"], errors="coerce").eq(0)
            else:
                return {}
            if "Name" in instruments:
                active &= ~instruments["Name"].fillna("").str.match(
                    r"^\*?ST", case=False
                )
        active = active.groupby(instruments["symbol"]).all()
        eligible = bars.loc[bars["symbol"].isin(active.index[active])]
        return {
            days[str(dt)]: set(group["symbol"]) for dt, group in eligible.groupby("dt")
        }
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        logger.warning("读取零成交标的失败 model_dir=%s", model_dir, exc_info=True)
        return {}
