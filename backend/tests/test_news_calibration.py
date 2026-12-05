"""概率校准 / Brier / ECE / 阈值选择单测。"""

from __future__ import annotations

import numpy as np

from backend.shared.news_calibration import (
    CalibrationRegistry,
    IsotonicCalibrator,
    PlattCalibrator,
    brier_score,
    expected_calibration_error,
    select_threshold,
)


def test_brier_perfect_and_bad_predictions():
    assert brier_score([0, 1], [0, 1]) < 1e-9
    assert brier_score([0, 1], [1, 0]) > 0.99


def test_ece_is_zero_for_perfect_reliability():
    y = [0, 0, 0, 1, 1, 1]
    p = [0.1, 0.1, 0.1, 0.9, 0.9, 0.9]
    assert expected_calibration_error(y, p) >= 0.0
    assert expected_calibration_error([0, 1], [0.0, 1.0]) < 1e-4


def test_isotonic_is_monotonic_and_bounded():
    y = [0, 0, 1, 0, 1, 1]
    p = [0.1, 0.2, 0.3, 0.4, 0.5, 0.9]
    calibrator = IsotonicCalibrator().fit(y, p)
    grid = np.linspace(0.0, 1.0, 21)
    out = calibrator.predict(grid)
    assert np.all(out >= 0.0)
    assert np.all(out <= 1.0)
    assert np.all(np.diff(out) >= -1e-9)


def test_single_class_falls_back_to_constant():
    calibrator = IsotonicCalibrator().fit([1, 1, 1], [0.2, 0.5, 0.8])
    assert np.allclose(calibrator.predict([0.1, 0.9]), 1.0)


def test_platt_output_is_probability():
    calibrator = PlattCalibrator(lr=0.05, steps=300).fit(
        [0, 0, 1, 1], [0.1, 0.2, 0.8, 0.9]
    )
    out = calibrator.predict([0.05, 0.5, 0.95])
    assert np.all(out >= 0.0)
    assert np.all(out <= 1.0)


def test_select_threshold_meets_precision_target():
    y = [1, 1, 0, 0]
    p = [0.9, 0.8, 0.2, 0.1]
    chosen = select_threshold(y, p, target_precision=0.7)
    assert chosen["achieved"] is True
    assert chosen["precision"] >= 0.7
    assert chosen["threshold"] <= 0.8


def test_registry_small_sample_returns_identity():
    registry = CalibrationRegistry()
    registry.fit(("CN", "earnings", "T+1"), [0, 1], [0.2, 0.8], min_samples=50)
    out = registry.predict(("CN", "earnings", "T+1"), [0.2, 0.8])
    assert np.allclose(out, [0.2, 0.8])
