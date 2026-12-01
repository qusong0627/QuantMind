"""P0-2 目标模式指标：分类/分位数口径。"""

from __future__ import annotations

import numpy as np
import pytest

from backend.scripts.eval.target_metrics import (
    classification_stats,
    quantile_stats,
    resolve_target_mode,
    segment_classification_auc,
)


def _classification_panel(days: int = 8, n: int = 60, seed: int = 7):
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(days):
        y = rng.integers(0, 2, n)
        # 概率与标签同向但带噪声 → AUC 应显著 >0.5
        p = np.clip(0.5 + 0.35 * (2 * y - 1) + rng.normal(0, 0.10, n), 0.01, 0.99)
        rows.append((p, y, np.full(n, f"2026-01-{d + 1:02d}")))
    return (
        np.concatenate([r[0] for r in rows]),
        np.concatenate([r[1] for r in rows]),
        np.concatenate([r[2] for r in rows]),
    )


@pytest.mark.unit
def test_resolve_target_mode_precedence():
    assert resolve_target_mode({"target_spec": {"mode": "classification"}}) == "classification"
    assert resolve_target_mode({"target_mode": "classification"}) == "classification"
    assert resolve_target_mode({"prediction_mode": "quantile"}) == "quantile"
    assert resolve_target_mode({}) == "regression"


@pytest.mark.unit
def test_classification_stats_detects_signal():
    p, y, d = _classification_panel()
    stats = classification_stats(p, y, d)
    assert stats["sufficient"] is True
    assert stats["auc"] > 0.6
    assert stats["brier_skill"] > 0
    assert stats["lift"] > 1.0
    assert stats["precision_top"] > stats["base_rate"]


@pytest.mark.unit
def test_classification_rejects_non_binary_labels():
    p, y, d = _classification_panel()
    stats = classification_stats(p, y * 3 + 1, d)
    assert stats["sufficient"] is False
    assert "0/1" in stats["reason"]


@pytest.mark.unit
def test_classification_out_of_range_counted_not_clipped():
    p, y, d = _classification_panel()
    p2 = p.copy()
    p2[:5] = 2.5
    stats = classification_stats(p2, y, d)
    assert stats["n_out_of_range"] == 5
    assert stats["n_rows"] == p.size - 5


@pytest.mark.unit
def test_segment_auc_marks_broken_segment():
    p, y, d = _classification_panel(days=10)
    seg = np.where(d < "2026-01-06", "s1", "s2")
    # 第二段把预测反向 → AUC <=0.5，应列入 broken
    p_bad = p.copy()
    p_bad[d >= "2026-01-06"] = 1.0 - p_bad[d >= "2026-01-06"]
    stats = segment_classification_auc(p_bad, y, d, seg)
    assert stats["sufficient"] is True
    assert "s2" in stats["broken_segments"]


@pytest.mark.unit
def test_quantile_stats_pinball_and_coverage():
    rng = np.random.default_rng(3)
    y = rng.normal(0.02, 0.03, 400)
    dates = np.repeat([f"2026-02-{i:02d}" for i in range(1, 9)], 50)
    pred = np.full_like(y, np.quantile(y, 0.5))
    stats = quantile_stats(pred, y, dates, alpha=0.5)
    assert stats["sufficient"] is True
    assert stats["coverage"] == pytest.approx(0.5, abs=0.08)
    assert stats["pinball_skill"] == pytest.approx(0.0, abs=0.02)
