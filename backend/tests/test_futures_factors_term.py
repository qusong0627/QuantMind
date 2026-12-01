"""期限结构、持仓量与价仓组合因子。"""

from __future__ import annotations

import pandas as pd
import pytest

from backend.shared.futures_factors.term import (
    OI_FEATURES,
    TERM_FEATURES,
    compute_term_features,
)


def _contracts(rows) -> pd.DataFrame:
    df = pd.DataFrame(
        rows,
        columns=[
            "variety",
            "time",
            "symbol",
            "close",
            "open_interest",
            "volume",
            "contract_month",
            "last_trade_date",
        ],
    )
    df["time"] = pd.to_datetime(df["time"])
    df["last_trade_date"] = pd.to_datetime(df["last_trade_date"])
    return df


def _base_rows(time="2026-01-05"):
    return [
        ("CU", time, "CU2601.CN", 100.0, 1000, 500, 1, "2026-01-15"),
        ("CU", time, "CU2602.CN", 105.0, 300, 200, 2, "2026-02-14"),
        ("CU", time, "CU2603.CN", 110.0, 500, 100, 3, "2026-03-16"),
    ]


class TestTermStructure:
    def test_carry_sign_and_annualization(self):
        out = compute_term_features(_contracts(_base_rows()))
        # 近月 100 < 远月 110 → 正向市场，carry 为负
        assert out["carry"].iloc[0] == pytest.approx(
            (100.0 - 105.0) / 100.0 * 365 / (40 - 10)
        )
        assert out["near_far_spread"].iloc[0] == pytest.approx(-0.05)

    def test_term_slope_positive_in_contango(self):
        out = compute_term_features(_contracts(_base_rows()))
        assert out["term_slope"].iloc[0] > 0

    def test_curvature_zero_on_straight_line(self):
        out = compute_term_features(_contracts(_base_rows()))
        assert out["term_curv"].iloc[0] == pytest.approx(0.0, abs=1e-9)

    def test_dominant_is_max_open_interest(self):
        out = compute_term_features(_contracts(_base_rows()))
        assert out["dom_oi_share"].iloc[0] == pytest.approx(1000 / 1800)
        assert out["top3_oi_share"].iloc[0] == pytest.approx(1.0)
        assert out["n_contracts"].iloc[0] == 3

    def test_front_skips_zero_volume_contract(self):
        rows = _base_rows()
        rows[0] = ("CU", "2026-01-05", "CU2601.CN", 100.0, 1000, 0, 1, "2026-01-15")
        out = compute_term_features(_contracts(rows))
        # 近月无成交 → 用 2602 作为近月，carry 改用 2602 与 2603
        assert out["near_far_spread"].iloc[0] == pytest.approx((105 - 110) / 105)

    def test_ignores_expired_contracts(self):
        rows = _base_rows() + [
            ("CU", "2026-01-05", "CU2512.CN", 90.0, 9999, 9999, 12, "2025-12-15")
        ]
        out = compute_term_features(_contracts(rows))
        assert out["n_contracts"].iloc[0] == 3


class TestOpenInterest:
    def test_oi_changes_and_zscore(self):
        rows = []
        for i, oi in enumerate([1000, 1100, 1200, 1300, 1400]):
            rows.append(
                (
                    "CU",
                    f"2026-01-{5 + i:02d}",
                    "CU2601.CN",
                    100.0,
                    oi,
                    100,
                    1,
                    "2026-02-15",
                )
            )
        out = compute_term_features(_contracts(rows)).sort_values("time")
        assert out["oi_total"].iloc[0] == pytest.approx(1000.0)
        assert out["oi_chg_1"].iloc[1] == pytest.approx(0.10)
        assert out["oi_vol_ratio"].iloc[0] == pytest.approx(10.0)

    def test_roll_flag_marks_dominant_change(self):
        rows = [
            ("CU", "2026-01-05", "CU2601.CN", 100.0, 1000, 100, 1, "2026-01-15"),
            ("CU", "2026-01-05", "CU2602.CN", 101.0, 500, 100, 2, "2026-02-15"),
            ("CU", "2026-01-06", "CU2601.CN", 100.0, 400, 100, 1, "2026-01-15"),
            ("CU", "2026-01-06", "CU2602.CN", 101.0, 1200, 100, 2, "2026-02-15"),
        ]
        out = compute_term_features(_contracts(rows)).sort_values("time")
        assert out["roll_flag"].tolist() == [0.0, 1.0]

    def test_poi_quad_maps_price_and_oi_signs(self):
        rows = []
        oi_seq = [1000, 1100, 1050, 1000, 1100]
        px_seq = [100.0, 101.0, 102.0, 101.0, 100.0]
        for i in range(5):
            rows.append(
                (
                    "CU",
                    f"2026-01-{5 + i:02d}",
                    "CU2601.CN",
                    px_seq[i],
                    oi_seq[i],
                    100,
                    1,
                    "2026-02-15",
                )
            )
        main = pd.DataFrame(
            {
                "variety": ["CU"] * 5,
                "time": pd.to_datetime([f"2026-01-{5 + i:02d}" for i in range(5)]),
                "ret_1d": [None, 0.01, 0.01, -0.01, -0.01],
            }
        )
        out = compute_term_features(_contracts(rows), main=main).sort_values("time")
        # 价涨仓增=3，价涨仓减=2，价跌仓减=0，价跌仓增=1
        assert out["poi_quad"].tolist()[1:] == [3.0, 2.0, 0.0, 1.0]


class TestDeclaredColumns:
    def test_all_declared_columns_present(self):
        out = compute_term_features(_contracts(_base_rows()))
        assert set(OI_FEATURES) <= set(out.columns)
        assert set(TERM_FEATURES) <= set(out.columns)

    def test_returns_one_row_per_variety_day(self):
        out = compute_term_features(_contracts(_base_rows()))
        assert len(out) == 1
        assert not out.duplicated(["variety", "time"]).any()
