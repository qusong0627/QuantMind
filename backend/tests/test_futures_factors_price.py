"""价格 / 波动 / 流动性因子。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backend.shared.futures_factors.price import (
    LIQUIDITY_FEATURES,
    PRICE_FEATURES,
    VOLATILITY_FEATURES,
    compute_liquidity_features,
    compute_price_features,
    compute_volatility_features,
)


def _frame(closes, symbol="CU0.CN", variety="CU") -> pd.DataFrame:
    n = len(closes)
    dates = pd.bdate_range("2026-01-05", periods=n)
    close = pd.Series(closes, dtype=float)
    return pd.DataFrame(
        {
            "symbol": symbol,
            "variety": variety,
            "time": dates,
            "open": close.shift(1).fillna(close.iloc[0]),
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 1000.0,
            "amount": close * 1000.0,
        }
    )


class TestPriceFeatures:
    def test_computes_exact_one_day_return(self):
        out = compute_price_features(_frame([100.0, 110.0, 99.0]))
        assert out["ret_1d"].iloc[1] == pytest.approx(0.10)
        assert out["ret_1d"].iloc[2] == pytest.approx(-0.10)

    def test_ret_5d_uses_five_day_gap(self):
        closes = [100, 101, 102, 103, 104, 110]
        out = compute_price_features(_frame(closes))
        assert out["ret_5d"].iloc[5] == pytest.approx(110 / 100 - 1)

    def test_rsi_all_up_is_one_hundred(self):
        out = compute_price_features(_frame(list(range(100, 130))))
        assert out["rsi_14"].iloc[-1] == pytest.approx(100.0)

    def test_clv_is_one_when_close_at_high(self):
        df = _frame([100.0])
        df.loc[0, "high"] = 100.0
        df.loc[0, "low"] = 90.0
        out = compute_price_features(df)
        assert out["clv"].iloc[0] == pytest.approx(1.0)

    def test_clv_is_zero_when_range_is_zero(self):
        df = _frame([100.0])
        df["high"] = 100.0
        df["low"] = 100.0
        out = compute_price_features(df)
        assert out["clv"].iloc[0] == 0.0

    def test_up_days_ratio(self):
        out = compute_price_features(
            _frame([100, 101, 102, 101, 102, 103, 104, 103, 104, 105, 106])
        )
        assert 0.0 <= out["up_days"].iloc[-1] <= 1.0

    def test_all_declared_columns_present(self):
        out = compute_price_features(_frame(list(range(100, 140))))
        assert set(PRICE_FEATURES) <= set(out.columns)

    def test_does_not_mutate_input(self):
        df = _frame([100.0, 101.0])
        before = df.copy()
        compute_price_features(df)
        pd.testing.assert_frame_equal(df, before)


class TestVolatilityFeatures:
    def test_constant_close_has_zero_close_to_close_vol(self):
        out = compute_volatility_features(_frame([100.0] * 40))
        assert out["rv_20"].iloc[-1] == pytest.approx(0.0)
        assert out["gk_20"].iloc[-1] >= 0.0

    def test_flat_bar_has_zero_garman_klass(self):
        df = _frame([100.0] * 40)
        df["high"] = 100.0
        df["low"] = 100.0
        df["open"] = 100.0
        out = compute_volatility_features(df)
        assert out["gk_20"].iloc[-1] == pytest.approx(0.0)

    def test_parkinson_uses_high_low_range(self):
        df = _frame([100.0] * 30)
        df["high"] = 110.0
        df["low"] = 90.0
        out = compute_volatility_features(df)
        expected = np.sqrt(np.mean(np.log(110 / 90) ** 2) / (4 * np.log(2)))
        assert out["park_20"].iloc[-1] == pytest.approx(expected)

    def test_drawdown_is_non_positive(self):
        out = compute_volatility_features(_frame([100, 90, 80, 85, 95] * 8))
        assert (out["mdd_20"].dropna() <= 0).all()

    def test_vol_percentile_is_bounded(self):
        out = compute_volatility_features(_frame(list(range(100, 400))))
        pct = out["vol_pct_252"].dropna()
        assert not pct.empty
        assert pct.between(0, 1).all()

    def test_all_declared_columns_present(self):
        out = compute_volatility_features(_frame(list(range(100, 160))))
        assert set(VOLATILITY_FEATURES) <= set(out.columns)


class TestLiquidityFeatures:
    def test_notional_uses_contract_multiplier(self):
        df = _frame([100.0, 100.0])
        df["amount"] = 1_000_000.0
        out = compute_liquidity_features(df)
        # CU 乘数 5
        assert out["log_notional"].iloc[0] == pytest.approx(np.log1p(5_000_000))

    def test_amihud_scales_with_return(self):
        flat = compute_liquidity_features(_frame([100.0] * 30))
        jumpy = _frame([100.0] * 30)
        jumpy.loc[29, "close"] = 110.0
        a = compute_liquidity_features(flat)["amihud_20"].iloc[-1]
        b = compute_liquidity_features(jumpy)["amihud_20"].iloc[-1]
        assert b > a

    def test_handles_multiple_varieties_independently(self):
        a = _frame([100.0, 101.0], symbol="CU0.CN", variety="CU")
        b = _frame([200.0, 198.0], symbol="AL0.CN", variety="AL")
        out = compute_liquidity_features(pd.concat([a, b], ignore_index=True))
        assert out["log_notional"].notna().all()
        assert out["amihud_20"].iloc[:19].isna().all()

    def test_all_declared_columns_present(self):
        out = compute_liquidity_features(_frame(list(range(100, 140))))
        assert set(LIQUIDITY_FEATURES) <= set(out.columns)
