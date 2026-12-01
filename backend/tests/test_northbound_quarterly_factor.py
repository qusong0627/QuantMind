"""北向季度因子脚本的单元测试（合成数据，不读真实行情）。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backend.scripts.northbound_quarterly_factor import (
    add_factors,
    industry_z,
    normalize_ratio,
    quarter_end,
    quarter_index,
    select_top,
)


def test_normalize_ratio_units():
    # 日频 holding_pct 是百分数；季度 holding_percentage 是小数
    assert normalize_ratio("daily", 3.36) == pytest.approx(0.0336)
    assert normalize_ratio("quarterly", 0.0336) == pytest.approx(0.0336)


def test_quarter_helpers():
    assert quarter_index(2026, 3) == 8106
    assert quarter_end(2026, 1) == pd.Timestamp("2026-03-31")
    assert quarter_end(2026, 2) == pd.Timestamp("2026-06-30")


def test_d1_requires_adjacent_quarter():
    # Arrange: 同一股票 2025Q1、Q2 相邻，Q4 跨了缺口
    df = pd.DataFrame(
        {
            "symbol": ["A", "A", "A"],
            "qi": [8100, 8101, 8103],
            "ratio": [0.01, 0.03, 0.05],
        }
    )

    # Act
    out = add_factors(df).set_index("qi")

    # Assert: Q2 的 d1 = +0.02；Q4 的上一季是 Q2（差 2），d1 必须为 NaN
    assert out.loc[8101, "d1"] == pytest.approx(0.02)
    assert np.isnan(out.loc[8103, "d1"])


def test_industry_z_is_within_industry():
    # Arrange: 两个行业，各自 3 只
    df = pd.DataFrame(
        {
            "rs_hyname": ["A", "A", "A", "B", "B", "B"],
            "ratio": [1.0, 2.0, 3.0, 10.0, 12.0, 14.0],
        }
    )

    # Act
    z = industry_z(df, "ratio")

    # Assert: 每个行业内均值为 0，且量纲标准化
    assert z.groupby(df["rs_hyname"]).mean().abs().max() < 1e-9
    assert z.iloc[2] > z.iloc[1] > z.iloc[0]


def test_select_top2_per_industry():
    # Arrange: 两个行业各 3 只，rk 1/2/3
    d = pd.DataFrame(
        {
            "symbol": ["A1", "A2", "A3", "B1", "B2", "B3"],
            "rs_hyname": ["A", "A", "A", "B", "B", "B"],
            "rk": [1, 2, 3, 1, 2, 3],
        }
    )

    # Act
    s = select_top(d, n=2)

    # Assert: 每行业只留前 2
    assert set(s["symbol"]) == {"A1", "A2", "B1", "B2"}
