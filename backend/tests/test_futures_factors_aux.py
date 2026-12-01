"""基差、库存、仓单、会员持仓因子。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backend.shared.futures_factors.basis import BASIS_FEATURES, compute_basis_features
from backend.shared.futures_factors.inventory import (
    INVENTORY_FEATURES,
    WAREHOUSE_FEATURES,
    compute_inventory_features,
    compute_warehouse_features,
)
from backend.shared.futures_factors.positioning import (
    POSITION_FEATURES,
    compute_position_features,
)


def _dates(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2025-01-06", periods=n)


class TestBasis:
    def test_curve_uses_dominant_minus_near(self):
        df = pd.DataFrame(
            {
                "variety": ["CU", "CU"],
                "time": _dates(2),
                "spot_price": [1000.0, 1000.0],
                "near_basis": [5.0, 10.0],
                "dom_basis": [10.0, 20.0],
                "near_basis_rate": [0.005, 0.010],
                "dom_basis_rate": [0.010, 0.020],
            }
        )
        out = compute_basis_features(df).sort_values("time")
        assert out["basis_dom"].iloc[0] == pytest.approx(0.01)
        assert out["basis_curve"].iloc[0] == pytest.approx(0.005)
        assert out["basis_chg_1"].iloc[1] == pytest.approx(0.01)

    def test_all_declared_columns_present(self):
        df = pd.DataFrame(
            {
                "variety": ["CU"] * 25,
                "time": _dates(25),
                "spot_price": 1000.0,
                "near_basis": 5.0,
                "dom_basis": 10.0,
                "near_basis_rate": 0.005,
                "dom_basis_rate": 0.01,
            }
        )
        out = compute_basis_features(df)
        assert set(BASIS_FEATURES) <= set(out.columns)

    def test_empty_input(self):
        out = compute_basis_features(pd.DataFrame())
        assert list(out.columns) == ["variety", "time", *BASIS_FEATURES]


class TestInventory:
    def _frame(self, n=30):
        return pd.DataFrame(
            {
                "variety": ["CU"] * n,
                "time": _dates(n),
                "inventory": np.arange(100.0, 100.0 + n),
            }
        )

    def test_lags_by_one_row(self):
        out = compute_inventory_features(self._frame(5)).sort_values("time")
        # 第 2 行看到的是第 1 行库存
        assert out["inventory"].iloc[1] == pytest.approx(np.log1p(100.0))
        assert out["inventory"].iloc[0] != out["inventory"].iloc[0]  # NaN

    def test_changes_after_lag(self):
        out = compute_inventory_features(self._frame(6)).sort_values("time")
        # 第 3 行 = 原始第 2 行 / 原始第 1 行 - 1
        assert out["inv_chg_1"].iloc[2] == pytest.approx(101 / 100 - 1)

    def test_handles_zero_inventory(self):
        df = self._frame(10)
        df.loc[3, "inventory"] = 0.0
        out = compute_inventory_features(df)
        assert np.isfinite(out["inventory"].dropna()).all()

    def test_all_declared_columns_present(self):
        out = compute_inventory_features(self._frame(30))
        assert set(INVENTORY_FEATURES) <= set(out.columns)


class TestWarehouse:
    def test_lag_and_aggregation(self):
        df = pd.DataFrame(
            {
                "variety": ["CU"] * 5,
                "time": _dates(5),
                "receipt_qty": [100.0, 110.0, 120.0, 130.0, 140.0],
            }
        )
        out = compute_warehouse_features(df).sort_values("time")
        assert out["wh_qty"].iloc[1] == pytest.approx(np.log1p(100.0))
        assert out["wh_chg_1"].iloc[2] == pytest.approx(110 / 100 - 1)

    def test_all_declared_columns_present(self):
        df = pd.DataFrame(
            {
                "variety": ["CU"] * 30,
                "time": _dates(30),
                "receipt_qty": np.arange(100.0, 130.0),
            }
        )
        out = compute_warehouse_features(df)
        assert set(WAREHOUSE_FEATURES) <= set(out.columns)


class TestPositioning:
    def _frame(self):
        rows = []
        for day, (long_size, short_size) in enumerate(
            [(600.0, 400.0), (800.0, 200.0), (700.0, 300.0)]
        ):
            time = _dates(3)[day]
            rows.append(("CU", time, "long", 1, "甲", long_size))
            rows.append(("CU", time, "short", 1, "乙", short_size))
        return pd.DataFrame(
            rows, columns=["variety", "time", "side", "rank", "member", "size"]
        )

    def test_net_and_long_short_ratio(self):
        out = compute_position_features(self._frame()).sort_values("time")
        assert out["member_net_ratio"].iloc[1] == pytest.approx(0.2)
        assert out["member_ls_ratio"].iloc[1] == pytest.approx(1.5)

    def test_lags_by_one_row(self):
        out = compute_position_features(self._frame()).sort_values("time")
        # 第 3 行看到第 2 天（净多 0.6）
        assert out["member_net_ratio"].iloc[2] == pytest.approx(0.6)
        assert out["member_net_chg_1"].iloc[2] == pytest.approx(0.4)

    def test_hhi_and_concentration(self):
        out = compute_position_features(self._frame()).sort_values("time")
        # 两行 600/400，总 1000：HHI = 0.36 + 0.16
        assert out["member_hhi"].iloc[1] == pytest.approx(0.52)
        assert out["member_top5_conc"].iloc[1] == pytest.approx(1.0)

    def test_all_declared_columns_present(self):
        out = compute_position_features(self._frame())
        assert set(POSITION_FEATURES) <= set(out.columns)
