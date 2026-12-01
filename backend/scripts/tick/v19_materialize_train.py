#!/usr/bin/env python3
"""Materialise the 146-factor panel into the training container's format.

The GPU trainer reads  <data_dir>/model_features_{year}.parquet  with columns
trade_date, symbol, close, label_return and the feature columns. This script
converts factor_dict_mined_full (+ daily close) into exactly that, one file per
year, so a nativetft run sees the same features as the rolling LightGBM.
"""
from __future__ import annotations

import glob
import os

import pandas as pd
import pyarrow.dataset as ds

FULL = "/data/quantdb/6_ml_datasets/factor_dict_mined_full"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
OUT = "/data/qm_train"
DROP = {"anti_crowding", "anti_crowding_ind"}
YEARS = range(2019, 2026)


def daily(year):
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (str(year) <= d[:4] <= str(year + 1)):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close", "volume", "amount"])
        x["trade_date"] = d
        rows.append(x)
    p = pd.concat(rows, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")].sort_values(["symbol", "trade_date"],
                                                     kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["label_return"] = g["close"].shift(-5) / p["close"] - 1
    return p


def main():
    os.makedirs(OUT, exist_ok=True)
    for y in YEARS:
        fs = [f for f in sorted(glob.glob(f"{FULL}/dt=*/data.parquet"))
              if os.path.basename(os.path.dirname(f))[3:7] == str(y)]
        if not fs:
            continue
        df = ds.dataset(fs, format="parquet").to_table().to_pandas()
        df = df.drop(columns=[c for c in DROP if c in df.columns])
        df["trade_date"] = pd.to_datetime(df["time"]).dt.strftime("%Y-%m-%d")
        df = df.drop(columns=["time"])
        num = df.select_dtypes(include=["number"]).columns
        df[num] = df[num].astype("float32")
        ctx = daily(y)
        ctx["trade_date"] = pd.to_datetime(ctx.trade_date).dt.strftime("%Y-%m-%d")
        df = df.merge(ctx, on=["trade_date", "symbol"], how="inner")
        df = df[df.amount >= 3000]
        out = f"{OUT}/model_features_{y}.parquet"
        df.to_parquet(out, index=False)
        print(f"[out] {out} rows={len(df)} cols={df.shape[1]} "
              f"{df.trade_date.min()}~{df.trade_date.max()}", flush=True)


if __name__ == "__main__":
    main()
