"""前视标签与数据集自检。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backend.shared.futures_factors.labels import compute_forward_labels
from backend.shared.futures_factors.verify import verify_factor_panel


def _price_frame(closes, symbol="CU0.CN", variety="CU") -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": symbol,
            "variety": variety,
            "time": pd.bdate_range("2026-01-05", periods=len(closes)),
            "close": closes,
        }
    )


class TestForwardLabels:
    def test_one_day_label_skips_execution_day(self):
        out = compute_forward_labels(_price_frame(list(range(100, 107))), horizons=(1,))
        # t0 执行价 = close1 = 101，未来价 = close2 = 102
        assert out["fwd_ret_1d"].iloc[0] == pytest.approx(102 / 101 - 1)

    def test_three_day_label(self):
        out = compute_forward_labels(_price_frame(list(range(100, 107))), horizons=(3,))
        assert out["fwd_ret_3d"].iloc[0] == pytest.approx(104 / 101 - 1)

    def test_tail_rows_are_nan(self):
        out = compute_forward_labels(_price_frame(list(range(100, 107))), horizons=(1,))
        assert out["fwd_ret_1d"].iloc[-1] != out["fwd_ret_1d"].iloc[-1]
        assert out["fwd_ret_1d"].iloc[-2] != out["fwd_ret_1d"].iloc[-2]

    def test_cross_sectional_label_is_demeaned(self):
        a = _price_frame([100, 110, 121], symbol="CU0.CN", variety="CU")
        b = _price_frame([100, 120, 144], symbol="AL0.CN", variety="AL")
        out = compute_forward_labels(pd.concat([a, b]), horizons=(1,))
        first_day = out[out["time"] == out["time"].min()].set_index("symbol")
        assert first_day.loc["CU0.CN", "fwd_ret_1d"] == pytest.approx(0.10)
        assert first_day.loc["AL0.CN", "fwd_ret_1d"] == pytest.approx(0.20)
        assert first_day.loc["CU0.CN", "fwd_xs_1d"] == pytest.approx(-0.05)
        assert first_day.loc["AL0.CN", "fwd_xs_1d"] == pytest.approx(0.05)

    def test_does_not_mutate_input(self):
        df = _price_frame(list(range(100, 107)))
        before = df.copy()
        compute_forward_labels(df, horizons=(1,))
        pd.testing.assert_frame_equal(df, before)

    def test_rejects_missing_close(self):
        with pytest.raises(ValueError, match="close"):
            compute_forward_labels(pd.DataFrame({"symbol": ["CU0.CN"]}))


class TestVerifyFactorPanel:
    def _clean(self):
        return pd.DataFrame(
            {
                "symbol": ["CU0.CN"] * 5,
                "date": pd.bdate_range("2026-01-05", periods=5),
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 1000.0,
                "amount": 101000.0,
                "feat_a": [1.0, 2.0, 3.0, 4.0, 5.0],
                "feat_b": [0.1, 0.2, 0.3, 0.4, 0.5],
            }
        )

    def test_clean_panel_passes(self):
        report = verify_factor_panel(self._clean(), ["feat_a", "feat_b"])
        assert report["ok"] is True
        assert report["issues"] == []
        assert report["rows"] == 5
        assert report["coverage"]["feat_a"] == 1.0

    def test_duplicate_keys_fail(self):
        df = pd.concat([self._clean(), self._clean().iloc[[0]]], ignore_index=True)
        report = verify_factor_panel(df, ["feat_a"])
        assert report["ok"] is False
        assert report["duplicate_keys"] == 1

    def test_infinite_values_fail(self):
        df = self._clean()
        df.loc[0, "feat_a"] = np.inf
        report = verify_factor_panel(df, ["feat_a"])
        assert report["ok"] is False
        assert report["infinite_columns"]["feat_a"] == 1

    def test_constant_column_is_warning_not_failure(self):
        df = self._clean()
        df["feat_const"] = 1.0
        report = verify_factor_panel(df, ["feat_a", "feat_const"])
        assert report["ok"] is True
        assert "feat_const" in report["constant_columns"]
        assert "feat_const" in report["warnings"]

    def test_missing_column_fails(self):
        report = verify_factor_panel(self._clean(), ["feat_a", "nope"])
        assert report["ok"] is False
        assert "nope" in report["missing_columns"]

    def test_ohlc_violation_fails(self):
        df = self._clean()
        df.loc[0, "high"] = 90.0
        report = verify_factor_panel(df, ["feat_a"])
        assert report["ok"] is False
        assert report["ohlc_violations"] == 1

    def test_label_leakage_heuristic(self):
        df = self._clean()
        df["fwd_ret_1d"] = [0.01, 0.02, 0.03, 0.04, 0.05]
        df["feat_a"] = df["fwd_ret_1d"]
        report = verify_factor_panel(df, ["feat_a"], future_col="fwd_ret_1d")
        assert report["label_corr_max"] == pytest.approx(1.0)
        assert report["ok"] is False
        assert any("label" in issue for issue in report["issues"])
