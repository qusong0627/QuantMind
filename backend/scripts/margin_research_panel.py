#!/usr/bin/env python3
"""日频两融面板：大盘 / 板块 / 个股。

数据源：`2_base_sector/margin_trading/dt=*/data.parquet`
  列：finance_balance(万元), finance_net(万元), slo_volume(股), slo_net(股)

输出：
  `5_technical_derived/margin/panel_market.parquet`
  `5_technical_derived/margin/panel_sector.parquet`
  `5_technical_derived/margin/panel_stock/year=YYYY.parquet`

特征（全部同时保留 `_lag1` 版本，因为两融 T+1 披露）：
  fin_chg5/20, fin_net5/20_ratio, slo_chg5/20, slo_net5/20_ratio,
  fin_bal_pct（大盘时序分位）, fin_chg20_pct（大盘时序分位）,
  fin_chg20_cs（截面分位：个股/板块）.

用法：
  python backend/scripts/margin_research_panel.py
"""

from __future__ import annotations

import argparse
import glob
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
MARGIN_DIR = BASE / "2_base_sector" / "margin_trading"
INST_PATH = BASE / "2_base_sector" / "instrument_detail" / "instrument_detail.parquet"
OUT_DIR = BASE / "5_technical_derived" / "margin"

log = logging.getLogger("margin_panel")

RAW_COLS = ["finance_balance", "finance_net", "slo_volume", "slo_net"]
REN = {
    "finance_balance": "fin_bal",
    "finance_net": "fin_net",
    "slo_volume": "slo_vol",
    "slo_net": "slo_net",
}


def _load_raw() -> pd.DataFrame:
    parts = sorted(MARGIN_DIR.glob("dt=*"))
    frames = []
    for p in parts:
        df = pq.read_table(p, columns=["symbol", *RAW_COLS]).to_pandas()
        df["date"] = pd.Timestamp(p.name.split("=")[1])
        frames.append(df)
    out = pd.concat(frames, ignore_index=True).rename(columns=REN)
    return out


def add_features(df: pd.DataFrame, entity: list[str]) -> pd.DataFrame:
    """按 entity（symbol 或 [date, 行业]）排序后计算变化、净买入比、滞后 1 日。"""
    df = df.sort_values([*entity, "date"]).copy()
    g = df.groupby(entity, group_keys=False)
    df["fin_chg5"] = g["fin_bal"].pct_change(5, fill_method=None)
    df["fin_chg20"] = g["fin_bal"].pct_change(20, fill_method=None)
    df["slo_chg5"] = g["slo_vol"].pct_change(5, fill_method=None)
    df["slo_chg20"] = g["slo_vol"].pct_change(20, fill_method=None)
    df["fin_net5_ratio"] = g["fin_net"].transform(
        lambda s: s.rolling(5, min_periods=3).sum()
    ) / df["fin_bal"].replace(0, np.nan)
    df["fin_net20_ratio"] = g["fin_net"].transform(
        lambda s: s.rolling(20, min_periods=10).sum()
    ) / df["fin_bal"].replace(0, np.nan)
    df["slo_net5_ratio"] = g["slo_net"].transform(
        lambda s: s.rolling(5, min_periods=3).sum()
    ) / df["slo_vol"].replace(0, np.nan)
    df["slo_net20_ratio"] = g["slo_net"].transform(
        lambda s: s.rolling(20, min_periods=10).sum()
    ) / df["slo_vol"].replace(0, np.nan)
    sig_cols = [
        "fin_chg5",
        "fin_chg20",
        "slo_chg5",
        "slo_chg20",
        "fin_net5_ratio",
        "fin_net20_ratio",
        "slo_net5_ratio",
        "slo_net20_ratio",
    ]
    for c in sig_cols:
        df[f"{c}_lag1"] = g[c].shift(1)
    df[sig_cols] = df[sig_cols].replace([np.inf, -np.inf], np.nan)
    return df


def market_panel(stock: pd.DataFrame) -> pd.DataFrame:
    m = (
        stock.groupby("date")
        .agg(
            fin_bal=("fin_bal", "sum"),
            fin_net=("fin_net", "sum"),
            slo_vol=("slo_vol", "sum"),
            slo_net=("slo_net", "sum"),
            n=("symbol", "size"),
        )
        .reset_index()
    )
    m["_mkt"] = "mkt"
    m = add_features(m, ["_mkt"])
    m["fin_bal_pct"] = m.fin_bal.rolling(750, min_periods=250).apply(
        lambda x: float((x.iloc[:-1] < x.iloc[-1]).mean()), raw=False
    )
    m["fin_chg20_pct"] = m.fin_chg20.rolling(750, min_periods=250).apply(
        lambda x: float((x.iloc[:-1] < x.iloc[-1]).mean()), raw=False
    )
    return m


def sector_panel(stock: pd.DataFrame) -> pd.DataFrame:
    s = (
        stock.groupby(["date", "rs_hyname"])
        .agg(
            fin_bal=("fin_bal", "sum"),
            fin_net=("fin_net", "sum"),
            slo_vol=("slo_vol", "sum"),
            slo_net=("slo_net", "sum"),
            n=("symbol", "size"),
        )
        .reset_index()
    )
    s = add_features(s, ["rs_hyname"])
    s["fin_chg20_cs"] = s.groupby("date")["fin_chg20"].rank(pct=True)
    s["fin_chg20_cs_lag1"] = s.groupby("rs_hyname")["fin_chg20_cs"].shift(1)
    return s


def stock_panel(raw: pd.DataFrame) -> pd.DataFrame:
    inst = (
        pq.read_table(INST_PATH, columns=["Symbol", "rs_hyname", "Zsz"])
        .to_pandas()
        .drop_duplicates("Symbol")
        .rename(columns={"Symbol": "symbol"})
    )
    inst["Zsz"] = pd.to_numeric(inst["Zsz"], errors="coerce")
    df = raw.merge(inst, on="symbol", how="left")
    df = add_features(df, ["symbol"])
    df["fin_chg20_cs"] = df.groupby("date")["fin_chg20"].rank(pct=True)
    df["fin_chg20_cs_lag1"] = df.groupby("symbol")["fin_chg20_cs"].shift(1)
    return df.sort_values(["date", "symbol"])


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    p = argparse.ArgumentParser(description="日频两融面板")
    p.add_argument("--out", default=str(OUT_DIR))
    args = p.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    raw = _load_raw()
    log.info("原始两融 %d 行 / %d 日", len(raw), raw.date.nunique())
    stock = stock_panel(raw)
    market = market_panel(stock)
    sector = sector_panel(stock)

    market.to_parquet(out / "panel_market.parquet", index=False)
    sector.to_parquet(out / "panel_sector.parquet", index=False)
    (out / "panel_stock").mkdir(exist_ok=True)
    for year, g in stock.groupby(stock.date.dt.year):
        g.to_parquet(out / "panel_stock" / f"year={year}.parquet", index=False)
    log.info(
        "写出 market %d / sector %d / stock %d",
        len(market),
        len(sector),
        len(stock),
    )
    print(
        market.tail(3)[
            ["date", "fin_bal", "fin_chg20", "fin_chg20_pct", "n"]
        ].to_string(index=False)
    )
    print(
        sector.tail(3)[
            ["date", "rs_hyname", "fin_chg20", "fin_chg20_cs", "n"]
        ].to_string(index=False)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
