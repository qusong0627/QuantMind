"""P3.3 Optuna purged walk-forward CV 的机构级验证。"""

from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path

import numpy as np
import pandas as pd

_REPO = Path(__file__).resolve().parents[2]
_TRAINING = _REPO / "docker" / "training"
if str(_TRAINING) not in sys.path:
    sys.path.insert(0, str(_TRAINING))

_PATH = _TRAINING / "diagnostics" / "hpo_cv.py"
_spec = importlib.util.spec_from_file_location("qm_hpo_cv", _PATH)
hpo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hpo)


def test_normalize_hpo_cfg_clamps_and_allows_metrics():
    cfg = hpo.normalize_hpo_cfg({
        "enabled": True, "n_trials": 999, "cv_folds": 99,
        "timeout_seconds": 99999, "metric": "bogus", "sampler_seed": 7,
    })
    assert cfg["n_trials"] == 100
    assert cfg["cv_folds"] == 6
    assert cfg["timeout_seconds"] == 7200
    assert cfg["metric"] == "rank_ic"
    assert cfg["sampler_seed"] == 7
    assert hpo.normalize_hpo_cfg({"enabled": False}) == {"enabled": False}


def test_purged_folds_have_no_overlap_and_embargo():
    dates = pd.bdate_range("2024-01-02", periods=90)
    folds = hpo.build_purged_walk_forward_folds(dates, n_folds=3, embargo_days=11)
    assert len(folds) >= 2
    for fold in folds:
        assert fold["train_dates"].max() < fold["val_dates"].min()
        # 用交易日位置量化 embargo：train_end 到 val_start 至少 11 个交易日
        pos_train_end = dates.get_loc(fold["train_dates"].max())
        pos_val_start = dates.get_loc(fold["val_dates"].min())
        assert pos_val_start - pos_train_end >= 11
        assert set(fold["train_dates"]).isdisjoint(set(fold["val_dates"]))


def test_purged_folds_insufficient_data_returns_empty():
    assert hpo.build_purged_walk_forward_folds(pd.bdate_range("2024-01-02", periods=5), n_folds=3) == []


def test_hpo_entrypoint_has_no_val_or_test_argument():
    params = inspect.signature(hpo.run_tree_hpo).parameters
    assert "train_df" in params
    assert "val_df" not in params
    assert "test_df" not in params


def _frame(n_days: int, n_symbols: int, seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-02", periods=n_days)
    rows = []
    for d in dates:
        for s in range(n_symbols):
            x1 = rng.normal()
            x2 = rng.normal()
            rows.append({
                "symbol": f"S{s:03d}",
                "trade_date": d,
                "f1": x1,
                "f2": x2,
                "f3": rng.normal(),
                "label": 0.3 * x1 - 0.1 * x2 + rng.normal(scale=0.05),
            })
    return pd.DataFrame(rows)


def test_run_tree_hpo_lightgbm_synthetic_purged_cv():
    train = _frame(100, 20, 11)
    cfg = {
        "model": {
            "type": "lightgbm",
            "num_boost_round": 10,
            "early_stopping_rounds": 5,
            "params": {"learning_rate": 0.1, "num_leaves": 7, "verbose": -1},
        },
        "preprocessing": {"enabled": False},
        "label": {"target_horizon_days": 10},
        "optuna": {
            "enabled": True, "n_trials": 5, "cv_folds": 2,
            "timeout_seconds": 60, "metric": "rank_ic",
        },
    }
    report = hpo.run_tree_hpo(cfg, "lightgbm", ["f1", "f2", "f3"], train)
    assert report["enabled"] is True
    assert report["supported"] is True
    assert report["objective"] == "purged_cv_rank_ic"
    assert report["cv_folds"] >= 2
    assert report["val_test_used"] is False
    assert report["completed_trials"] >= 1
    assert "min_data_in_leaf" in report["best_params"]
