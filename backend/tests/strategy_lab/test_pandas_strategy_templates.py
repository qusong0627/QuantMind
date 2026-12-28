"""Unit tests for all 8 long-only Pandas TopK strategy policy helpers."""

from __future__ import annotations

import math

import pytest

from backend.services.engine.strategy_lab.engine.topk_policies import (
    SUPPORTED_LONG_ONLY_TEMPLATES,
    DynamicExposureController,
    blend_momentum_scores,
    compute_score_weights,
    filter_symbols_by_fundamentals,
    find_stoploss_takeprofit_exits,
)


def test_supported_long_only_templates_covers_all_eight() -> None:
    assert SUPPORTED_LONG_ONLY_TEMPLATES == {
        "standard_topk",
        "adaptive_drift",
        "score_weighted",
        "alpha_cross_section",
        "stoploss_topk",
        "momentum_fusion",
        "value_growth",
        "dynamic_exposure_topk",
    }


def test_compute_score_weights_normalizes_and_caps() -> None:
    scores = {"A": 10.0, "B": 1.0, "C": 1.0, "D": -1.0}
    weights = compute_score_weights(
        scores, ["A", "B", "C", "D"], topk=4, min_score=0.0, max_weight=0.6
    )
    assert "D" not in weights
    assert weights["A"] == pytest.approx(0.6)
    assert weights["B"] == pytest.approx(0.2)
    assert weights["C"] == pytest.approx(0.2)
    assert sum(weights.values()) == pytest.approx(1.0)


def test_find_stoploss_takeprofit_exits() -> None:
    holdings = {"A": (100, 1000.0), "B": (100, 1000.0), "C": (100, 1000.0)}
    prices = {"A": 9.1, "B": 11.6, "C": 10.2}
    exits = find_stoploss_takeprofit_exits(
        holdings, prices, stop_loss=-0.08, take_profit=0.15
    )
    assert exits == [("A", "stop_loss"), ("B", "take_profit")]


def test_blend_momentum_scores_zscore_order() -> None:
    base = {"A": 0.1, "B": 0.2, "C": 0.3}
    mom = {"A": 0.50, "B": 0.0, "C": -0.50}
    blended = blend_momentum_scores(base, mom, momentum_weight=2.0)
    assert blended["A"] > blended["B"] > blended["C"]


def test_filter_symbols_by_fundamentals_pit_bounds() -> None:
    rows = {
        "GOOD": {
            "total_mv": 1e10,
            "circ_mv": 5e9,
            "pe_ttm": 15.0,
            "pb": 2.0,
            "ps_ttm": 3.0,
            "net_profit_ttm": 1e8,
            "revenue_ttm": 1e9,
        },
        "EXPENSIVE": {"total_mv": 1e10, "pe_ttm": 50.0, "pb": 2.0},
        "MISSING": {},
    }
    kept = filter_symbols_by_fundamentals(
        ["GOOD", "EXPENSIVE", "MISSING"],
        rows,
        f_total_mv_min=1e9,
        f_pe_ttm_min=0.0,
        f_pe_ttm_max=25.0,
        f_pb_max=3.5,
    )
    assert kept == ["GOOD"]


def test_dynamic_exposure_three_gates_and_hysteresis() -> None:
    ctrl = DynamicExposureController(
        exposure_threshold=0.0,
        low_exposure=0.5,
        exposure_min_history=5,
        vol_window=5,
        target_vol=0.18,
        vol_floor=0.3,
        brake_dd=0.08,
        brake_exp=0.3,
        brake_release=0.05,
    )
    # Normal equity, positive signal, low vol -> 1.0
    calm_idx = [100.0 + i * 0.05 for i in range(10)]
    exp, meta = ctrl.compute_exposure(
        mean_signal=0.5, index_closes=calm_idx, current_equity=1_000_000.0
    )
    assert exp == pytest.approx(1.0)
    assert meta["brake_active"] is False

    # Drawdown 10% triggers brake -> 0.3
    exp, meta = ctrl.compute_exposure(
        mean_signal=0.5, index_closes=calm_idx, current_equity=900_000.0
    )
    assert exp == pytest.approx(0.3)
    assert meta["brake_active"] is True

    # Drawdown recovers to 6% (> release 5%) -> brake stays active (hysteresis)
    exp, meta = ctrl.compute_exposure(
        mean_signal=0.5, index_closes=calm_idx, current_equity=940_000.0
    )
    assert exp == pytest.approx(0.3)
    assert meta["brake_active"] is True

    # Drawdown recovers to 4% (<= release 5%) -> brake released
    exp, meta = ctrl.compute_exposure(
        mean_signal=0.5, index_closes=calm_idx, current_equity=960_000.0
    )
    assert math.isclose(exp, 1.0)
    assert meta["brake_active"] is False
