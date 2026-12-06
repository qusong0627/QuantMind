"""strict_report 落库前的 JSON 清洗：NaN/Inf 必须变 None。

2026-12-06 实测：空窗口指标 NaN 直接 CAST JSONB 会抛
``Token "NaN" is invalid``，报告永远停在 running。
"""

from __future__ import annotations

import math

import numpy as np

from backend.services.engine.training.strict_eval_service import _json_safe


def test_json_safe_replaces_nan_and_inf_recursively():
    payload = {
        "ok": 1.5,
        "nan": float("nan"),
        "inf": float("inf"),
        "np_nan": np.float32("nan"),
        "nested": [1.0, float("-inf"), {"x": np.float64("nan")}],
        "flag": True,
    }

    out = _json_safe(payload)

    assert out["ok"] == 1.5
    assert out["nan"] is None
    assert out["inf"] is None
    assert out["np_nan"] is None
    assert out["nested"][0] == 1.0
    assert out["nested"][1] is None
    assert out["nested"][2]["x"] is None
    assert out["flag"] is True


def test_json_safe_keeps_finite_values():
    assert _json_safe(0.0) == 0.0
    assert _json_safe(-1.25) == -1.25
    assert _json_safe({"a": [1, 2]}) == {"a": [1, 2]}
    assert not math.isnan(_json_safe(0.0))
