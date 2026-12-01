#!/usr/bin/env python3
"""The frozen three-cycle configuration, in one place.

Every runner used to re-declare the parameter list; that is how the
--entry-pct-max value drifted between scripts. Import V3_ARGS from here instead.

History of the two entry thresholds (v15_entry_sweep.py, 2026-11-12):
  --buy-dip -1.5%   : kept. It is a participation dial, not an alpha source
                      (-1.0% gives more return but double the drawdown and the
                      worst return-per-exposure; -2.0% is the most efficient but
                      only trades 138 times in nine months).
  --entry-pct-max   : removed (set to 1.01, i.e. no range-position filter).
                      Loosening it from 0.20 to unlimited moved 2025 from
                      +4.89% to +6.17% and the ten windows from +1.26% to
                      +1.45% at unchanged return-per-exposure -- the condition
                      was adding nothing.
"""
from __future__ import annotations

V3_ARGS = [
    "--capital", "500000",
    "--day-filter", "0.45",
    "--buy-dip", "-0.015",
    "--entry-pct-max", "1.01",
    "--stop", "1.0",
    "--sell-rise", "0.010",
    "--hold-days", "3",
    "--passive-buy",
    "--vol-size",
    "--exit-breadth", "0.45",
    "--max-vol-pace", "1.0",
    "--max-fall-score", "0.95",
    "--strict-fill",
    "--fill-start", "1",
    "--fall-table", "/data/l2_study/fall_model_pit.parquet",
]

# the ten validation windows: (name, panel dir, score file, start, end)
WINDOWS_ROLL = [
    ("2025-08", "/data/l2_study/panel_v2", "/data/l2_study/panel_v2/ds_roll_2025.parquet", "20250804", "20250818"),
    ("2026-01", "/data/l2_study/panel_202601", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260105", "20260116"),
    ("2026-02", "/data/l2_study/panel_202602", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260205", "20260227"),
    ("2026-03", "/data/l2_study/panel_202603", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260302", "20260313"),
    ("2026-05", "/data/l2_study/panel_202605", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260519", "20260601"),
    ("2026-07", "/data/l2_study/panel_202607", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260701", "20260714"),
    ("2026-09", "/data/l2_study/panel_202609", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260901", "20260914"),
    ("2026-09b", "/data/l2_study/panel_202609b", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20260916", "20260930"),
    ("2026-10", "/data/l2_study/panel_2026", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20261008", "20261021"),
    ("2026-11", "/data/l2_study/panel_202611", "/data/l2_study/panel_2026/ds_roll_2026.parquet", "20261022", "20261110"),
]
