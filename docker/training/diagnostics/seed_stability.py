"""多种子稳定性审计（P3.2）。

在**训练集**上重训同一模型 N 个种子，观察验证集 IC 的均值/标准差/最差种子；
不读测试集、不产出模型、不参与选模型。用于回答：
「这个模型的 alpha 是稳定的，还是某个随机种子的偶然结果？」

只支持树/线性（WFA 同口径）；DL 训练太慢，直接标记 unsupported。
"""

from __future__ import annotations

import copy
import logging
import math
import time
from typing import Any

import numpy as np
import pandas as pd

from data.splits import _prepare_arrays
from model_trainers.metrics import _compute_metrics
from model_trainers.predict import _predict_with_model
from model_trainers.registry import _DL_MODEL_TYPES
from model_trainers.trainers_gbdt import (
    _train_catboost,
    _train_lgb,
    _train_linear,
    _train_xgb,
)

logger = logging.getLogger(__name__)

_SUPPORTED = {"lightgbm", "xgboost", "catboost", "linear"}
_MAX_SEEDS = 5
_MIN_SEEDS = 2
_DEFAULT_STD_THRESHOLD = 0.02


def normalize_seed_audit(raw: Any) -> dict:
    """规范化 seed_audit 配置；非法值收敛到安全默认。"""
    if not isinstance(raw, dict) or not raw.get("enabled"):
        return {"enabled": False}

    seeds_raw = raw.get("seeds")
    seeds: list[int] = []
    if isinstance(seeds_raw, list):
        for item in seeds_raw:
            try:
                seed = int(item)
            except (TypeError, ValueError):
                continue
            if 0 <= seed <= 2**31 - 1 and seed not in seeds:
                seeds.append(seed)
    if not seeds:
        base = int(raw.get("base_seed") or 42)
        n = int(raw.get("n_seeds") or 3)
        n = max(_MIN_SEEDS, min(_MAX_SEEDS, n))
        seeds = [base + i for i in range(n)]
    seeds = seeds[:_MAX_SEEDS]
    if len(seeds) < _MIN_SEEDS:
        seeds = (seeds + [seeds[0] + 1, seeds[0] + 2])[:_MIN_SEEDS]

    try:
        std_threshold = float(raw.get("std_threshold", _DEFAULT_STD_THRESHOLD))
    except (TypeError, ValueError):
        std_threshold = _DEFAULT_STD_THRESHOLD
    try:
        min_ic = float(raw.get("min_ic", 0.0))
    except (TypeError, ValueError):
        min_ic = 0.0
    try:
        max_seconds = float(raw.get("max_seconds", 1800))
    except (TypeError, ValueError):
        max_seconds = 1800.0
    return {
        "enabled": True,
        "seeds": seeds,
        "std_threshold": max(0.0, min(1.0, std_threshold)),
        "min_ic": max(-1.0, min(1.0, min_ic)),
        "max_seconds": max(30.0, min(7200.0, max_seconds)),
    }


def summarize_seed_ics(
    ics: list[float],
    *,
    std_threshold: float = _DEFAULT_STD_THRESHOLD,
    min_ic: float = 0.0,
) -> dict:
    """验证集 IC 的稳定性汇总；n<2 视为不稳定（无法判断）。"""
    vals = [float(x) for x in ics if x is not None and math.isfinite(float(x))]
    n = len(vals)
    if n == 0:
        return {
            "n": 0, "ic_mean": None, "ic_std": None, "ic_min": None,
            "ic_max": None, "positive_rate": None, "stable": False,
            "std_threshold": float(std_threshold), "min_ic": float(min_ic),
        }
    arr = np.asarray(vals, dtype=np.float64)
    std = float(arr.std(ddof=0))
    mean = float(arr.mean())
    lo = float(arr.min())
    return {
        "n": n,
        "ic_mean": round(mean, 6),
        "ic_std": round(std, 6),
        "ic_min": round(lo, 6),
        "ic_max": round(float(arr.max()), 6),
        "positive_rate": round(float((arr > 0).mean()), 4),
        "stable": bool(n >= _MIN_SEEDS and std <= float(std_threshold) and lo >= float(min_ic)),
        "std_threshold": float(std_threshold),
        "min_ic": float(min_ic),
    }


