"""分类树模型类别权重：top-tail 20% 正类不应被多数类淹没。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np

_REPO = Path(__file__).resolve().parents[2]
_TRAINING = _REPO / "docker" / "training"
if str(_TRAINING) not in sys.path:
    sys.path.insert(0, str(_TRAINING))

_PATH = _TRAINING / "model_trainers" / "trainers_gbdt.py"
_spec = importlib.util.spec_from_file_location("qm_trainers_gbdt_weights", _PATH)
gbdt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gbdt)


def test_pos_weight_imbalanced():
    y = np.array([0, 0, 0, 0, 1, 0, 0, 0, 0, 1], dtype=float)
    assert abs(gbdt._classification_pos_weight(y) - 4.0) < 1e-9


def test_pos_weight_balanced_and_degenerate():
    assert gbdt._classification_pos_weight(np.array([0, 1, 0, 1], dtype=float)) == 1.0
    assert gbdt._classification_pos_weight(np.zeros(5)) == 1.0
    assert gbdt._classification_pos_weight(np.ones(5)) == 1.0
    assert gbdt._classification_pos_weight(np.array([np.nan, 0, 1])) == 1.0


def test_pos_weight_respects_sample_weight():
    y = np.array([0, 0, 0, 1], dtype=float)
    w = np.array([1.0, 1.0, 1.0, 2.0])
    # 负类权重 3 / 正类权重 2 = 1.5
    assert abs(gbdt._classification_pos_weight(y, (w, None)) - 1.5) < 1e-9
