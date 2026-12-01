"""因子面板编排：列契约、辅助数据缺失与可得性标记。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backend.shared.futures_factors.compute import compute_factor_panel
from backend.shared.futures_factors.registry import (
    FEATURE_COLS,
    FLAG_COLS,
    ID_COLS,
    OHLCV_COLS,
)

N_DAYS = 45


def _days() -> pd.DatetimeIndex:
    return pd.bdate_range("2025-01-02", periods=N_DAYS)


def _main() -> pd.DataFrame:
    frames = []
    for symbol, base in (("CU0.CN", 70000.0), ("AL0.CN", 20000.0)):
        for i, day in enumerate(_days()):
            close = base + i * 10.0
            frames.append(
                {
                    "symbol": symbol,
                    "time": day,
                    "open": close - 5.0,
                    "high": close + 15.0,
                    "low": close - 15.0,
                    "close": close,
                    "volume": 1000.0 + i,
                    "amount": (1000.0 + i) * close,
                }
            )
    return pd.DataFrame(frames)


def _contracts(start_index: int = 0) -> pd.DataFrame:
    frames = []
    for variety, base in (("CU", 70000.0), ("AL", 20000.0)):
        for i, day in enumerate(_days()):
            if i < start_index:
                continue
            near = f"{variety}2606.CN"
            far = f"{variety}2609.CN"
            frames.append(
                {
                    "symbol": near,
                    "time": day,
                    "open": base + i * 10.0 - 5.0,
                    "high": base + i * 10.0 + 15.0,
                    "low": base + i * 10.0 - 15.0,
                    "close": base + i * 10.0,
                    "volume": 800.0,
                    "amount": 800.0 * (base + i * 10.0),
                    "open_interest": 1000.0 + i,
                    "last_trade_date": pd.Timestamp("2026-06-10"),
                    "contract_year": 2026,
                    "contract_month": 6,
                    "variety": variety,
                }
            )
            frames.append(
                {
                    "symbol": far,
                    "time": day,
                    "open": base + i * 10.0 + 90.0,
                    "high": base + i * 10.0 + 110.0,
                    "low": base + i * 10.0 + 70.0,
                    "close": base + i * 10.0 + 100.0,
                    "volume": 400.0,
                    "amount": 400.0 * (base + i * 10.0 + 100.0),
                    "open_interest": 500.0,
                    "last_trade_date": pd.Timestamp("2026-09-10"),
                    "contract_year": 2026,
                    "contract_month": 9,
                    "variety": variety,
                }
            )
    return pd.DataFrame(frames)


def _basis() -> pd.DataFrame:
    rows = []
    for variety in ("CU", "AL"):
        for i, day in enumerate(_days()):
            rows.append(
                {
                    "variety": variety,
                    "time": day,
                    "dom_basis_rate": 0.01 + i * 0.0001,
                    "near_basis_rate": 0.005 + i * 0.0001,
                    "dom_basis": 10.0 + i,
                    "near_basis": 5.0 + i,
                    "spot_price": 1000.0,
                }
            )
    return pd.DataFrame(rows)


def _inventory() -> pd.DataFrame:
    rows = []
    for variety in ("CU", "AL"):
        for i, day in enumerate(_days()):
            rows.append(
                {"variety": variety, "time": day, "inventory": 5000.0 + i * 100}
            )
    return pd.DataFrame(rows)


def _warehouse() -> pd.DataFrame:
    rows = []
    for variety in ("CU", "AL"):
        for i, day in enumerate(_days()):
            rows.append(
                {"variety": variety, "time": day, "receipt_qty": 3000.0 + i * 50}
            )
    return pd.DataFrame(rows)


def _positions() -> pd.DataFrame:
    rows = []
    for variety in ("CU", "AL"):
        for i, day in enumerate(_days()):
            rows.append(
                {"variety": variety, "time": day, "side": "long", "size": 1000.0 + i}
            )
            rows.append(
                {"variety": variety, "time": day, "side": "short", "size": 900.0 + i}
            )
    return pd.DataFrame(rows)


def _full_panel():
    return compute_factor_panel(
        _main(),
        contracts=_contracts(),
        spot_basis=_basis(),
        inventory=_inventory(),
        warehouse=_warehouse(),
        member_positions=_positions(),
    )


EXPECTED_COLUMNS = ["symbol", "date", "time", "dt", *OHLCV_COLS, *FEATURE_COLS]


class TestComputeFactorPanel:
    def test_output_has_exact_column_contract(self):
        out = _full_panel()
        assert list(out.columns) == EXPECTED_COLUMNS
        assert set(ID_COLS) <= set(out.columns)
        assert set(FLAG_COLS) <= set(out.columns)

    def test_one_row_per_symbol_day(self):
        out = _full_panel()
        assert len(out) == 2 * N_DAYS
        assert not out.duplicated(["symbol", "date"]).any()

    def test_date_time_dt_alignment(self):
        out = _full_panel()
        assert (out["date"] == out["time"]).all()
        assert out["dt"].iloc[0] == out["date"].iloc[0].strftime("%Y%m%d")
        assert out["dt"].str.len().eq(8).all()

    def test_feature_values_are_numeric(self):
        out = _full_panel()
        for col in FEATURE_COLS:
            assert pd.api.types.is_numeric_dtype(out[col]), col
        assert np.isfinite(out["ret_1d"].dropna()).all()

    def test_aux_flags_are_one_when_sources_present(self):
        out = _full_panel()
        for flag in ("meta_has_oi", "meta_has_term", "meta_has_basis"):
            assert out[flag].eq(1.0).all(), flag
        # 库存/仓单/会员持仓都在收盘后公布，统一后移一日，每个品种首日为空
        for flag in ("meta_has_inventory", "meta_has_warehouse", "meta_has_position"):
            for _, group in out.groupby("symbol"):
                assert group[flag].iloc[0] == 0.0, flag
                assert group[flag].iloc[1:].eq(1.0).all(), flag

    def test_tradable_flag(self):
        out = _full_panel()
        assert out["meta_tradable"].eq(1.0).all()

    def test_roll_adjustment_flag_and_roll_flag_present(self):
        out = _full_panel()
        assert out["meta_roll_adjusted"].eq(1.0).all()
        assert "roll_flag" in out.columns
        # 合成数据未换月
        assert out["roll_flag"].eq(0.0).all()

    def test_main_only_still_emits_full_contract(self):
        out = compute_factor_panel(_main())
        assert list(out.columns) == EXPECTED_COLUMNS
        assert out["meta_has_oi"].eq(0.0).all()
        assert out["meta_has_position"].eq(0.0).all()
        assert out["meta_roll_adjusted"].eq(0.0).all()
        assert np.isfinite(out["ret_1d"].dropna()).all()

    def test_empty_aux_frames_do_not_break(self):
        out = compute_factor_panel(
            _main(),
            contracts=pd.DataFrame(),
            spot_basis=pd.DataFrame(),
            inventory=pd.DataFrame(),
            warehouse=pd.DataFrame(),
            member_positions=pd.DataFrame(),
        )
        assert list(out.columns) == EXPECTED_COLUMNS
        assert out["meta_has_basis"].eq(0.0).all()

    def test_late_contract_history_marks_missing_oi(self):
        out = compute_factor_panel(
            _main(), contracts=_contracts(start_index=10)
        ).sort_values(["symbol", "date"])
        first = out[out["symbol"] == "CU0.CN"].head(10)
        assert first["meta_has_oi"].eq(0.0).all()
        assert first["oi_total"].isna().all()
        later = out[out["symbol"] == "CU0.CN"].iloc[10:]
        assert later["meta_has_oi"].eq(1.0).all()

    def test_does_not_mutate_inputs(self):
        main = _main()
        contracts = _contracts()
        before_main = main.copy()
        before_contracts = contracts.copy()
        compute_factor_panel(main, contracts=contracts)
        pd.testing.assert_frame_equal(main, before_main)
        pd.testing.assert_frame_equal(contracts, before_contracts)

    def test_rejects_missing_main_columns(self):
        with pytest.raises(ValueError, match="daily_forward|缺少列"):
            compute_factor_panel(pd.DataFrame({"symbol": ["CU0.CN"]}))

    def test_no_label_columns_leak_into_panel(self):
        out = _full_panel()
        assert not [c for c in out.columns if c.startswith("fwd_")]

    def test_sorted_by_symbol_then_date(self):
        out = _full_panel()
        expected = out.sort_values(["symbol", "date"]).reset_index(drop=True)
        pd.testing.assert_frame_equal(out, expected)
