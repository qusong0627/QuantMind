#!/usr/bin/env python3
"""Score 2025 with the trained nativetft (trained on 2019-2024 only).

The trainer auto-appends six derived features (mom_ret_1d/5d/20d, liq_volume,
liq_amount, fun_turnover_1), so the frame must go through the trainer's own
loader rather than a raw parquet read -- otherwise the model sees NaNs in six
inputs and the score means nothing.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, "/app")

from data.loading import load_data  # noqa: E402
from model_trainers.trainers_dl import _predict_nativetft  # noqa: E402

RUN = "/workspace"
meta = json.load(open(f"{RUN}/metadata.json"))
feats = meta["features"]
req = meta["requested_features"]

df, valid = load_data(
    train_start="2025-01-02",
    train_end="2025-12-31",
    features=req,
    target_horizon_days=int(meta.get("target_horizon_days") or 5),
    local_dir=f"{RUN}/data",
    market="CN",
)
print(f"[in] rows={len(df)} cols={df.shape[1]} valid_feats={len(valid)}", flush=True)
# the trainer builds mom_ret_1d from close and it IS in the final feature list
# (147 = 146 requested + mom_ret_1d; the other five base features were dropped).
# load_data does not return `close`, so rebuild it from the raw parquet.
if "mom_ret_1d" not in df.columns:
    raw = pd.read_parquet(f"{RUN}/data/model_features_2025.parquet",
                          columns=["trade_date", "symbol", "close"])
    raw["trade_date"] = pd.to_datetime(raw["trade_date"])
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    raw = raw.sort_values(["symbol", "trade_date"], kind="mergesort")
    raw["mom_ret_1d"] = raw.groupby("symbol")["close"].pct_change(1)
    df = df.merge(raw[["trade_date", "symbol", "mom_ret_1d"]],
                  on=["trade_date", "symbol"], how="left")
df = df.sort_values(["symbol", "trade_date"], kind="mergesort").reset_index(drop=True)
print(f"[feat] mom_ret_1d notnull={df['mom_ret_1d'].notna().mean():.3f}", flush=True)

pred = _predict_nativetft(Path(RUN), df, feats, meta, batch_size=8192)
print(f"[pred] type={type(pred).__name__} shape={getattr(pred, 'shape', None)}", flush=True)
# returns a DataFrame(symbol, trade_date, pred) in the same row order as df
if isinstance(pred, pd.DataFrame) and "pred" in pred.columns:
    score = pred["pred"].to_numpy()
else:
    score = np.asarray(pred).reshape(-1)
out = df[["trade_date", "symbol"]].copy()
out["score"] = score
out = out.dropna(subset=["score"])
out["m_score"] = out.groupby("trade_date").score.rank(pct=True)
out.to_parquet(f"{RUN}/pred_2025.parquet", index=False)
print(f"[out] rows={len(out)} days={out.trade_date.nunique()}", flush=True)

if "label_return" in df.columns:
    j = out.merge(df[["trade_date", "symbol", "label_return"]],
                  on=["trade_date", "symbol"], how="inner").dropna()
    ic = j.groupby("trade_date").apply(
        lambda z: z.m_score.corr(z.label_return.rank()), include_groups=False)
    print(f"[ic] 2025 rankIC={ic.mean():+.4f} ICIR={ic.mean()/ic.std():.3f} "
          f"t={ic.mean()/ic.std()*len(ic)**0.5:+.1f} days={len(ic)}", flush=True)
