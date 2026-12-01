#!/usr/bin/env python3
"""Convert the TFT 2025 predictions into the rolling-model score format.

pred_2025.parquet : trade_date (YYYY-MM-DD), symbol, score, m_score
output            : day (YYYYMMDD), symbol, m_score, PIT-shifted by one session
                    (the score is computed from that day's close, so it can only
                    be acted on the next session)
"""
from __future__ import annotations

import glob
import os

import pandas as pd

SRC = "/data/tft_run_2025/pred_2025.parquet"
OUT = "/data/l2_study/rolling/m_score_2025_tft_pit.parquet"

d = pd.read_parquet(SRC)
d["day"] = pd.to_datetime(d.trade_date).dt.strftime("%Y%m%d")
d = d[["day", "symbol", "m_score"]].drop_duplicates(["day", "symbol"])

cal = sorted({os.path.basename(f)[5:13]
              for f in glob.glob("/data/l2_study/panel_v2/date=*.parquet")})
nxt = {cal[i]: cal[i + 1] for i in range(len(cal) - 1)}
d["day"] = d.day.map(nxt)
d = d.dropna(subset=["day"])
d.to_parquet(OUT, index=False)
print(f"[out] {OUT} rows={len(d)} days={d.day.nunique()} {d.day.min()}~{d.day.max()}")
