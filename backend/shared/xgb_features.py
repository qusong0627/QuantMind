"""XGBoost 原生类别特征：训练/推理共用 feature_types 解析。

训练器把 ``feature_types`` 写进 Booster 属性 ``qm_feature_types``（JSON 数组，
'q' 连续 / 'c' 类别）。推理端不需要 metadata 透传，直接读 Booster 属性，
保证「训练用了 categorical、推理却按数值序数」的错位不会发生。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

CATEGORICAL_FEATURES = ("ind_code_l1", "ind_code_l2")


def infer_feature_types(feature_names: Sequence[str]) -> list[str]:
    wanted = set(CATEGORICAL_FEATURES)
    return ["c" if str(name) in wanted else "q" for name in feature_names]


def stored_feature_types(model: Any, feature_names: Sequence[str]) -> list[str] | None:
    """读 Booster 属性；缺失/长度不符/非法字符时返回 None（旧模型）。"""
    try:
        raw = model.attr("qm_feature_types")
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        types = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(types, list) or len(types) != len(feature_names):
        return None
    out = [str(t) for t in types]
    if any(t not in ("q", "c") for t in out):
        return None
    return out


def resolve_feature_types(model: Any, feature_names: Sequence[str]) -> list[str]:
    """只用 Booster 属性；旧模型无属性时全部按连续特征（保持旧推理口径）。"""
    return stored_feature_types(model, feature_names) or ["q"] * len(feature_names)


def has_categorical(feature_types: Sequence[str] | None) -> bool:
    return bool(feature_types) and "c" in feature_types


def sanitize_categorical(x: Any, feature_types: Sequence[str]):
    """XGBoost categorical 不接受负数编码；统一转 NaN（缺失）。"""
    if "c" not in feature_types:
        return x
    try:
        out = x.copy()
    except Exception:
        import numpy as np
        out = np.array(x, copy=True)
    for i, t in enumerate(feature_types):
        if t != "c":
            continue
        try:
            if hasattr(out, "iloc"):
                out.iloc[:, i] = out.iloc[:, i].where(out.iloc[:, i] >= 0)
            else:
                import numpy as np
                col = np.asarray(out[:, i], dtype=float)
                col[col < 0] = np.nan
                out[:, i] = col
        except Exception:
            continue
    return out


def xgb_dmatrix(x: Any, feature_names: Sequence[str] | None, model: Any):
    """按 Booster 属性构建 DMatrix；无类别列返回普通 DMatrix。"""
    import xgboost as xgb

    if not feature_names:
        feature_names = list(getattr(model, "feature_names", None) or [])
    types = resolve_feature_types(model, feature_names)
    if "c" in types:
        x = sanitize_categorical(x, types)
    if has_categorical(types):
        return xgb.DMatrix(
            x,
            feature_names=list(feature_names) or None,
            feature_types=types,
            enable_categorical=True,
        )
    return xgb.DMatrix(x, feature_names=list(feature_names) or None)


def xgb_predict(
    model: Any,
    x: Any,
    feature_names: Sequence[str],
    *,
    iteration_range: tuple[int, int] | None = None,
):
    """统一 XGBoost 预测；类别模型必须走 DMatrix。"""
    dmat = xgb_dmatrix(x, feature_names, model)
    if iteration_range:
        return model.predict(dmat, iteration_range=iteration_range)
    return model.predict(dmat)
