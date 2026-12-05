"""XGBoost 原生类别特征：训练写入 feature_types，推理按同一类型构建 DMatrix。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np

_REPO = Path(__file__).resolve().parents[2]
_TRAINING = _REPO / "docker" / "training"
if str(_TRAINING) not in sys.path:
    sys.path.insert(0, str(_TRAINING))
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from model_trainers import trainers_gbdt  # noqa: E402
from model_trainers.predict import _predict_with_model  # noqa: E402
from backend.shared.xgb_features import resolve_feature_types, stored_feature_types  # noqa: E402


def _data(seed: int = 1):
    rng = np.random.default_rng(seed)
    n = 240
    ind = rng.integers(0, 6, size=n).astype(np.float32)
    ind[0] = -1.0  # 缺失行业码（update_feature_parquet 的 -1 口径）
    f1 = rng.normal(size=n).astype(np.float32)
    f2 = rng.normal(size=n).astype(np.float32)
    X = np.column_stack([ind, f1, f2]).astype(np.float32)
    y = (0.4 * f1 + 0.15 * ind + rng.normal(scale=0.1, size=n)).astype(np.float32)
    return X[:180], y[:180], X[180:], y[180:]


def test_xgb_native_categorical_train_and_predict():
    Xtr, ytr, Xva, yva = _data()
    cfg = {
        "model": {
            "type": "xgboost",
            "num_boost_round": 8,
            "early_stopping_rounds": 3,
            "xgb_params": {"learning_rate": 0.1, "max_depth": 3, "verbosity": 0},
        },
        "preprocessing": {"enabled": False},
        "label": {"target_mode": "return"},
        "seed": 42,
    }
    model = trainers_gbdt._train_xgb(
        cfg, ["ind_code_l1", "f1", "f2"], Xtr, ytr, Xva, yva
    )
    raw = model.attr("qm_feature_types")
    assert raw is not None
    types = json.loads(raw)
    assert types == ["c", "q", "q"]
    assert stored_feature_types(model, ["ind_code_l1", "f1", "f2"]) == types
    pred = _predict_with_model(model, Xva, "xgboost", ["ind_code_l1", "f1", "f2"])
    assert pred.shape == (60,)
    assert np.isfinite(pred).all()


def test_xgb_categorical_can_be_disabled():
    Xtr, ytr, Xva, yva = _data(2)
    cfg = {
        "model": {
            "type": "xgboost",
            "num_boost_round": 5,
            "early_stopping_rounds": 2,
            "xgb_params": {"learning_rate": 0.1, "max_depth": 3, "verbosity": 0, "native_categorical": False},
        },
        "preprocessing": {"enabled": False},
        "label": {"target_mode": "return"},
        "seed": 42,
    }
    model = trainers_gbdt._train_xgb(
        cfg, ["ind_code_l1", "f1", "f2"], Xtr, ytr, Xva, yva
    )
    assert model.attr("qm_feature_types") is None


def test_old_xgb_model_without_attr_stays_numeric():
    class Old:
        def attr(self, name):
            return None
    assert resolve_feature_types(Old(), ["ind_code_l1", "f1"]) == ["q", "q"]
