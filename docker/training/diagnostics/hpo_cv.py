"""P3.3 Optuna 自动调参（机构口径）。

关键纪律：
- 目标函数只用**训练段内部的 purged walk-forward CV**；
- 验证集/测试集不参与搜索、不参与早停；
- embargo = target_horizon + execution_lag，训练只用验证块之前的日期；
- 最终模型仍用原 train/val 流程训练，测试集只在最终报告出现一次。

仅支持树模型（LightGBM / XGBoost / CatBoost）；DL 搜索成本过高，直接跳过。
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any

import numpy as np
import pandas as pd

from data.splits import _EXECUTION_LAG_DAYS, _prepare_arrays
from model_trainers.metrics import _compute_metrics
from model_trainers.predict import _predict_with_model
from model_trainers.trainers_gbdt import _train_catboost, _train_lgb, _train_xgb

logger = logging.getLogger(__name__)

_SPACE_VERSION = "a_share_purged_cv_v1"
_TREE_MODELS = {"lightgbm", "xgboost", "catboost"}
_METRICS = {"rank_ic", "ic", "rank_icir", "auc"}


def normalize_hpo_cfg(raw: Any) -> dict:
    """规范化 optuna 配置；不合法值收敛到保守默认。"""
    if not isinstance(raw, dict) or not raw.get("enabled"):
        return {"enabled": False}
    try:
        n_trials = int(raw.get("n_trials", 20))
    except (TypeError, ValueError):
        n_trials = 20
    try:
        folds = int(raw.get("cv_folds", 3))
    except (TypeError, ValueError):
        folds = 3
    try:
        timeout = int(raw.get("timeout_seconds", 1800))
    except (TypeError, ValueError):
        timeout = 1800
    metric = str(raw.get("metric") or "rank_ic").strip().lower()
    if metric not in _METRICS:
        metric = "rank_ic"
    try:
        seed = int(raw.get("sampler_seed") or 42)
    except (TypeError, ValueError):
        seed = 42
    return {
        "enabled": True,
        "n_trials": max(5, min(100, n_trials)),
        "cv_folds": max(2, min(6, folds)),
        "timeout_seconds": max(60, min(7200, timeout)),
        "metric": metric,
        "sampler_seed": seed,
    }


def build_purged_walk_forward_folds(
    dates: pd.Series | np.ndarray,
    *,
    n_folds: int = 3,
    embargo_days: int = 11,
) -> list[dict]:
    """构造训练段内部的 purged walk-forward 折。

    返回每个 fold 的 train/val 日期；train 只取 val 起点前的日期，并留出
    embargo_days 个交易日。日期不足时返回空列表（调用方跳过搜索）。
    """
    d = pd.to_datetime(pd.Series(dates)).drop_duplicates().sort_values().reset_index(drop=True)
    n = len(d)
    n_folds = max(2, min(6, int(n_folds)))
    embargo_days = max(0, int(embargo_days))
    if n < (n_folds + 1) * 4:
        return []
    blocks = np.array_split(np.arange(n), n_folds + 1)
    folds: list[dict] = []
    for i, block in enumerate(blocks[1:], start=1):
        if len(block) < 2:
            continue
        val_start_pos = int(block[0])
        train_end_pos = val_start_pos - embargo_days
        if train_end_pos < 16:
            continue
        train_dates = d.iloc[:train_end_pos]
        val_dates = d.iloc[block]
        folds.append({
            "fold": i,
            "train_start": str(train_dates.iloc[0].date()),
            "train_end": str(train_dates.iloc[-1].date()),
            "val_start": str(val_dates.iloc[0].date()),
            "val_end": str(val_dates.iloc[-1].date()),
            "train_days": int(len(train_dates)),
            "val_days": int(len(val_dates)),
            "embargo_days": embargo_days,
            "train_dates": train_dates,
            "val_dates": val_dates,
        })
    return folds


def _trial_params(trial, model_type: str) -> dict:
    if model_type == "lightgbm":
        return {
            "learning_rate": trial.suggest_float("learning_rate", 0.005, 0.1, log=True),
            "num_leaves": trial.suggest_int("num_leaves", 15, 127),
            "min_data_in_leaf": trial.suggest_int("min_data_in_leaf", 200, 2000),
            "feature_fraction": trial.suggest_float("feature_fraction", 0.15, 0.9),
            "bagging_fraction": trial.suggest_float("bagging_fraction", 0.4, 0.9),
            "lambda_l1": trial.suggest_float("lambda_l1", 0.0, 5.0),
            "lambda_l2": trial.suggest_float("lambda_l2", 0.0, 10.0),
        }
    if model_type == "xgboost":
        return {
            "learning_rate": trial.suggest_float("learning_rate", 0.005, 0.1, log=True),
            "max_depth": trial.suggest_int("max_depth", 3, 8),
            "subsample": trial.suggest_float("subsample", 0.5, 0.9),
            "colsample_bytree": trial.suggest_float("colsample_bytree", 0.4, 0.9),
            "min_child_weight": trial.suggest_int("min_child_weight", 20, 1000),
            "reg_alpha": trial.suggest_float("reg_alpha", 0.0, 5.0),
            "reg_lambda": trial.suggest_float("reg_lambda", 0.0, 20.0),
        }
    return {
        "learning_rate": trial.suggest_float("learning_rate", 0.005, 0.1, log=True),
        "depth": trial.suggest_int("depth", 4, 10),
        "l2_leaf_reg": trial.suggest_float("l2_leaf_reg", 1.0, 50.0, log=True),
        "random_strength": trial.suggest_float("random_strength", 0.5, 5.0),
    }


def _with_trial_params(cfg: dict, model_type: str, params: dict) -> dict:
    model_cfg = dict(cfg.get("model", {}))
    if model_type == "lightgbm":
        model_cfg["params"] = {**(model_cfg.get("params") or {}), **params}
    elif model_type == "xgboost":
        model_cfg["xgb_params"] = {**(model_cfg.get("xgb_params") or {}), **params}
    else:
        model_cfg["catboost_params"] = {**(model_cfg.get("catboost_params") or {}), **params}
    return {**cfg, "model": model_cfg}


def _fold_weights(cfg: dict, train_frame: pd.DataFrame, val_frame: pd.DataFrame) -> tuple | None:
    """复用主训练的样本权重口径；缺数据时抛错由外层降级为无权重并记录。"""
    sw = cfg.get("sample_weight")
    if not isinstance(sw, dict) or not sw:
        return None
    enabled = (
        bool(sw.get("tradeable_mask")) or bool(sw.get("st")) or bool(sw.get("date_equal"))
        or float(sw.get("time_decay_half_life_days") or 0) > 0
        or int(float(sw.get("new_listing_days") or 0)) > 0
    )
    if not enabled:
        return None
    from sample_weights import build_weights

    quantdb_dir = str((cfg.get("data") or {}).get("quantdb_dir") or "").strip() or None
    market = str((cfg.get("context") or {}).get("market") or "CN")
    return (
        build_weights(train_frame, quantdb_dir=quantdb_dir, config=sw, market=market, with_decay=True),
        build_weights(val_frame, quantdb_dir=quantdb_dir, config=sw, market=market, with_decay=False),
    )


def run_tree_hpo(
    cfg: dict,
    model_type: str,
    features: list[str],
    train_df: pd.DataFrame,
    *,
    prep_already_done: bool = False,
) -> dict | None:
    """在训练段内跑 purged walk-forward CV 的 Optuna 搜索。"""
    hpo = normalize_hpo_cfg(cfg.get("optuna"))
    if not hpo["enabled"]:
        return None
    model_type = str(model_type or "").strip().lower()
    if model_type not in _TREE_MODELS:
        return {
            "enabled": True, "supported": False, "model_type": model_type,
            "reason": "仅支持树模型（LightGBM/XGBoost/CatBoost）",
        }
    try:
        import optuna
    except ImportError:
        return {"enabled": True, "error": "optuna_not_installed"}

    horizon = int(((cfg.get("label") or {}).get("target_horizon_days") or 5))
    embargo_days = max(1, horizon) + _EXECUTION_LAG_DAYS
    folds = build_purged_walk_forward_folds(
        train_df["trade_date"], n_folds=hpo["cv_folds"], embargo_days=embargo_days
    )
    if len(folds) < 2:
        return {
            "enabled": True, "supported": False, "model_type": model_type,
            "reason": f"训练段不足以构造 purged CV folds（{len(folds)} 折）",
        }

    prep_cfg = {} if prep_already_done else (cfg.get("preprocessing") or {})
    fold_arrays = []
    fold_meta = []
    for fold in folds:
        tr = train_df[train_df["trade_date"].isin(fold["train_dates"])].copy()
        va = train_df[train_df["trade_date"].isin(fold["val_dates"])].copy()
        if len(tr) < 100 or len(va) < 10:
            continue
        fill, Xtr, ytr, Xva, yva, _fill = _prepare_arrays(tr, va, features, prep_cfg=prep_cfg)
        weights = None
        weight_error = None
        try:
            weights = _fold_weights(cfg, tr, va)
        except Exception as exc:  # noqa: BLE001
            weight_error = str(exc)[:250]
            logger.warning("[HPO] fold %s sample_weight unavailable: %s", fold["fold"], weight_error)
        fold_arrays.append({
            "meta": fold, "X_train": Xtr, "y_train": ytr, "X_val": Xva, "y_val": yva,
            "val_frame": va, "fill": _fill, "sample_weight": weights,
        })
        fold_meta.append({**{k: v for k, v in fold.items() if not k.endswith("_dates")},
                          "sample_weight": weights is not None, "weight_error": weight_error})
    if len(fold_arrays) < 2:
        return {"enabled": True, "supported": False, "model_type": model_type,
                "reason": "有效 purged CV 折数 < 2"}

    optuna.logging.set_verbosity(optuna.logging.WARNING)
    sampler = optuna.samplers.TPESampler(seed=hpo["sampler_seed"])
    pruner = optuna.pruners.MedianPruner(n_startup_trials=5, n_warmup_steps=1)
    study = optuna.create_study(direction="maximize", sampler=sampler, pruner=pruner)
    metric = hpo["metric"]
    started = time.monotonic()

    def _objective(trial) -> float:
        params = _trial_params(trial, model_type)
        fold_scores: list[float] = []
        for fd in fold_arrays:
            clone = _with_trial_params(cfg, model_type, params)
            try:
                if model_type == "lightgbm":
                    model = _train_lgb(clone, features, fd["X_train"], fd["y_train"],
                                       fd["X_val"], fd["y_val"], sample_weight=fd["sample_weight"])
                elif model_type == "xgboost":
                    model = _train_xgb(clone, features, fd["X_train"], fd["y_train"],
                                       fd["X_val"], fd["y_val"], sample_weight=fd["sample_weight"])
                else:
                    model = _train_catboost(clone, features, fd["X_train"], fd["y_train"],
                                            fd["X_val"], fd["y_val"], sample_weight=fd["sample_weight"])
                pred = _predict_with_model(model, fd["fill"](fd["val_frame"]), model_type, features)
                m = _compute_metrics(fd["val_frame"], fd["y_val"], np.asarray(pred, dtype=np.float32).flatten())
                score = float(m.get(metric) or -1.0)
                if not math.isfinite(score):
                    score = -1.0
            except Exception as exc:  # noqa: BLE001
                logger.warning("[HPO] trial %s fold %s failed: %s", trial.number, fd["meta"]["fold"], exc)
                score = -1.0
            fold_scores.append(score)
            trial.report(float(np.mean(fold_scores)), step=len(fold_scores))
            if trial.should_prune():
                raise optuna.TrialPruned()
        return float(np.mean(fold_scores))

    study.optimize(_objective, n_trials=hpo["n_trials"], timeout=hpo["timeout_seconds"],
                   show_progress_bar=False)
    completed = [t for t in study.trials if t.state == optuna.trial.TrialState.COMPLETE]
    if not completed:
        return {"enabled": True, "supported": False, "model_type": model_type,
                "error": "no_completed_trials", "folds": fold_meta,
                "elapsed_seconds": round(time.monotonic() - started, 2)}
    best = study.best_trial
    top_trials = sorted(completed, key=lambda t: float(t.value or -1e9), reverse=True)[:10]
    logger.info("[HPO] best trial=%s %s=%.4f params=%s",
                best.number, metric, float(best.value), best.params)
    return {
        "enabled": True,
        "supported": True,
        "model_type": model_type,
        "objective": f"purged_cv_{metric}",
        "metric": metric,
        "space_version": _SPACE_VERSION,
        "cv_folds": len(fold_arrays),
        "embargo_days": embargo_days,
        "folds": fold_meta,
        "n_trials": hpo["n_trials"],
        "completed_trials": len(completed),
        "best_trial": int(best.number),
        "best_value": round(float(best.value), 6),
        "best_params": dict(best.params),
        "top_trials": [
            {"trial": int(t.number), "value": round(float(t.value), 6), "params": dict(t.params)}
            for t in top_trials
        ],
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "val_test_used": False,
    }
