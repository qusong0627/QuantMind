#!/usr/bin/env python3
"""个股微观情绪 → 大盘/板块日频面板。

数据源：`5_technical_derived/market_sentiment/dt=*/data.parquet`
  列：buy_pressure, sell_pressure, volume_concentration, am_pm_trend,
      gap_up_down, intraday_vol, liquidity_score, momentum_1d, price_range

输出：
  `5_technical_derived/margin/panel_market_sentiment.parquet`
  `5_technical_derived/margin/panel_sector_sentiment.parquet`
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BASE = Path(os.environ.get("QM_QUANTDB_DATA_DIR", "/data/quantdb"))
if not BASE.exists():
    BASE = PROJECT_ROOT / "data" / "quantdb"
SENT_DIR = BASE / "5_technical_derived" / "market_sentiment"
INST_PATH = BASE / "2_base_sector" / "instrument_detail" / "instrument_detail.parquet"
OUT_DIR = BASE / "5_technical_derived" / "margin"

COLS = [
    "symbol",
    "time",
    "buy_pressure",
    "sell_pressure",
    "volume_concentration",
    "am_pm_trend",
    "gap_up_down",
    "intraday_vol",
    "liquidity_score",
    "momentum_1d",
    "price_range",
]
REN = {
    "buy_pressure": "bp",
    "sell_pressure": "sp",
    "volume_concentration": "vconc",
    "am_pm_trend": "am_pm",
    "gap_up_down": "gap",
    "intraday_vol": "ivol",
    "liquidity_score": "liq",
    "momentum_1d": "mom1",
    "price_range": "prange",
}


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    inst = pq.read_table(INST_PATH, columns=["Symbol", "rs_hyname"]).to_pandas()
    inst = inst.drop_duplicates("Symbol").rename(columns={"Symbol": "symbol"})
    mkt_rows, sec_rows = [], []
    for p in sorted(SENT_DIR.glob("dt=*")):
        d = pd.Timestamp(p.name.split("=")[1])
        df = pq.read_table(p, columns=COLS).to_pandas().rename(columns=REN)
        if df.empty:
            continue
        mkt_rows.append(
            {
                "date": d,
                "n": len(df),
                **{c: float(df[c].mean()) for c in REN.values()},
                "up_share": float((df["mom1"] > 0).mean()),
            }
        )
        x = df.merge(inst, on="symbol", how="left")
        g = (
            x.groupby("rs_hyname")
            .agg(n=("symbol", "size"), **{c: (c, "mean") for c in REN.values()})
            .reset_index()
        )
        g["date"] = d
        sec_rows.append(g)
    mkt = pd.DataFrame(mkt_rows).sort_values("date")
    sec = pd.concat(sec_rows, ignore_index=True).sort_values(["date", "rs_hyname"])
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    mkt.to_parquet(OUT_DIR / "panel_market_sentiment.parquet", index=False)
    sec.to_parquet(OUT_DIR / "panel_sector_sentiment.parquet", index=False)
    print("market", len(mkt), "sector", len(sec))
    print(mkt.tail(3).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
