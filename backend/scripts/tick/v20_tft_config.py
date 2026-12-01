#!/usr/bin/env python3
"""Write the training config for a nativetft run on the 146-factor panel."""
from __future__ import annotations

import os

import pyarrow.parquet as pq
import yaml

OUT = "/data/tft_run_2025"
SRC = "/data/qm_train/model_features_2024.parquet"
SKIP = {"trade_date", "symbol", "close", "volume", "amount", "label_return"}

s = pq.read_schema(SRC)
feats = [c for c in s.names if c not in SKIP]
cfg = {
    "run_id": "tft146_2025",
    "job_name": "tft146_2025",
    "data": {"train_start": "2019-01-02", "train_end": "2024-12-31",
             "local_dir": "/workspace/data", "features": feats},
    "label": {"target_horizon_days": 5},
    "model": {"type": "nativetft", "val_ratio": 0.15,
              "params": {"dl_hidden_size": 64, "dl_num_heads": 4, "dl_dropout": 0.2,
                         "dl_step_len": 20, "dl_n_epochs": 30, "dl_batch_size": 2000,
                         "dl_lr": 0.0005, "early_stopping_rounds": 5}},
    "explain": {"enable_shap": False},
    "output": {"result_path": "/workspace/result.json"},
}
os.makedirs(OUT, exist_ok=True)
with open(f"{OUT}/config.yaml", "w") as f:
    yaml.safe_dump(cfg, f, allow_unicode=True)
print("features", len(feats))
print("sample", feats[:6])