def _set_seed(cfg: dict, seed: int) -> dict:
    """深拷贝配置并写入 seed；覆盖 params 里可能已存在的固定 seed。"""
    clone = copy.deepcopy(cfg)
    clone["seed"] = int(seed)
    model = clone.setdefault("model", {})
    for key in ("params", "xgb_params", "catboost_params", "lgb_params"):
        params = model.get(key)
        if isinstance(params, dict):
            params["seed"] = int(seed)
            if key == "catboost_params":
                params["random_seed"] = int(seed)
    return clone


def run_seed_audit(
    cfg: dict,
    features: list[str],
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    *,
    prep_already_done: bool = False,
    clip_value: float | None = None,
    model_type: str | None = None,
) -> dict:
    """训练 N 个种子并汇总验证集 IC；无测试集参与。"""
    audit = normalize_seed_audit(cfg.get("seed_audit"))
    if not audit["enabled"]:
        return {"enabled": False}

    model_type = str(model_type or (cfg.get("model") or {}).get("type") or "lightgbm").strip().lower()
    if model_type not in _SUPPORTED or model_type in _DL_MODEL_TYPES:
        reason = f"model_type={model_type} 不支持多种子审计（仅树/线性）"
        logger.info("[SeedAudit] %s", reason)
        return {"enabled": True, "supported": False, "model_type": model_type, "reason": reason}

    fill_values, X_train, y_train, X_val, y_val, _fill = _prepare_arrays(
        train_df, val_df, features,
        prep_cfg={} if prep_already_done else (cfg.get("preprocessing") or {}),
        clip_value=clip_value,
    )
    if X_train.shape[0] < 100 or X_val.shape[0] < 10:
        return {
            "enabled": True, "supported": False, "model_type": model_type,
            "reason": f"样本不足 train={X_train.shape[0]} val={X_val.shape[0]}",
        }

    trainer = {
        "lightgbm": _train_lgb,
        "xgboost": _train_xgb,
        "catboost": _train_catboost,
        "linear": _train_linear,
    }[model_type]

    started = time.monotonic()
    ics: list[float] = []
    rank_ics: list[float] = []
    trials: list[dict] = []
    errors: list[dict] = []
    truncated = False
    for seed in audit["seeds"]:
        if time.monotonic() - started > audit["max_seconds"]:
            truncated = True
            logger.warning("[SeedAudit] time budget exhausted before seed=%s", seed)
            break
        try:
            clone = _set_seed(cfg, seed)
            model = trainer(clone, features, X_train, y_train, X_val, y_val)
            pred = _predict_with_model(model, _fill(val_df), model_type, features)
            m = _compute_metrics(val_df, y_val, pred)
            ic = float(m.get("ic") or 0.0)
            rank_ic = float(m.get("rank_ic") or 0.0)
            ics.append(ic)
            rank_ics.append(rank_ic)
            trials.append({"seed": seed, "ic": round(ic, 6), "rank_ic": round(rank_ic, 6)})
            logger.info("[SeedAudit] seed=%s val_ic=%.6f rank_ic=%.6f", seed, ic, rank_ic)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[SeedAudit] seed=%s failed: %s", seed, exc)
            errors.append({"seed": seed, "error": str(exc)[:300]})

    summary = summarize_seed_ics(
        ics, std_threshold=audit["std_threshold"], min_ic=audit["min_ic"]
    )
    return {
        "enabled": True,
        "supported": True,
        "model_type": model_type,
        "seeds": audit["seeds"],
        "trials": trials,
        "errors": errors,
        "truncated": truncated,
        "summary": summary,
        "rank_ic_mean": round(float(np.mean(rank_ics)), 6) if rank_ics else None,
        "elapsed_seconds": round(time.monotonic() - started, 2),
    }
