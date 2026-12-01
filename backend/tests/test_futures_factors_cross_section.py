"""横截面、板块与日历因子。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from backend.shared.futures_factors.cross_section import (
    CROSS_SECTION_FEATURES,
    SECTOR_FEATURES,
    compute_cross_section_features,
)
from backend.shared.futures_factors.expiry import TradingCalendar
from backend.shared.futures_factors.seasonality import (
    SEASONALITY_FEATURES,
    compute_seasonality_features,
)


def _panel(rows) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    df["time"] = pd.to_datetime(df["time"])
    return df


class TestCrossSection:
    def _day(self):
        return _panel(
            [
                {
                    "variety": "CU",
                    "time": "2026-01-05",
                    "sector": "nonferrous",
                    "ret_1d": 0.01,
                    "ret_5d": 0.01,
                    "ret_20d": 0.10,
                    "carry": 0.02,
                    "basis_dom": 0.01,
                    "oi_chg_5": 0.05,
                    "rv_20": 0.01,
                },
                {
                    "variety": "AL",
                    "time": "2026-01-05",
                    "sector": "nonferrous",
                    "ret_1d": 0.02,
                    "ret_5d": 0.02,
                    "ret_20d": 0.20,
                    "carry": 0.04,
                    "basis_dom": 0.02,
                    "oi_chg_5": 0.10,
                    "rv_20": 0.02,
                },
                {
                    "variety": "AU",
                    "time": "2026-01-05",
                    "sector": "precious",
                    "ret_1d": -0.01,
                    "ret_5d": 0.03,
                    "ret_20d": 0.30,
                    "carry": 0.06,
                    "basis_dom": 0.03,
                    "oi_chg_5": 0.15,
                    "rv_20": 0.03,
                },
            ]
        )

    def test_cross_sectional_rank_is_percentile(self):
        out = compute_cross_section_features(self._day()).sort_values("variety")
        ranks = out.set_index("variety")["xs_rank_ret_5"]
        assert ranks["CU"] == pytest.approx(1 / 3)
        assert ranks["AL"] == pytest.approx(2 / 3)
        assert ranks["AU"] == pytest.approx(1.0)

    def test_sector_relative_return(self):
        out = compute_cross_section_features(self._day()).set_index("variety")
        assert out.loc["CU", "sec_rel_ret_5"] == pytest.approx(-0.005)
        assert out.loc["AL", "sec_rel_ret_5"] == pytest.approx(0.005)
        assert out.loc["CU", "sec_mom_20"] == pytest.approx(0.15)

    def test_beta_close_to_one_for_sector_clone(self):
        dates = pd.bdate_range("2025-09-01", periods=90)
        rows = []
        base = np.sin(np.arange(90) / 5) * 0.01
        for i, day in enumerate(dates):
            rows.append(
                {
                    "variety": "CU",
                    "time": day,
                    "sector": "nonferrous",
                    "ret_1d": base[i],
                    "ret_5d": base[i],
                    "ret_20d": base[i],
                    "carry": 0.0,
                    "basis_dom": 0.0,
                    "oi_chg_5": 0.0,
                    "rv_20": 0.01,
                }
            )
            rows.append(
                {
                    "variety": "AL",
                    "time": day,
                    "sector": "nonferrous",
                    "ret_1d": base[i],
                    "ret_5d": base[i],
                    "ret_20d": base[i],
                    "carry": 0.0,
                    "basis_dom": 0.0,
                    "oi_chg_5": 0.0,
                    "rv_20": 0.01,
                }
            )
        out = compute_cross_section_features(_panel(rows))
        beta = out.loc[out["variety"] == "CU", "beta_sec_60"].dropna()
        assert not beta.empty
        assert beta.iloc[-1] == pytest.approx(1.0, abs=1e-6)

    def test_all_declared_columns_present(self):
        out = compute_cross_section_features(self._day())
        assert set(CROSS_SECTION_FEATURES) <= set(out.columns)
        assert set(SECTOR_FEATURES) <= set(out.columns)

    def test_empty_input(self):
        out = compute_cross_section_features(pd.DataFrame())
        assert list(out.columns) == [
            "variety",
            "time",
            *CROSS_SECTION_FEATURES,
            *SECTOR_FEATURES,
        ]


class TestSeasonality:
    def _calendar(self):
        days = pd.bdate_range("2025-01-01", "2026-12-31")
        return TradingCalendar.from_dates(days)

    def test_month_encoding(self):
        df = _panel([{"variety": "CU", "time": "2026-01-15", "ret_20d": 0.1}])
        out = compute_seasonality_features(df)
        assert out["month_sin"].iloc[0] == pytest.approx(0.5)
        assert out["month_cos"].iloc[0] == pytest.approx(np.sqrt(3) / 2)

    def test_same_month_uses_prior_years_only(self):
        df = _panel(
            [
                {"variety": "CU", "time": "2025-01-15", "ret_20d": 0.10},
                {"variety": "CU", "time": "2026-01-15", "ret_20d": 0.50},
            ]
        )
        out = compute_seasonality_features(df).sort_values("time")
        assert np.isnan(out["same_month_ret_20"].iloc[0])
        assert out["same_month_ret_20"].iloc[1] == pytest.approx(0.10)

    def test_days_to_month_end_uses_calendar(self):
        df = _panel([{"variety": "CU", "time": "2026-01-28", "ret_20d": 0.0}])
        cal = self._calendar()
        out = compute_seasonality_features(df, calendar=cal)
        assert out["days_to_month_end"].iloc[0] == cal.days_to_month_end(
            date(2026, 1, 28)
        )

    def test_quarter_end_flag_only_on_last_trading_day(self):
        df = _panel(
            [
                {"variety": "CU", "time": "2026-03-30", "ret_20d": 0.0},
                {"variety": "CU", "time": "2026-03-31", "ret_20d": 0.0},
            ]
        )
        cal = self._calendar()
        out = compute_seasonality_features(df, calendar=cal).sort_values("time")
        assert out["is_quarter_end"].tolist() == [0.0, 1.0]

    def test_day_of_week(self):
        df = _panel([{"variety": "CU", "time": "2026-01-05", "ret_20d": 0.0}])
        out = compute_seasonality_features(df)
        assert out["day_of_week"].iloc[0] == 0.0

    def test_all_declared_columns_present(self):
        df = _panel([{"variety": "CU", "time": "2026-01-05", "ret_20d": 0.0}])
        out = compute_seasonality_features(df, calendar=self._calendar())
        assert set(SEASONALITY_FEATURES) <= set(out.columns)
