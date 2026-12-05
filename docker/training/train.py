#!/usr/bin/env python3
"""
QuantMind 云端训练脚本 (CVM 容器内运行)
=========================================
参数传递方式：YAML 配置文件（固化在镜像中，参数通过挂载的 config.yaml 传入）

用法：
  docker run -v /host/workspace:/workspace quantmind:latest --config /workspace/config.yaml

config.yaml 结构：
  run_id / job_name
  data.train_start / data.train_end / data.features
  model.type / model.num_boost_round / model.val_ratio / model.params
  output.result_path
  callback.url / callback.secret
"""

from __future__ import annotations
import os as _qm_os

import argparse
import gc
import json
import logging
import os
import random
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests
import torch
import yaml

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass
logger = logging.getLogger("quantmind.train")

# Target Contract 容器侧自校验（兼容镜像无 /app/backend 时降级跳过）。
try:  # pragma: no cover - 兼容镜像分支
    from backend.shared.training.target_contract import (
        TargetContractError,
        validate_training_target_contract,
    )
except ImportError:  # 旧兼容镜像
    TargetContractError = RuntimeError  # type: ignore[assignment,misc]
    validate_training_target_contract = None  # type: ignore[assignment]

try:  # pragma: no cover - 兼容镜像分支
    from label_diagnostics import (
        LabelDiagnosticError,
        compute_label_stats,
        enforce_label_diagnostics,
    )
except ImportError:  # 旧兼容镜像
    LabelDiagnosticError = RuntimeError  # type: ignore[assignment,misc]
    compute_label_stats = None  # type: ignore[assignment]
    enforce_label_diagnostics = None  # type: ignore[assignment]


def _rss_gb() -> float:
    """当前进程 RSS（GB），供阶段日志观测内存曲线。"""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0 / 1024.0
    except OSError:
        pass
    return float("nan")


def _trim_memory(tag: str = "") -> None:
    """把 glibc 滞留的 arena 内存归还给 OS（gc + malloc_trim）。

    大表 pandas 运算会产生 7~9GB 级整帧临时副本：对象释放后 glibc 默认保留
    arena，RSS 高水位不降。宿主 60G 且多租户共享（本机还跑着别的容器）时，
    训练容器约 42G 的"滞留峰值"会触发**宿主全局 OOM**——2026-09-15 13:52
    实测：内核 global_oom 杀掉训练进程 anon-rss 42.5G，而 30s 采样峰值只有
    36.7G，差额即滞留量。在阶段边界主动归还，把有效峰值拉回活动集大小。
    """
    gc.collect()
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # pragma: no cover - 非 glibc 平台
        pass
    if tag:
        logger.info("Memory trimmed (%s): rss=%.1fGB", tag, _rss_gb())


def _workspace_from_cfg(cfg: dict | None = None, result_path: Path | None = None) -> Path:
    """产物目录：native 跟 config output 走，Docker 仍是 /workspace。"""
    out = (cfg or {}).get("output") or {}
    raw = str(out.get("workspace") or "").strip()
    if raw:
        path = Path(raw)
    elif result_path is not None:
        path = Path(result_path).expanduser().resolve().parent
    elif str(out.get("result_path") or "").strip():
        path = Path(str(out["result_path"])).expanduser().resolve().parent
    elif str(os.getenv("QM_TRAIN_WORKSPACE") or "").strip():
        path = Path(os.getenv("QM_TRAIN_WORKSPACE") or "")
    elif str(os.getenv("TRAINING_WORKSPACE_DIR") or "").strip():
        path = Path(os.getenv("TRAINING_WORKSPACE_DIR") or "")
    else:
        hardcoded = Path("/workspace")
        path = hardcoded if hardcoded.exists() and os.access(hardcoded, os.W_OK) else Path.cwd()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _resolve_inference_template(workspace: Path) -> Path | None:
    """Docker 镜像路径优先；native AutoDL 用编排器推到 workspace/templates 的副本。"""
    env_tpl = str(os.getenv("TRAINING_INFERENCE_TEMPLATE") or "").strip()
    candidates = [
        Path(env_tpl) if env_tpl else None,
        Path("/app/backend/services/engine/inference/templates/inference_parquet.py"),
        workspace / "templates" / "inference_parquet.py",
        Path(str(os.getenv("QM_TRAIN_WORKSPACE") or "").strip()) / "templates" / "inference_parquet.py",
    ]
    for path in candidates:
        if path is None or str(path).strip() in {"", ".", "templates/inference_parquet.py"}:
            continue
        if path.is_file():
            return path
    return None


# ── B4 拆包：类型集合/注册表/分派与训练器实现见 docker/training/model_trainers/ ──
# （训练容器经挂载与镜像 COPY 双通道同步；本地见编排器 volumes，远端见 rsync。）
from model_trainers.metrics import _compute_metrics, compute_eval_report
from model_trainers.gates import compute_gates
from model_trainers.vol_model import VOL_MODEL_FILENAME, train_vol_model
from model_trainers.registry import (
    _ALL_MODEL_TYPES,
    _DL_MODEL_TYPES,
    _dispatch_dl,
    _dispatch_gbdt_sklearn,
)
from model_trainers.trainers_gbdt import (
    DEFAULT_LGB_PARAMS,
    RANK_OBJECTIVES,
    _train_catboost,
    _train_lgb,
    _train_xgb,
)
# P1 拆包：诊断/小工具（与 model_trainers 同级，训练容器三通道同步）。
# 经此 import，train.compute_psi_drift 等名字保持可用，旧测试零改动。
from diagnostics.drift import compute_psi_drift
from diagnostics.explain import _compute_shap_summary, _normalize_explain_cfg
from diagnostics.utils import _sanitize_nan_inf, detect_hardware
from diagnostics.wfa import train_wfa
from data.factor_selection import _log_factor_selection_summary, select_top_factors
from data.fingerprint import build_data_fingerprint
from data.loading import load_data


# 评估/闸门需要的附加列（不参与主训练目标，只随 pred_df 落盘）。
# 单源在 data/eval_columns.py：树模型与 DL 适配器共用，避免 DL 主模型缺
# label_return/OHLC/控制列导致 eval_report 退化为 label_rank。
from data.eval_columns import EVAL_EXTRA_CANDIDATES as _EVAL_EXTRA_CANDIDATES  # noqa: E402
from data.eval_columns import eval_extra_cols as _eval_extra_cols  # noqa: E402
from data.pred_schema import compact_pred_frame  # noqa: E402


def _attach_vol_model(
    pred_df: pd.DataFrame,
    split_frames: dict | None,
    df: pd.DataFrame,
    features: list[str],
    cfg: dict,
    workspace: Path,
) -> tuple[pd.DataFrame, dict]:
    """训练一次波动率目标模型，把 ``pred_vol`` 合并进主 pred_df。

    风险输出与收益模型族无关，因此每次训练只训一个 LightGBM vol 模型；
    缺 ``label_vol`` / lightgbm 时优雅降级，不阻断主训练。
    """
    if not split_frames:
        return pred_df, {"enabled": False, "reason": "split_frames unavailable"}
    if pred_df is None or not isinstance(pred_df, pd.DataFrame):
        return pred_df, {"enabled": False, "reason": "pred_df unavailable"}
    try:
        res = train_vol_model(
            split_frames["train"],
            split_frames["valid"],
            split_frames["test"],
            df,
            features,
            workspace,
            seed=int(cfg.get("seed") or 42),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Vol target model failed; continuing without pred_vol: %s",
            exc,
            exc_info=True,
        )
        return pred_df, {"enabled": False, "error": str(exc)}
    if not res.get("enabled"):
        return pred_df, res
    vp = res.get("pred_df")
    if vp is not None and len(vp):
        pred_df = pred_df.merge(vp, on=["symbol", "trade_date"], how="left")
    return pred_df, {
        "enabled": True,
        "metrics": res.get("metrics"),
        "model_path": res.get("model_path"),
    }


def _gates_frame(pred_df: pd.DataFrame) -> tuple[pd.DataFrame, str]:
    """四道闸默认只跑 test split（OOS）；没有 test 时才退回全窗。"""
    if isinstance(pred_df, pd.DataFrame) and "split" in pred_df.columns:
        test = pred_df[pred_df["split"] == "test"]
        if len(test):
            return test, "test"
    return pred_df, "full"


def _is_rank_loss(cfg: dict, model_type: str) -> bool:
    """检测模型参数是否指定了排序损失（LambdaRank/YetiRank/rank:*）。

    排序损失必须按日分组；调用方据此在 _prepare_arrays 前按 trade_date 排序，
    并把 (train_dates, val_dates) 传给训练器。未指定排序损失时行为完全不变。
    """
    model_cfg = cfg.get("model", {}) or {}
    mt = str(model_type or "").lower()
    if mt == "lightgbm":
        loss = str((model_cfg.get("params") or {}).get("objective") or "").lower()
    elif mt == "xgboost":
        loss = str((model_cfg.get("xgb_params") or {}).get("objective") or "").lower()
    elif mt == "catboost":
        loss = str((model_cfg.get("catboost_params") or {}).get("loss_function") or "").lower()
    else:
        return False
    return loss in RANK_OBJECTIVES.get(mt, set())


def _maybe_build_sample_weights(cfg: dict, train_df, val_df):
    """WP3：按配置构建 (w_train, w_val)；未启用返回 None。

    不可交易/ST 样本权重置 0（标签仍按全市场截面算），时间衰减只作用于 train。
    缺 trade_mask/st_pit_cache 时抛错（fail-closed），绝不静默全 1。
    """
    sw = cfg.get("sample_weight")
    if not isinstance(sw, dict) or not sw:
        return None
    enabled = (
        bool(sw.get("tradeable_mask"))
        or bool(sw.get("st"))
        or bool(sw.get("date_equal"))
        or float(sw.get("time_decay_half_life_days") or 0) > 0
        or int(float(sw.get("new_listing_days") or 0)) > 0
    )
    if not enabled:
        return None
    quantdb_dir = str((cfg.get("data") or {}).get("quantdb_dir") or "").strip() or None
    market = str((cfg.get("context") or {}).get("market") or "CN")
    from sample_weights import build_weights, summarize_weights

    w_train = build_weights(
        train_df, quantdb_dir=quantdb_dir, config=sw, market=market, with_decay=True
    )
    w_val = build_weights(
        val_df, quantdb_dir=quantdb_dir, config=sw, market=market, with_decay=False
    )
    if float(w_train.sum()) <= 0:
        raise RuntimeError("sample_weight: 训练集权重全为 0（可交易/ST 过滤过严）")
    logger.info(
        "Sample weights: train mean=%.3f zero=%.1f%%; val mean=%.3f zero=%.1f%%",
        float(w_train.mean()), 100.0 * float((w_train == 0).mean()),
        float(w_val.mean()), 100.0 * float((w_val == 0).mean()),
    )
    cfg["_sample_weight_stats"] = {
        "enabled": True,
        "config": {
            "tradeable_mask": bool(sw.get("tradeable_mask")),
            "st": bool(sw.get("st")),
            "date_equal": bool(sw.get("date_equal")),
            "new_listing_days": int(float(sw.get("new_listing_days") or 0)),
            "time_decay_half_life_days": int(float(sw.get("time_decay_half_life_days") or 0)),
        },
        "train": summarize_weights(w_train, train_df),
        "val": summarize_weights(w_val, val_df),
    }
    return (w_train, w_val)


def _maybe_run_seed_audit(cfg: dict, features: list[str], train_df, val_df):
    """P3.2 多种子稳定性审计（可选、非致命）；只读验证集，不读测试集。"""
    raw = cfg.get("seed_audit")
    if not isinstance(raw, dict) or not raw.get("enabled"):
        return None
    try:
        from diagnostics.seed_stability import run_seed_audit
        logger.info("=== Seed stability audit ===")
        return run_seed_audit(cfg, features, train_df, val_df)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Seed stability audit failed (non-fatal): %s", exc, exc_info=True)
        return {"enabled": True, "supported": False, "error": str(exc)[:500]}


def _apply_label_formula_overrides(cfg: dict) -> None:
    """兼容旧 API 编排器：新标签字段也可能写在 label_formula 里。

    旧版 _normalize_payload 白名单不会保留 execution_price/label_transform/
    label_top_pct/label_drop_extreme_pct；label_formula 是白名单字段。格式：
    'execution_price=open;label_transform=top_tail;label_top_pct=0.2'。
    label_formula 是**显式覆盖通道**：与 config 里的同名字段同时出现时以它为准
    （API 侧 label_transform 只认旧枚举，size_excess_rank 等新标签必须走这里）。
    """
    label = cfg.get("label")
    if not isinstance(label, dict):
        return
    # Target Contract 新路径：label_formula 覆盖通道必须关闭，防止绕过冻结 spec。
    if str(label.get("target_id") or "").strip():
        raw = str(label.get("label_formula") or "")
        if "=" in raw:
            raise RuntimeError(
                "target_formula_override_forbidden: 存在 target_spec 时禁止使用 "
                f"label_formula 覆盖通道（{raw!r}）"
            )
        return
    raw = str(label.get("label_formula") or "")
    if "=" not in raw:
        return
    allowed = {"execution_price", "label_transform", "label_top_pct", "label_drop_extreme_pct"}
    applied = {}
    for part in raw.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k in allowed and v:
            label[k] = v
            applied[k] = v
    if applied:
        logger.info("Label formula overrides: %s", applied)

from data.integrity import assert_no_feature_leak, overfit_diagnostics
from data.memprobe import log_rss, peak_gb, reset_peak, rss_gb
from data.splits import (
    _EXECUTION_LAG_DAYS,
    _frame_with_range_index,
    _prepare_arrays,
    _split_data,
    feature_clip_for,
    preprocess_before_split_enabled,
    preprocess_frame,
)
from model_trainers.predict import _predict_with_model


#: 需要滚动时序窗口的模型（与 capabilities.sequence=True 的 6 个一致）。
_SEQUENCE_MODEL_TYPES: frozenset[str] = frozenset(
    {"gru", "lstm", "alstm", "transformer", "tcn", "nativetft"}
)


def _warn_sequence_preprocessing(model_type: str, prep_cfg: dict | None) -> None:
    """序列模型 + 未启用截面预处理 → 告警（不阻断）。

    DL 的标准化是「训练段全局 mean/std」，厚尾因子会把正常值压到 0 附近；
    `feature_clip_for` 的 ±1e14 裁剪只覆盖 linear/mlp/tabnet，不覆盖序列模型。
    """
    if model_type in _SEQUENCE_MODEL_TYPES and not bool((prep_cfg or {}).get("enabled")):
        logger.warning(
            "序列模型 %s 未启用截面预处理：DL 标准化为训练段全局 mean/std，"
            "厚尾因子会压缩正常值。建议开启 preprocessing.standardize=rank "
            "或 winsor+zscore（本轮不改变默认值）。",
            model_type,
        )


TRAINING_BASE_FEATURES: list[str] = [
    "mom_ret_1d",
    "mom_ret_5d",
    "mom_ret_20d",
    "liq_volume",
    "liq_amount",
    "fun_turnover_1",
]
# ── 训练 ──────────────────────────────────────────────────────────────────────

_QUANTILE_LEVELS = (0.1, 0.5, 0.9)


def _quantile_mode_enabled(cfg: dict) -> bool:
    """Whether this run requests the deliberately narrow v1 quantile contract."""
    return str((cfg.get("model", {}) or {}).get("prediction_mode") or "point").lower() == "quantile"


def _validate_quantile_config(cfg: dict, model_type: str) -> None:
    """Reject unsupported combinations before any expensive training work starts."""
    if not _quantile_mode_enabled(cfg):
        return
    context = cfg.get("context", {}) or {}
    target_mode = str((cfg.get("label", {}) or {}).get("target_mode") or "return").lower()
    model_types = (cfg.get("model", {}) or {}).get("types") or [model_type]
    if (
        model_type != "lightgbm"
        or len(model_types) != 1
        or str(model_types[0]).lower() != "lightgbm"
        or target_mode != "return"
        or str(context.get("market") or "CN").upper() != "CN"
    ):
        raise ValueError(
            "prediction_mode=quantile 仅支持 A 股(CN)单 LightGBM 的未来收益率回归模型"
        )


def _pinball_loss(y_true: np.ndarray, prediction: np.ndarray, alpha: float) -> float:
    error = np.asarray(y_true, dtype=float) - np.asarray(prediction, dtype=float)
    return float(np.mean(np.maximum(alpha * error, (alpha - 1.0) * error)))


def _train_lgb_quantiles(
    cfg: dict,
    features: list[str],
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_val: np.ndarray,
    y_val: np.ndarray,
    val_dates: pd.Series,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Train P10/P50/P90 LightGBM models and calibrate the outer interval.

    The latest 20% of validation trading days is held out from early stopping and
    used only for conformal calibration.  This keeps the reported test coverage
    out-of-sample and avoids turning a volatility heuristic into a fake interval.
    """
    unique_dates = np.sort(pd.to_datetime(val_dates).dropna().unique())
    if len(unique_dates) < 5:
        raise ValueError("分位推理需要至少 5 个验证交易日用于早停和校准")
    calibration_days = max(1, int(np.ceil(len(unique_dates) * 0.2)))
    calibration_start = unique_dates[-calibration_days]
    calibration_mask = pd.to_datetime(val_dates).to_numpy() >= calibration_start
    early_stop_mask = ~calibration_mask
    if int(early_stop_mask.sum()) < 20 or int(calibration_mask.sum()) < 20:
        raise ValueError("分位推理验证集不足：早停段和校准段各至少需要 20 个样本")

    model_cfg = cfg.get("model", {}) or {}
    models: dict[str, Any] = {}
    raw_predictions: dict[str, np.ndarray] = {}
    for alpha, key in zip(_QUANTILE_LEVELS, ("p10", "p50", "p90"), strict=True):
        quantile_cfg = dict(cfg)
        quantile_model_cfg = dict(model_cfg)
        quantile_params = {
            **DEFAULT_LGB_PARAMS,
            **(model_cfg.get("params") or {}),
            "objective": "quantile",
            "metric": "quantile",
            "alpha": alpha,
        }
        quantile_model_cfg["params"] = quantile_params
        quantile_cfg["model"] = quantile_model_cfg
        models[key] = _train_lgb(
            quantile_cfg, features, X_train, y_train,
            X_val[early_stop_mask], y_val[early_stop_mask],
        )
        raw_predictions[key] = models[key].predict(X_val, num_iteration=models[key].best_iteration)

    raw_p10 = raw_predictions["p10"]
    raw_p50 = raw_predictions["p50"]
    raw_p90 = raw_predictions["p90"]
    ordered = np.sort(np.column_stack((raw_p10, raw_p50, raw_p90)), axis=1)
    raw_p10, raw_p50, raw_p90 = ordered[:, 0], ordered[:, 1], ordered[:, 2]
    cal_y = y_val[calibration_mask]
    nonconformity = np.maximum(raw_p10[calibration_mask] - cal_y, cal_y - raw_p90[calibration_mask])
    # Finite-sample conformal quantile for a target central 80% interval.
    q_index = min(len(nonconformity) - 1, int(np.ceil((len(nonconformity) + 1) * 0.8)) - 1)
    conformal_offset = float(np.partition(nonconformity, q_index)[q_index])
    calibrated_p10 = raw_p10 - conformal_offset
    calibrated_p90 = raw_p90 + conformal_offset
    calibrated = np.sort(np.column_stack((calibrated_p10, raw_p50, calibrated_p90)), axis=1)
    coverage_raw = float(np.mean((y_val >= raw_p10) & (y_val <= raw_p90)))
    coverage_calibrated = float(np.mean((y_val >= calibrated[:, 0]) & (y_val <= calibrated[:, 2])))
    calibration = {
        "method": "conformalized_quantile_regression",
        "central_coverage": 0.8,
        "calibration_fraction": 0.2,
        "calibration_start": str(pd.Timestamp(calibration_start).date()),
        "sample_count": int(calibration_mask.sum()),
        "offset": conformal_offset,
        "raw_coverage": coverage_raw,
        "calibrated_coverage": coverage_calibrated,
        "mean_interval_width": float(np.mean(calibrated[:, 2] - calibrated[:, 0])),
        "pinball_loss": {
            "p10": _pinball_loss(y_val, raw_p10, 0.1),
            "p50": _pinball_loss(y_val, raw_p50, 0.5),
            "p90": _pinball_loss(y_val, raw_p90, 0.9),
        },
    }
    return models, calibration


# ── 深度学习训练 ────────────────────────────────────────────────────────────────

# Qlib TS 模型映射: model_type → (qlib_module, qlib_class)


def _save_model(model: Any, model_type: str, out_dir: Path) -> str:
    """保存模型到文件，返回实际文件名。"""
    if model_type == "lightgbm":
        path = out_dir / "model.lgb"
        model.save_model(str(path))
        return "model.lgb"
    elif model_type == "xgboost":
        path = out_dir / "model.xgb"
        model.save_model(str(path))
        return "model.xgb"
    elif model_type == "catboost":
        path = out_dir / "model.cbm"
        model.save_model(str(path), format="cbm")
        return "model.cbm"
    elif model_type == "linear":
        import pickle
        path = out_dir / "model.pkl"
        with open(path, "wb") as f:
            pickle.dump(model, f)
        return "model.pkl"
    elif model_type in _DL_MODEL_TYPES:
        # MLP 用 sklearn 实现（存 pkl）；其余 DL 模型的权重已由训练器写出、
        # 并由 train_multi_models 按类型改名为 model_{type}.pth，
        # 此处只返回该文件名，不再从固定的 model.pth 改名（多模型会互相覆盖）。
        if model_type == "mlp":
            import pickle
            path = out_dir / "model.pkl"
            with open(path, "wb") as f:
                pickle.dump(model, f)
            return "model.pkl"
        return f"model_{model_type}.pth"
    else:
        import pickle
        path = out_dir / "model.pkl"
        with open(path, "wb") as f:
            pickle.dump(model, f)
        return "model.pkl"


def _pool_metadata(cfg: dict) -> dict:
    """全局股票池（P3/P4）写入 metadata，供两处用途：

    1. 模型可复现：训练用的是哪一版池（pool_id + version + checksum）；
    2. 引用回填：`/admin/stock-pools/bindings/reconcile` 扫描
       `qm_user_models.metadata_json.pool_id` 反推 binding，让「被引用不可删」
       的守卫对既有模型也生效。
    """
    data = cfg.get("data", {}) or {}
    symbols = data.get("pool_symbols") or []
    pool_id = str(data.get("pool_id") or "").strip()
    return {
        "pool_id": pool_id or None,
        "pool_checksum": str(data.get("pool_checksum") or "").strip() or None,
        "pool_symbol_count": len(symbols) or None,
        "pool_filtered": bool(symbols),
    }


def _target_metadata(cfg: dict) -> dict:
    """metadata 的 label/target 单一构造点（禁止手写漂移；兼容镜像降级）。"""
    try:
        from backend.shared.training.target_metadata import build_target_metadata

        return build_target_metadata(
            cfg,
            lag_days=_EXECUTION_LAG_DAYS,
            diagnostics=cfg.get("_label_diagnostics"),
        )
    except ImportError:  # 旧兼容镜像：至少保留平铺字段
        label = cfg.get("label") or {}
        return {
            "target_horizon_days": int(label.get("target_horizon_days") or 1),
            "execution_lag_days": _EXECUTION_LAG_DAYS,
            "target_mode": str(label.get("target_mode") or "return"),
            "label_formula": str(label.get("label_formula") or ""),
            "effective_trade_date": str(label.get("effective_trade_date") or ""),
            "training_window": str(label.get("training_window") or ""),
        }


def _get_model_framework(model_type: str) -> str:
    """返回模型框架名。"""
    mapping = {
        "lightgbm": "lightgbm",
        "xgboost": "xgboost",
        "catboost": "catboost",
        "linear": "sklearn",
        "random_forest": "sklearn",
        "gru": "pytorch",
        "lstm": "pytorch",
        "alstm": "pytorch",
        "transformer": "pytorch",
        "tra": "pytorch",
        "hist": "pytorch",
        "tabnet": "pytorch",
        "tcn": "pytorch",
        "nativetft": "pytorch",
        "mlp": "sklearn",
    }
    return mapping.get(model_type, "unknown")


def _predict_chunked_frame(
    model: Any,
    frame: pd.DataFrame,
    model_type: str,
    features: list[str],
    fill,
    chunk_days: int = 100,
) -> np.ndarray:
    """按 100 交易日分块预测（树/MLP 指标预测用，峰值降为单块）。

    内存模型（2026-09-17 v10）：指标预测旧实现在整帧上 _fill(≈7GB float32)
    后直接送入模型，sklearn MLP 内部再转 float64 + 激活矩阵 ≈2×——28 秒内
    +11GB 顶穿主机（v9 死在最后一个模型 MLP 实证）。与全量预测同款 100 日切法；
    预测逐行独立，掩码原位回填后行序与整帧一致、逐值等价（分块仅浮点 ulp 级差）。
    """
    if "trade_date" not in frame.columns:
        # 遗留无键帧：无分块依据，保持整帧预测
        return _predict_with_model(model, fill(frame), model_type, features)
    out = np.empty(len(frame), dtype=np.float64)
    dates = pd.Index(frame["trade_date"].unique())
    for i in range(0, len(dates), chunk_days):
        mask = frame["trade_date"].isin(dates[i : i + chunk_days]).to_numpy()
        if not mask.any():
            continue
        out[mask] = _predict_with_model(model, fill(frame.loc[mask]), model_type, features)
    return out


def train_model(df: pd.DataFrame, features: list[str], cfg: dict, hardware: dict | None = None,
                need_full_pred: bool = True) -> tuple:
    """统一训练入口：根据 model_type 路由到对应训练函数。"""
    # 前视泄漏硬闸：label / fwd_ret / future_ret 等列不得作为特征。
    assert_no_feature_leak(features)
    model_cfg = cfg.get("model", {})
    _optuna_result = None
    model_type = str(model_cfg.get("type", "lightgbm")).strip().lower()

    if model_type not in _ALL_MODEL_TYPES:
        raise ValueError(f"Unsupported model_type: {model_type}")
    _validate_quantile_config(cfg, model_type)
    if validate_training_target_contract is not None:
        validate_training_target_contract(
            cfg, model_type, (cfg.get("model") or {}).get("types")
        )

    # 检查深度学习模型是否有 GPU
    if model_type in _DL_MODEL_TYPES and hardware and not hardware.get("gpu_available"):
        logger.warning("DL model '%s' requested but no GPU detected. Training will be slow on CPU.", model_type)

    # 截面预处理：逐日统计独立，先处理全帧再切分可避免 train/val/test/full
    # 四遍重复（同一行被处理 2 次）。train 段按日删样本
    # （label_drop_extreme_pct>0）会改变当日截面，此时回退旧路径逐帧处理。
    _prep_cfg = cfg.get("preprocessing") or {}
    _prep_before_split = preprocess_before_split_enabled(
        _prep_cfg, cfg.get("label") or {}
    )
    if _prep_before_split:
        df = preprocess_frame(df, features, _prep_cfg)
        logger.info(
            "Cross-sectional preprocessing applied to full frame before split "
            "(single pass; train/val/test skip duplicate preprocessing)"
        )

    # 数据切分
    train_df, val_df, test_df = _split_data(df, cfg)
    _trim_memory("after split")
    # 排序损失：按 trade_date 排序（保证同组连续）+ 传每行的日期给训练器分组。
    # 非排序损失不排序、不传 groups，行为与旧版逐位一致。
    _rank_groups = None
    if _is_rank_loss(cfg, model_type):
        train_df = train_df.sort_values("trade_date", kind="stable").reset_index(drop=True)
        val_df = val_df.sort_values("trade_date", kind="stable").reset_index(drop=True)
        _rank_groups = (
            train_df["trade_date"].to_numpy(),
            val_df["trade_date"].to_numpy(),
        )
        logger.info(
            "Rank loss enabled: train groups=%d val groups=%d",
            len(pd.unique(_rank_groups[0])),
            len(pd.unique(_rank_groups[1])),
        )
    _warn_sequence_preprocessing(model_type, _prep_cfg)
    fill_values, X_train, y_train, X_val, y_val, _fill = _prepare_arrays(
        train_df, val_df, features,
        prep_cfg={} if _prep_before_split else _prep_cfg,
        extra_frames=[] if _prep_before_split else [test_df, df],
        clip_value=feature_clip_for(model_type),
    )
    _trim_memory("after prepare")
    _sample_weight = _maybe_build_sample_weights(cfg, train_df, val_df)

    # 路由到对应训练函数
    logger.info("Training model: %s (framework=%s)", model_type, _get_model_framework(model_type))
    train_t0 = time.time()

    if model_type in ("lightgbm", "xgboost", "catboost"):
        # Optuna 自动超参搜索：显式 optuna.enabled=true 时，先搜索最优参数再训练。
        # _train_single_model 的 OOF fold（need_full_pred=False）不触发，避免重复搜索。
        _optuna_cfg = cfg.get("optuna", {}) or {}
        if _optuna_cfg.get("enabled") and need_full_pred:
            _optuna_result = _tune_tree_hyperparams(
                cfg, model_type, features, X_train, y_train, X_val, y_val, val_df
            )
            if _optuna_result and _optuna_result.get("best_params"):
                # 将最优参数合并进模型参数后重新训练
                _best = _optuna_result["best_params"]
                _merge_cfg = dict(cfg)
                _model_cfg = dict(cfg.get("model", {}))
                if model_type == "lightgbm":
                    _model_cfg["params"] = {**(_model_cfg.get("params") or {}), **_best}
                elif model_type == "xgboost":
                    _model_cfg["xgb_params"] = {**(_model_cfg.get("xgb_params") or {}), **_best}
                elif model_type == "catboost":
                    _model_cfg["catboost_params"] = {**(_model_cfg.get("catboost_params") or {}), **_best}
                _merge_cfg["model"] = _model_cfg
                cfg = _merge_cfg
        quantile_result: dict[str, Any] | None = None
        if model_type == "lightgbm" and _quantile_mode_enabled(cfg) and not _is_rank_loss(cfg, model_type):
            quantile_models, calibration = _train_lgb_quantiles(
                cfg, features, X_train, y_train, X_val, y_val, val_df["trade_date"]
            )
            # P50 intentionally remains the platform score used by ranking/trading.
            model = quantile_models["p50"]
            quantile_result = {"models": quantile_models, "calibration": calibration}
        else:
            # B2：树组查表分派（optuna 预搜索与分位分支保持原逻辑）
            model = _dispatch_gbdt_sklearn(cfg, model_type, features, X_train, y_train, X_val, y_val, groups=_rank_groups, sample_weight=_sample_weight)
    elif model_type in ("linear", "random_forest", "mlp"):
        model = _dispatch_gbdt_sklearn(cfg, model_type, features, X_train, y_train, X_val, y_val, groups=_rank_groups, sample_weight=_sample_weight)
    elif model_type == "nativetft":
        del X_train, X_val
        _trim_memory("before DL dispatch")
        return _dispatch_dl(cfg, model_type, features, train_df, val_df, test_df, df, fill_values, hardware, single=False, t_start=train_t0)
    elif model_type in _DL_MODEL_TYPES:
        # X_train/X_val（≈7.8GB）是树模型用的；DL 从数据帧自建序列，不需要它。
        # 不释放会与 DL 数据准备叠加撞容器限额（2026-09-16 TabNet 启动即 OOM 实证）。
        del X_train, X_val
        _trim_memory("before DL dispatch")
        return _dispatch_dl(cfg, model_type, features, train_df, val_df, test_df, df, fill_values, hardware, single=False, t_start=train_t0)
    else:
        raise ValueError(f"Unsupported model_type: {model_type}")

    train_elapsed = time.time() - train_t0
    logger.info("Training finished in %.2fs (%s)", train_elapsed, model_type)

    # X_train/X_val（≈7.8GB）训练后即成死重：预测经 _fill(frames) 从帧重算，
    # 不再使用训练矩阵；不释放会与全窗口 _fill(df) 的 8.2GB 临时并存，训练后
    # 阶段峰值 45G+ 撞容器限额（2026-09-16 XGB 实证 ExitCode=137，训练已跑完）。
    del X_train, X_val
    _trim_memory("after training")

    # 统一预测 (树模型)：分块预测，峰值从整帧 _fill(≈7GB)+模型内放大降为单块
    y_train_pred = _predict_chunked_frame(model, train_df, model_type, features, _fill)
    y_val_pred = _predict_chunked_frame(model, val_df, model_type, features, _fill)
    y_test_pred = _predict_chunked_frame(model, test_df, model_type, features, _fill)
    train_m = _compute_metrics(train_df, y_train, y_train_pred)
    val_m   = _compute_metrics(val_df,   y_val,   y_val_pred)
    test_m  = _compute_metrics(test_df,  test_df["label"].astype("float32").to_numpy(), y_test_pred)

    logger.info(f"Train IC={train_m['ic']:.4f}  RankIC={train_m['rank_ic']:.4f}")
    logger.info(f"Val   IC={val_m['ic']:.4f}    RankIC={val_m['rank_ic']:.4f}  ICIR={val_m['rank_icir']:.4f}")

    # 过拟合诊断（单模型入口也留痕；多模型入口另写入 comparison）。
    _best_iter = getattr(model, "best_iteration", None)
    if _best_iter is None and hasattr(model, "get_best_iteration"):
        try:
            _best_iter = model.get_best_iteration()
        except Exception:  # noqa: BLE001 - 诊断字段，取不到不影响训练
            _best_iter = None
    _diag = overfit_diagnostics(
        train_m,
        val_m,
        best_iteration=_best_iter,
        num_boost_round=(
            int(model_cfg.get("num_boost_round", 1000) or 1000)
            if model_type in ("lightgbm", "xgboost", "catboost")
            else None
        ),
    )
    if _diag["overfit_flags"]:
        logger.warning(
            "过拟合诊断 %s: %s（train_rank_ic=%s val_rank_ic=%s gap=%s best_iter=%s）",
            model_type,
            ", ".join(_diag["overfit_flags"]),
            _diag["train_rank_ic"],
            _diag["val_rank_ic"],
            _diag["rank_ic_gap"],
            _diag["best_iteration"],
        )

    # 生成全窗口预测（label_return 若在：评估报告的真实收益口径）
    _trim_memory("before full-pred")
    _fp_cols = ["symbol", "trade_date", "label"] + _eval_extra_cols(df)
    full_pred_df = df[_fp_cols].copy()
    # 分块预测：整帧 _fill(df)（8.2GB 临时）改为按日期块（100 日/块，块内 ~0.4GB），
    # 与上方 del X_* 一起把训练后阶段峰值再降 ~15GB。树/线性模型逐行独立预测。
    # 注意 df 按 symbol 排序、日期是交错的——必须按掩码位置回填，拼接会错位。
    _pred_out = np.empty(len(df), dtype=np.float64)
    _uniq_dates = pd.Index(df["trade_date"].unique())
    for _i in range(0, len(_uniq_dates), 100):
        _chunk_mask = df["trade_date"].isin(_uniq_dates[_i : _i + 100]).to_numpy()
        _pred_out[_chunk_mask] = _predict_with_model(
            model, _fill(df.loc[_chunk_mask]), model_type, features
        )
    full_pred_df["pred"] = _pred_out
    full_pred_df["split"] = "train"
    full_pred_df.loc[
        (full_pred_df["trade_date"] >= val_df["trade_date"].min()) &
        (full_pred_df["trade_date"] <= val_df["trade_date"].max()),
        "split",
    ] = "valid"
    full_pred_df.loc[
        (full_pred_df["trade_date"] >= test_df["trade_date"].min()) &
        (full_pred_df["trade_date"] <= test_df["trade_date"].max()),
        "split",
    ] = "test"
    return (
        model,
        fill_values,
        train_m,
        val_m,
        test_m,
        _frame_with_range_index(full_pred_df),
        {
            "train": _frame_with_range_index(train_df),
            "valid": _frame_with_range_index(val_df),
            "test": _frame_with_range_index(test_df),
        },
        model_type,
        _optuna_result,
        quantile_result if model_type == "lightgbm" and _quantile_mode_enabled(cfg) else None,
    )
# ── Optuna 自动超参搜索 ────────────────────────────────────────────────────────
def _tune_tree_hyperparams(
    cfg: dict,
    model_type: str,
    features: list[str],
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_val: np.ndarray,
    y_val: np.ndarray,
    val_df: pd.DataFrame,
) -> dict | None:
    """Optuna 自动搜索树模型超参，以验证集 Rank ICIR 为目标。

    返回最优参数 dict（合并进模型参数）；未安装 optuna 时返回 None（优雅降级）。
    搜索空间面向 A 股选股场景（截面 rank 收益标签、防过拟合优先）。
    """
    if _is_rank_loss(cfg, model_type):
        logger.warning(
            "Optuna + rank loss 未支持（搜索内部不传 group），跳过超参搜索"
        )
        return None
    try:
        import optuna
    except ImportError:
        logger.warning("optuna 未安装，跳过超参搜索（pip install optuna 可启用）")
        return None

    optuna_cfg = cfg.get("optuna", {}) or {}
    n_trials = max(5, int(optuna_cfg.get("n_trials", 20)))
    seed = int((cfg.get("seed") or 42))
    optuna.logging.set_verbosity(optuna.logging.WARNING)

    def _objective(trial) -> float:
        params: dict[str, Any] = {}
        if model_type == "lightgbm":
            params.update({
                "learning_rate": trial.suggest_float("learning_rate", 0.005, 0.1, log=True),
                "num_leaves": trial.suggest_int("num_leaves", 15, 127),
                # 机构基线 min_data_in_leaf=500：搜索区间必须覆盖其上方，
                # 20–500 只会把模型推向更细的叶子（8M 行面板过拟合）。
                "min_child_samples": trial.suggest_int("min_child_samples", 200, 2000),
                # 高维因子库（1000+ 列）需要 0.15–0.3 的低采样率，旧区间 0.4 起搜不到。
                "feature_fraction": trial.suggest_float("feature_fraction", 0.15, 0.9),
                "bagging_fraction": trial.suggest_float("bagging_fraction", 0.4, 0.9),
                "lambda_l1": trial.suggest_float("lambda_l1", 0.0, 5.0),
                "lambda_l2": trial.suggest_float("lambda_l2", 0.0, 10.0),
            })
            model = _train_lgb({**cfg, "model": {**cfg.get("model", {}), "params": {**cfg.get("model", {}).get("params", {}), **params}}}, features, X_train, y_train, X_val, y_val)
        elif model_type == "xgboost":
            params.update({
                "learning_rate": trial.suggest_float("learning_rate", 0.005, 0.1, log=True),
                "max_depth": trial.suggest_int("max_depth", 3, 8),
                "subsample": trial.suggest_float("subsample", 0.5, 0.9),
                "colsample_bytree": trial.suggest_float("colsample_bytree", 0.4, 0.9),
                # 与 LGB min_data_in_leaf 同口径：100–2000（旧上限 300 低于新基线 500）
                "min_child_weight": trial.suggest_int("min_child_weight", 100, 2000),
                "reg_alpha": trial.suggest_float("reg_alpha", 0.0, 5.0),
            })
            model = _train_xgb({**cfg, "model": {**cfg.get("model", {}), "xgb_params": {**cfg.get("model", {}).get("xgb_params", {}), **params}}}, features, X_train, y_train, X_val, y_val)
        elif model_type == "catboost":
            params.update({
                "learning_rate": trial.suggest_float("learning_rate", 0.005, 0.1, log=True),
                "depth": trial.suggest_int("depth", 4, 10),
                "l2_leaf_reg": trial.suggest_float("l2_leaf_reg", 1.0, 50.0, log=True),
                "random_strength": trial.suggest_float("random_strength", 0.5, 5.0),
            })
            model = _train_catboost({**cfg, "model": {**cfg.get("model", {}), "catboost_params": {**cfg.get("model", {}).get("catboost_params", {}), **params}}}, features, X_train, y_train, X_val, y_val)
        else:
            return -1.0

        y_pred = _predict_with_model(model, X_val, model_type, features)
        m = _compute_metrics(val_df, y_val.astype("float32"), np.asarray(y_pred, dtype=np.float32).flatten())
        return float(m["rank_icir"]) if np.isfinite(m["rank_icir"]) else -1.0

    study = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=seed))
    study.optimize(_objective, n_trials=n_trials, show_progress_bar=False)

    best = study.best_params
    logger.info("Optuna %s best params (trial=%d, val_rank_icir=%.4f): %s",
                model_type, study.best_trial.number, study.best_value, best)
    return {
        "best_params": best,
        "best_value": float(study.best_value),
        "n_trials": n_trials,
    }


# ── 多模型并行训练 ──────────────────────────────────────────────────────────────
def _train_single_model(
    model_type: str,
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    test_df: pd.DataFrame,
    df: pd.DataFrame,
    features: list[str],
    cfg: dict,
    hardware: dict | None = None,
    need_full_pred: bool = True,
    prep_already_done: bool = False,
) -> dict[str, Any]:
    """训练单个模型，返回结果字典（可序列化）。

    need_full_pred=False 时跳过全量预测与 pred_df 生成：
    OOF fold 训练只需要 fold 内验证集预测，传全量 df 会导致每个 fold 都
    对全量数据做一次预测 + 生成 644 万行 DataFrame，9 次叠加是 OOM 主因之一。
    """
    logger.info("--- Training %s ---", model_type)
    t0 = time.time()
    if validate_training_target_contract is not None:
        validate_training_target_contract(
            cfg, model_type, (cfg.get("model") or {}).get("types")
        )

    _optuna_result = None
    # 排序损失：按 trade_date 排序 + 传日期分组（与 train_model 同口径）。
    _rank_groups = None
    if _is_rank_loss(cfg, model_type):
        train_df = train_df.sort_values("trade_date", kind="stable").reset_index(drop=True)
        val_df = val_df.sort_values("trade_date", kind="stable").reset_index(drop=True)
        _rank_groups = (
            train_df["trade_date"].to_numpy(),
            val_df["trade_date"].to_numpy(),
        )
    _prep_cfg = cfg.get("preprocessing") or {}
    _warn_sequence_preprocessing(model_type, _prep_cfg)
    fill_values, X_train, y_train, X_val, y_val, _fill = _prepare_arrays(
        train_df, val_df, features,
        prep_cfg={} if prep_already_done else _prep_cfg,
        extra_frames=[] if prep_already_done else [test_df, df],
        clip_value=feature_clip_for(model_type),
    )
    _sample_weight = _maybe_build_sample_weights(cfg, train_df, val_df)

    if model_type in ("lightgbm", "xgboost", "catboost"):
        # Optuna 自动超参搜索：显式 optuna.enabled=true 时，先搜索最优参数再训练。
        # _train_single_model 的 OOF fold（need_full_pred=False）不触发，避免重复搜索。
        _optuna_cfg = cfg.get("optuna", {}) or {}
        if _optuna_cfg.get("enabled") and need_full_pred:
            _optuna_result = _tune_tree_hyperparams(
                cfg, model_type, features, X_train, y_train, X_val, y_val, val_df
            )
            if _optuna_result and _optuna_result.get("best_params"):
                # 将最优参数合并进模型参数后重新训练
                _best = _optuna_result["best_params"]
                _merge_cfg = dict(cfg)
                _model_cfg = dict(cfg.get("model", {}))
                if model_type == "lightgbm":
                    _model_cfg["params"] = {**(_model_cfg.get("params") or {}), **_best}
                elif model_type == "xgboost":
                    _model_cfg["xgb_params"] = {**(_model_cfg.get("xgb_params") or {}), **_best}
                elif model_type == "catboost":
                    _model_cfg["catboost_params"] = {**(_model_cfg.get("catboost_params") or {}), **_best}
                _merge_cfg["model"] = _model_cfg
                cfg = _merge_cfg
        # B2：树组查表分派（optuna 预搜索保持原逻辑）
        model = _dispatch_gbdt_sklearn(cfg, model_type, features, X_train, y_train, X_val, y_val, groups=_rank_groups, sample_weight=_sample_weight)
    elif model_type in ("linear", "random_forest", "mlp"):
        model = _dispatch_gbdt_sklearn(cfg, model_type, features, X_train, y_train, X_val, y_val, groups=_rank_groups, sample_weight=_sample_weight)
    elif model_type == "nativetft":
        del X_train, X_val
        _trim_memory("before DL dispatch (single tft)")
        return _dispatch_dl(cfg, model_type, features, train_df, val_df, test_df, df, fill_values, hardware, single=True, t_start=t0)
    elif model_type in _DL_MODEL_TYPES:
        # 同 train_model：DL 不用 X 矩阵，dispatch 前释放（省 ~7.8GB）
        del X_train, X_val
        _trim_memory("before DL dispatch (single)")
        return _dispatch_dl(cfg, model_type, features, train_df, val_df, test_df, df, fill_values, hardware, single=True, t_start=t0)
    else:
        raise ValueError(f"Unsupported model_type: {model_type}")

    del X_train, X_val
    _trim_memory("after training (single)")

    # 树/MLP 模型预测：分块（同 train_model，防 MLP 全帧 float64 放大，v9 实证）
    y_train_pred = _predict_chunked_frame(model, train_df, model_type, features, _fill)
    y_val_pred = _predict_chunked_frame(model, val_df, model_type, features, _fill)
    y_test_pred = _predict_chunked_frame(model, test_df, model_type, features, _fill)
    train_m = _compute_metrics(train_df, y_train, y_train_pred)
    val_m = _compute_metrics(val_df, y_val, y_val_pred)
    test_m = _compute_metrics(test_df, test_df["label"].astype("float32").to_numpy(), y_test_pred)

    # 全量预测（pred_df）只在需要时生成：OOF fold 训练不需要，跳过可避免
    # 每个 fold 对全量数据(644万行)预测+拷贝，9次叠加是 OOM 主因
    if need_full_pred:
        # 生成全窗口预测（label_return 若在：评估报告的真实收益口径）
        _fp_cols = ["symbol", "trade_date", "label"] + _eval_extra_cols(df)
        full_pred_df = df[_fp_cols].copy()
        # 分块预测：同 train_model（整帧临时 → 100 日/块），训练后阶段峰值再降 ~8GB；
        # 按掩码位置回填（df 按 symbol 排序、日期交错，拼接会错位）
        _pred_out = np.empty(len(df), dtype=np.float64)
        _uniq_dates = pd.Index(df["trade_date"].unique())
        for _i in range(0, len(_uniq_dates), 100):
            _chunk_mask = df["trade_date"].isin(_uniq_dates[_i : _i + 100]).to_numpy()
            _pred_out[_chunk_mask] = _predict_with_model(
                model, _fill(df.loc[_chunk_mask]), model_type, features
            )
        full_pred_df["pred"] = _pred_out
        full_pred_df["split"] = "train"
        full_pred_df.loc[
            (full_pred_df["trade_date"] >= val_df["trade_date"].min()) &
            (full_pred_df["trade_date"] <= val_df["trade_date"].max()), "split"] = "valid"
        full_pred_df.loc[
            (full_pred_df["trade_date"] >= test_df["trade_date"].min()) &
            (full_pred_df["trade_date"] <= test_df["trade_date"].max()), "split"] = "test"
    else:
        full_pred_df = None

    best_iteration = getattr(model, "best_iteration", None)
    if best_iteration is None and hasattr(model, "get_best_iteration"):
        try:
            best_iteration = model.get_best_iteration()
        except Exception:
            best_iteration = None

    elapsed = time.time() - t0
    logger.info("%s finished in %.2fs, best_iter=%s, val_ic=%.4f, val_icir=%.4f",
                model_type, elapsed, best_iteration, val_m["ic"], val_m["rank_icir"])

    return {
        "model_type": model_type,
        "model": model,
        "fill_values": fill_values,
        "train_m": train_m,
        "val_m": val_m,
        "test_m": test_m,
        "pred_df": _frame_with_range_index(full_pred_df) if full_pred_df is not None else None,
        "split_frames": {"train": _frame_with_range_index(train_df), "valid": _frame_with_range_index(val_df), "test": _frame_with_range_index(test_df)},
        "best_iteration": best_iteration,
        "optuna": _optuna_result,
        "elapsed": elapsed,
    }


def train_multi_models(
    df: pd.DataFrame,
    features: list[str],
    cfg: dict,
    hardware: dict | None = None,
) -> dict[str, Any]:
    """多模型并行训练：数据加载一次，依次训练多个模型，生成对比报告。

    返回 dict 包含：
    - models: {model_type: {model, fill_values, metrics, pred_df, ...}}
    - comparison: 对比报告
    - primary_model_type: 最佳模型类型
    """
    # 前视泄漏硬闸：与 train_model 同一口径（多模型入口单独覆盖）。
    assert_no_feature_leak(features)
    model_cfg = cfg.get("model", {})
    model_types_raw = model_cfg.get("types", [model_cfg.get("type", "lightgbm")])
    if isinstance(model_types_raw, str):
        model_types_raw = [model_types_raw]
    model_types = [str(t).strip().lower() for t in model_types_raw]

    # 验证
    for mt in model_types:
        if mt not in _ALL_MODEL_TYPES:
            raise ValueError(f"Unsupported model_type: {mt}")

    ensemble_method = str(model_cfg.get("ensemble", "none")).strip().lower()
    if ensemble_method not in ("none", "stacking", "blending", "voting"):
        raise ValueError(f"Unsupported ensemble method: {ensemble_method}")

    logger.info("=== Multi-Model Training: %s ===", model_types)
    logger.info("Ensemble method: %s", ensemble_method)

    # 截面预处理：多模型共享同一份全帧，先处理再切分（与 train_model 同口径），
    # 避免 train/val/test/full 四遍重复；label_drop_extreme_pct>0 时回退逐帧路径。
    _prep_cfg = cfg.get("preprocessing") or {}
    _prep_before_split = preprocess_before_split_enabled(
        _prep_cfg, cfg.get("label") or {}
    )
    if _prep_before_split:
        df = preprocess_frame(df, features, _prep_cfg)
        logger.info(
            "Cross-sectional preprocessing applied to full frame before split "
            "(multi-model single pass)"
        )

    # 数据切分（共享）
    train_df, val_df, test_df = _split_data(df, cfg)

    # 依次训练每个模型
    model_results: dict[str, dict] = {}
    for mt in model_types:
        model_results[mt] = _train_single_model(
            mt, train_df, val_df, test_df, df, features, cfg,
            hardware=hardware, prep_already_done=_prep_before_split,
        )
        # DL 权重由训练器固定写到 model.pth（model_trainers/trainers_dl.py），
        # 多模型循环里会被下一个模型**覆盖**，而下游保存阶段是「_save_model 返回
        # model.pth，再改名成 model_{type}.pth」——于是只有第一个 DL 模型能改名
        # 成功，其余 FileNotFoundError 整任务失败。
        # 这里在该模型预测已完成之后（_train_single_model 内部已跑完 _predict_dl）
        # 立即按类型改名，保证每个 DL 模型留下自己的权重文件。
        if mt in _DL_MODEL_TYPES and mt != "mlp":
            _ws = _workspace_from_cfg(cfg)
            _src = _ws / "model.pth"
            if _src.is_file():
                _src.replace(_ws / f"model_{mt}.pth")

    # 生成对比报告
    comparison_rows = []
    _num_boost_round = int(model_cfg.get("num_boost_round", 1000) or 1000)
    for mt, res in model_results.items():
        vm = res["val_m"]
        # 过拟合诊断：train/val rank IC 差 + 早停轮次比例（只标记，不自动改参）
        _diag = overfit_diagnostics(
            res.get("train_m") or {},
            vm,
            best_iteration=res.get("best_iteration"),
            num_boost_round=_num_boost_round if mt in ("lightgbm", "xgboost", "catboost") else None,
        )
        res["diagnostics"] = _diag
        if _diag["overfit_flags"]:
            logger.warning(
                "过拟合诊断 %s: %s（train_rank_ic=%s val_rank_ic=%s gap=%s best_iter=%s）",
                mt,
                ", ".join(_diag["overfit_flags"]),
                _diag["train_rank_ic"],
                _diag["val_rank_ic"],
                _diag["rank_ic_gap"],
                _diag["best_iteration"],
            )
        comparison_rows.append({
            "model_type": mt,
            "val_ic": round(vm["ic"], 6),
            "val_rank_ic": round(vm["rank_ic"], 6),
            "val_rank_icir": round(vm["rank_icir"], 4),
            "val_rmse": round(vm["rmse"], 6),
            "val_auc": round(vm["auc"], 6),
            "test_ic": round(res["test_m"]["ic"], 6),
            "test_rank_ic": round(res["test_m"]["rank_ic"], 6),
            "test_rank_icir": round(res["test_m"]["rank_icir"], 4),
            "train_rank_ic": None if _diag["train_rank_ic"] is None else round(_diag["train_rank_ic"], 6),
            "rank_ic_gap": None if _diag["rank_ic_gap"] is None else round(_diag["rank_ic_gap"], 6),
            "best_iteration": _diag["best_iteration"],
            "best_iter_ratio": _diag["best_iter_ratio"],
            "overfit_flags": _diag["overfit_flags"],
            "elapsed_seconds": round(res["elapsed"], 1),
        })

    # 按 ICIR 排序确定最佳模型
    comparison_rows.sort(key=lambda r: abs(r["val_rank_icir"]), reverse=True)
    best = comparison_rows[0]["model_type"]

    logger.info("=== Model Comparison ===")
    logger.info("%-12s %10s %10s %10s %10s", "Model", "Val IC", "RankIC", "ICIR", "Time(s)")
    for row in comparison_rows:
        logger.info("%-12s %10.4f %10.4f %10.4f %10.1f",
                    row["model_type"], row["val_ic"], row["val_rank_ic"], row["val_rank_icir"], row["elapsed_seconds"])
    logger.info("Best model: %s (val_icir=%.4f)", best, comparison_rows[0]["val_rank_icir"])

    return {
        "models": model_results,
        "comparison": comparison_rows,
        "primary_model_type": best,
        "model_types": model_types,
        "ensemble_method": ensemble_method,
        "split_frames": {"train": _frame_with_range_index(train_df), "valid": _frame_with_range_index(val_df), "test": _frame_with_range_index(test_df)},
    }


def _generate_oof_predictions(
    model_type: str,
    train_df: pd.DataFrame,
    features: list[str],
    cfg: dict,
    n_folds: int = 3,
    hardware: dict | None = None,
    prep_already_done: bool = False,
) -> pd.Series:
    """时序扩展窗口 K-Fold 生成 OOF 预测。

    返回与 train_df 等长的 OOF 预测（fold 未覆盖部分为 NaN）。

    标签是未来 h 日收益（cfg.label.target_horizon_days），且最早 T+1 执行，
    因此训练集末尾必须 purge 掉 h + 1 个交易日：它们的标签窗口与验证集重叠，
    否则元模型在验证/测试上的评估会被高估。
    """
    dates = sorted(train_df["trade_date"].unique())
    n_dates = len(dates)
    if n_dates < n_folds + 1:
        logger.warning("Too few dates (%d) for %d folds, reducing to %d", n_dates, n_folds, max(1, n_dates - 1))
        n_folds = max(1, n_dates - 1)

    horizon = int((cfg.get("label", {}) or {}).get("target_horizon_days") or 1)
    # 与主切分/embargo 同口径：标签跨 h 日 + T+1 执行滞后，purge 必须含 lag。
    purge = max(0, horizon + _EXECUTION_LAG_DAYS)
    fold_size = n_dates // (n_folds + 1)
    oof_pred = pd.Series(np.nan, index=train_df.index, name="oof_pred")

    for fold_i in range(n_folds):
        train_end_idx = fold_size * (fold_i + 1)
        val_start_idx = train_end_idx
        val_end_idx = min(train_end_idx + fold_size, n_dates)

        if val_end_idx <= val_start_idx:
            continue

        train_dates = set(dates[: max(0, train_end_idx - purge)])
        val_dates = set(dates[val_start_idx:val_end_idx])

        fold_train = train_df[train_df["trade_date"].isin(train_dates)]
        fold_val = train_df[train_df["trade_date"].isin(val_dates)]

        if len(fold_train) < 100 or len(fold_val) < 10:
            logger.warning("Fold %d too small (train=%d, val=%d), skipping", fold_i, len(fold_train), len(fold_val))
            continue

        # 训练 fold 基模型：OOF 只需要 fold 内验证集预测，跳过全量 pred_df 生成
        # （fold 传全量 df 会对 644 万行做全量预测 + 拷贝，9 次叠加是 OOM 主因）
        fold_result = _train_single_model(
            model_type, fold_train, fold_val, fold_val,
            train_df, features, cfg, hardware=hardware, need_full_pred=False,
            prep_already_done=prep_already_done,
        )
        fold_model = fold_result["model"]
        fill_values = fold_result["fill_values"]

        # 预测 fold 验证集
        X_val = fold_val[features].fillna(fill_values).values
        fold_pred = np.asarray(
            _predict_with_model(fold_model, X_val, model_type, features)
        ).flatten()

        oof_pred.iloc[fold_val.index] = fold_pred
        logger.info("OOF fold %d: train=%d dates (purged %d), val=%d dates, pred_rows=%d",
                     fold_i, len(train_dates), purge, len(val_dates), len(fold_val))

    return oof_pred


def train_stacking(
    df: pd.DataFrame,
    features: list[str],
    cfg: dict,
    model_types: list[str],
    n_folds: int = 3,
    hardware: dict | None = None,
) -> dict[str, Any]:
    """Stacking 集成训练：时序 K-Fold OOF + Ridge 元学习器。

    流程：
    1. 数据切分 train/val/test
    2. 对每个基模型生成 OOF 预测（时序扩展窗口）+ 训练全量基模型
    3. 构建元特征矩阵 [oof_lgb, oof_xgb, oof_cbm]
    4. 训练 Ridge 元学习器
    5. 在 val/test 上评估集成效果
    """
    from sklearn.linear_model import Ridge

    model_cfg = cfg.get("model", {})
    # 截面预处理：stacking 多个基模型共享同一全帧，先处理再切分（同 train_model）。
    _prep_cfg = cfg.get("preprocessing") or {}
    _prep_before_split = preprocess_before_split_enabled(
        _prep_cfg, cfg.get("label") or {}
    )
    if _prep_before_split:
        df = preprocess_frame(df, features, _prep_cfg)
        logger.info(
            "Cross-sectional preprocessing applied to full frame before split "
            "(stacking single pass)"
        )
    train_df, val_df, test_df = _split_data(df, cfg)

    # Step 1: 生成各基模型 OOF 预测 + 全量基模型
    oof_preds: dict[str, pd.Series] = {}
    base_fill_values: dict[str, dict] = {}
    base_results: dict[str, dict] = {}

    for mt in model_types:
        logger.info("=== Stacking: generating OOF for %s ===", mt)
        oof_preds[mt] = _generate_oof_predictions(
            mt, train_df, features, cfg, n_folds=n_folds, hardware=hardware,
            prep_already_done=_prep_before_split,
        )
        gc.collect()

        # 全量基模型：既用于 val/test 评估，也是保存/推理时使用的模型。
        # stacking 用 OOF 构建元特征，不需要 base 的 pred_df，跳过全量预测省内存
        base_result = _train_single_model(
            mt, train_df, val_df, test_df, df, features, cfg, hardware=hardware,
            need_full_pred=False, prep_already_done=_prep_before_split,
        )
        # stacking 用 OOF 构建元特征，pred_df（全量1000万行预测）不再需要，
        # 立即释放降低峰值内存，避免 3 个模型累积后 OOM
        base_result.pop("pred_df", None)
        base_result.pop("full_pred_df", None)
        base_results[mt] = base_result
        base_fill_values[mt] = base_result["fill_values"]
        logger.info("Base model %s: val_icir=%.4f, test_icir=%.4f",
                     mt, base_result["val_m"]["rank_icir"], base_result["test_m"]["rank_icir"])
        gc.collect()

    base_models: dict[str, Any] = {mt: base_results[mt]["model"] for mt in model_types}

    # Step 2: 构建元特征矩阵（OOF 预测作为特征）
    meta_features_train = pd.DataFrame({
        f"oof_{mt}": oof_preds[mt] for mt in model_types
    })
    # 去除 NaN 行（某些 fold 未覆盖的样本）
    valid_mask = meta_features_train.notna().all(axis=1)
    meta_X_train = meta_features_train[valid_mask].values
    label_col = "label"
    meta_y_train = train_df.loc[valid_mask, label_col].values

    logger.info("Meta-learner training samples: %d (from %d train samples)",
                len(meta_y_train), len(train_df))

    # Step 3: 训练 Ridge 元学习器（alpha 可配，默认 1.0）
    meta_alpha = float(model_cfg.get("meta_alpha", 1.0))
    meta_model = Ridge(alpha=meta_alpha, fit_intercept=True, random_state=42)
    meta_model.fit(meta_X_train, meta_y_train)
    logger.info("Ridge meta-learner (alpha=%.3f) coefficients: %s", meta_alpha, dict(zip(
        [f"oof_{mt}" for mt in model_types], meta_model.coef_.round(4)
    )))

    # Step 4: 在 val/test 上评估集成
    def _predict_base(model_type: str, data_df: pd.DataFrame) -> np.ndarray:
        fv = base_fill_values[model_type]
        X = data_df[features].fillna(fv).values
        model = base_models[model_type]
        return np.asarray(_predict_with_model(model, X, model_type, features)).flatten()

    # Val 集成预测
    val_base_preds = {mt: _predict_base(mt, val_df) for mt in model_types}
    meta_X_val = np.column_stack([val_base_preds[mt] for mt in model_types])
    val_ensemble_pred = meta_model.predict(meta_X_val)

    # Test 集成预测
    test_base_preds = {mt: _predict_base(mt, test_df) for mt in model_types}
    meta_X_test = np.column_stack([test_base_preds[mt] for mt in model_types])
    test_ensemble_pred = meta_model.predict(meta_X_test)

    # 评估集成指标（与主训练路径同口径：IC/RankIC 逐日计算后求 ICIR）
    val_ensemble_m = _compute_metrics(val_df, val_df[label_col].values, val_ensemble_pred)
    test_ensemble_m = _compute_metrics(test_df, test_df[label_col].values, test_ensemble_pred)

    logger.info("=== Stacking Ensemble Results ===")
    logger.info("Val:  IC=%.4f, RankIC=%.4f, ICIR=%.4f", val_ensemble_m["ic"], val_ensemble_m["rank_ic"], val_ensemble_m["rank_icir"])
    logger.info("Test: IC=%.4f, RankIC=%.4f, ICIR=%.4f", test_ensemble_m["ic"], test_ensemble_m["rank_ic"], test_ensemble_m["rank_icir"])

    # 对比：最佳单模型 vs 集成
    best_single = max(base_results.items(), key=lambda x: abs(x[1]["val_m"]["rank_icir"]))
    logger.info("Best single (%s): val_icir=%.4f vs Stacking: val_icir=%.4f",
                best_single[0], best_single[1]["val_m"]["rank_icir"], val_ensemble_m["rank_icir"])

    # 构建全量预测 DataFrame（val/test 用集成预测，train 用 OOF 集成预测）
    # train/val/test 已 reset_index 且 df 按 symbol 排序，不能按位置索引回 df，
    # 必须按 (symbol, trade_date) 对齐，否则预测会写到错误的行上。
    oof_ensemble = meta_model.predict(meta_X_train)
    pred_parts = pd.concat([
        pd.DataFrame({
            "trade_date": train_df.loc[valid_mask, "trade_date"].values,
            "symbol": train_df.loc[valid_mask, "symbol"].values,
            "pred": oof_ensemble,
        }),
        pd.DataFrame({
            "trade_date": val_df["trade_date"].values,
            "symbol": val_df["symbol"].values,
            "pred": val_ensemble_pred,
        }),
        pd.DataFrame({
            "trade_date": test_df["trade_date"].values,
            "symbol": test_df["symbol"].values,
            "pred": test_ensemble_pred,
        }),
    ], ignore_index=True)
    # 评估链（eval_report / eval_arms_ic / stage_* 复盘脚本）需要 label/label_return/split：
    # 只发 trade_date/symbol/pred 会让 stacking 的预测产物在整条评估链上**静默缺席**
    # （单模型路径一直在发这三列，这里对齐；split 边界与单模型一致按 val/test 日期区间划）。
    _fp_cols = ["trade_date", "symbol", label_col] + _eval_extra_cols(df)
    pred_df = df[_fp_cols].merge(
        pred_parts, on=["trade_date", "symbol"], how="left"
    )
    pred_df["split"] = "train"
    pred_df.loc[
        (pred_df["trade_date"] >= val_df["trade_date"].min())
        & (pred_df["trade_date"] <= val_df["trade_date"].max()), "split"
    ] = "valid"
    pred_df.loc[
        (pred_df["trade_date"] >= test_df["trade_date"].min())
        & (pred_df["trade_date"] <= test_df["trade_date"].max()), "split"
    ] = "test"

    # 保存 OOF 预测（诊断用）
    oof_df = pd.DataFrame({
        "trade_date": train_df["trade_date"],
        "symbol": train_df["symbol"],
        **{f"oof_{mt}": oof_preds[mt] for mt in model_types},
        "label": train_df[label_col],
    })
    ws = _workspace_from_cfg(cfg)
    oof_path = ws / "oof_predictions.parquet"
    oof_df.to_parquet(oof_path, engine="pyarrow", compression="zstd", index=False)
    logger.info("OOF predictions saved to %s", oof_path)

    # 保存元学习器
    import pickle
    meta_model_path = ws / "meta_model.pkl"
    with open(meta_model_path, "wb") as f:
        pickle.dump({
            "model": meta_model,
            "model_types": model_types,
            "n_folds": n_folds,
        }, f)
    logger.info("Meta-learner saved to %s", meta_model_path)

    # 生成对比报告
    comparison_rows = []
    for mt, res in base_results.items():
        vm = res["val_m"]
        comparison_rows.append({
            "model_type": mt,
            "val_ic": round(vm["ic"], 6),
            "val_rank_ic": round(vm["rank_ic"], 6),
            "val_rank_icir": round(vm["rank_icir"], 4),
            "val_rmse": round(vm["rmse"], 6),
            "val_auc": round(vm["auc"], 6),
            "test_ic": round(res["test_m"]["ic"], 6),
            "test_rank_ic": round(res["test_m"]["rank_ic"], 6),
            "test_rank_icir": round(res["test_m"]["rank_icir"], 4),
            "elapsed_seconds": round(res["elapsed"], 1),
        })
    comparison_rows.append({
        "model_type": "stacking_ensemble",
        "val_ic": round(val_ensemble_m["ic"], 6),
        "val_rank_ic": round(val_ensemble_m["rank_ic"], 6),
        "val_rank_icir": round(val_ensemble_m["rank_icir"], 4),
        "val_rmse": round(val_ensemble_m["rmse"], 6),
        "val_auc": round(val_ensemble_m["auc"], 6),
        "test_ic": round(test_ensemble_m["ic"], 6),
        "test_rank_ic": round(test_ensemble_m["rank_ic"], 6),
        "test_rank_icir": round(test_ensemble_m["rank_icir"], 4),
        "elapsed_seconds": 0.0,
    })
    comparison_rows.sort(key=lambda r: abs(r["val_rank_icir"]), reverse=True)

    best_type = comparison_rows[0]["model_type"]
    primary_type = best_type if best_type in model_types else model_types[0]

    return {
        "models": base_results,
        "base_models": base_models,
        "base_fill_values": base_fill_values,
        "meta_model": meta_model,
        "comparison": comparison_rows,
        "primary_model_type": primary_type,
        "model_types": model_types,
        "ensemble_method": "stacking",
        "val_ensemble_m": val_ensemble_m,
        "test_ensemble_m": test_ensemble_m,
        "pred_df": pred_df,
        "oof_preds": oof_preds,
        "split_frames": {"train": _frame_with_range_index(train_df), "valid": _frame_with_range_index(val_df), "test": _frame_with_range_index(test_df)},
    }


# ── 主入口 ────────────────────────────────────────────────────────────────────
def _score_direction_from_ic(ic: Any) -> str:
    """与 model_trainers/metrics.py 同口径：验证集 IC < 0 即反向模型。"""
    try:
        v = float(ic)
    except (TypeError, ValueError):
        return "normal"
    if v != v:  # NaN
        return "normal"
    return "reversed" if v < 0 else "normal"


def _apply_score_direction(df: pd.DataFrame, direction: str) -> pd.DataFrame:
    """反向模型的预测列取负，使「正分=看涨」在该模型的预测产物里也成立。

    `pred.parquet` 是全平台读取该模型分数序列的来源（个股预测直读、多模型分数曲线、
    共识矩阵），符号必须在这里就修正 —— 只在推理模板里翻转的话，走 pred 直读的
    路径拿到的仍然是反的。
    """
    if direction != "reversed" or df is None or "pred" not in df.columns:
        return df
    out = df.copy()
    out["pred"] = -out["pred"]
    return out


def main() -> int:
    # 最早期诊断日志：在任何处理之前打印，确保 Batch 环境中一定能看到
    print(f"[BOOT] python={sys.version}", flush=True)
    print(f"[BOOT] argv={sys.argv}", flush=True)

    parser = argparse.ArgumentParser(description="QuantMind Training — YAML config driven")
    parser.add_argument("--config", required=False, help="Path to config.yaml")
    try:
        args, unknown_args = parser.parse_known_args()
    except SystemExit as exc:
        if int(getattr(exc, "code", 1) or 0) == 0:
            return 0
        # Batch 运行时偶发注入畸形参数（如缺失值的已知 flag）会触发 argparse 退出码 2。
        # 这里降级为环境变量驱动启动，避免任务在入口阶段直接失败。
        logger.warning(f"Argparse failed with argv={sys.argv}; fallback to env-driven args")
        args = argparse.Namespace(config=None)
        unknown_args = []
    if unknown_args:
        logger.warning(f"Ignoring unknown CLI args from runtime: {unknown_args}")

    # 本地挂载 config.yaml，CLI 参数作为可选覆盖
    cfg_path = Path(args.config) if args.config else Path("/tmp/config.yaml")

    run_id     = "unknown"
    result: dict = {}
    callback_url    = ""
    callback_secret = ""
    _validate_only = False
    result_path = _workspace_from_cfg() / "result.json"

    try:
        if not cfg_path.exists():
            raise RuntimeError(f"Config file not found: {cfg_path}")
        cfg = yaml.safe_load(cfg_path.read_text())
        _apply_label_formula_overrides(cfg)

        # B1 配置校验门：与 api 侧同一 TrainingConfig 双端复用，非法枚举等纯输入
        # 错误在启动秒级失败，而不是数据加载后才抛。校验只做 gate，不改写 cfg，
        # 下游逻辑零改动。兼容镜像（无 backend/shared）降级跳过。
        try:
            from backend.shared.training.schemas import TrainingConfig

            TrainingConfig.from_dict(cfg)
        except ImportError:
            logger.warning("training schemas unavailable (compat image); skip config validation")
        except Exception as exc:
            raise RuntimeError(f"Invalid training config: {exc}") from exc

        # Target Contract 自校验：新路径严格（hash/字段/能力），legacy 只告警能力冲突。
        _target_contract = None
        if validate_training_target_contract is not None:
            _target_contract = validate_training_target_contract(
                cfg,
                str((cfg.get("model") or {}).get("type") or "lightgbm"),
                (cfg.get("model") or {}).get("types"),
            )
            logger.info(
                "Target contract: id=%s version=%s hash=%s legacy=%s",
                _target_contract.target_id,
                _target_contract.version,
                _target_contract.effective_hash[:12],
                _target_contract.legacy,
            )
            if str(os.getenv("QM_TRAIN_VALIDATE_ONLY") or "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            ):
                _validate_only = True
                result = {
                    "status": "validated",
                    "run_id": str(cfg.get("run_id") or "unknown"),
                    "target_contract": {
                        "target_id": _target_contract.target_id,
                        "target_version": _target_contract.version,
                        "target_hash": _target_contract.effective_hash,
                        "legacy": _target_contract.legacy,
                    },
                }
                logger.info(
                    "TARGET_CONTRACT_OK target_id=%s target_version=%s target_hash=%s legacy=%s",
                    _target_contract.target_id,
                    _target_contract.version,
                    _target_contract.effective_hash,
                    _target_contract.legacy,
                )
                return 0
        else:
            logger.warning(
                "target contract module unavailable (compat image); skip target validation"
            )

        run_id          = cfg.get("run_id", "unknown")
        job_name        = cfg.get("job_name", "unnamed")
        result_path     = Path(cfg.get("output", {}).get("result_path", "/workspace/result.json"))
        workspace = _workspace_from_cfg(cfg, result_path)
        os.environ["QM_TRAIN_WORKSPACE"] = str(workspace)
        callback_url    = cfg.get("callback", {}).get("url", "")
        callback_secret = cfg.get("callback", {}).get("secret", "")

        logger.info("=== QuantMind Training Start ===")
        logger.info(f"run_id={run_id}  job={job_name}  config={cfg_path}  workspace={workspace}")

        # 全局随机种子：保证同一配置下训练可复现（种子可配置，默认 42）
        _seed = int((cfg.get("seed") or 42))
        random.seed(_seed)
        np.random.seed(_seed)
        try:
            torch.manual_seed(_seed)
        except Exception:
            pass
        logger.info("Global random seed set to %d", _seed)

        # 硬件环境检测
        hardware = detect_hardware()

        # 数据加载（特征列自动补齐基础6列）
        submitted_features = list(dict.fromkeys([str(item).strip() for item in (cfg["data"].get("features", []) or []) if str(item).strip()]))
        factor_source = str((cfg.get("data", {}) or {}).get("factor_source") or "").strip()
        if factor_source:
            # Factor catalog already owns the selected raw QuantDB fields.
            auto_appended_features = []
            features = submitted_features
        else:
            auto_appended_features = [feature for feature in TRAINING_BASE_FEATURES if feature not in submitted_features]
            features = list(dict.fromkeys(TRAINING_BASE_FEATURES + submitted_features))
        source_mode = str((cfg.get("data", {}) or {}).get("source_mode") or "LOCAL").strip().upper()
        local_data_dir = str((cfg.get("data", {}) or {}).get("local_dir") or "").strip() or None
        explain_cfg = _normalize_explain_cfg(cfg.get("explain") or {})
        context_cfg = cfg.get("context", {}) or {}
        market = str(context_cfg.get("market", "CN")).upper()

        _cache_dir = cfg.get("cache", {}).get("dir")
        if str(_cache_dir or "") == "/tmp" and os.path.isdir("/workspace"):
            _cache_dir = "/workspace/cache"
            os.makedirs(_cache_dir, exist_ok=True)
        df, valid_features = load_data(
            cfg["data"]["train_start"],
            cfg["data"]["train_end"],
            features,
            target_horizon_days=int((cfg.get("label", {}) or {}).get("target_horizon_days") or 1),
            target_mode=str((cfg.get("label", {}) or {}).get("target_mode") or "return"),
            label_transform=str((cfg.get("label", {}) or {}).get("label_transform") or "rank"),
            label_top_pct=float((cfg.get("label", {}) or {}).get("label_top_pct") or 0.2),
            execution_price=str((cfg.get("label", {}) or {}).get("execution_price") or "close"),
            target_hash=str((cfg.get("label", {}) or {}).get("target_hash") or ""),
            cache_dir=_cache_dir,
            valid_end=cfg.get("split", {}).get("valid", [None, None])[1],
            test_end=cfg.get("split", {}).get("test", [None, None])[1],
            source_mode=source_mode,
            local_dir=local_data_dir,
            market=market,
            industry_as_feature=bool(cfg.get("context", {}).get("industry_as_feature", False)),
            factor_source=factor_source or None,
            quantdb_dir=str((cfg.get("data", {}) or {}).get("quantdb_dir") or "").strip() or None,
            factor_field_sources=(cfg.get("data", {}) or {}).get("factor_field_sources") or None,
            # 全局股票池（P3）：编排器已把池解析成代码列表随 config.yaml 传入
            pool_symbols=(cfg.get("data", {}) or {}).get("pool_symbols") or None,
        )
        _trim_memory("after load")

        # ── 标签诊断（训练前硬门）：NaN/正类率/每日截面/top-tail 稳定性 ──
        if compute_label_stats is not None:
            _label_cfg = cfg.get("label") or {}
            _split_cfg = cfg.get("split") or {}
            _test_range = _split_cfg.get("test") or [None, None]
            _diag_gate = str(
                os.getenv("QM_LABEL_DIAGNOSTIC_GATE") or "strict"
            ).strip().lower()
            try:
                _label_stats = compute_label_stats(
                    df,
                    target_mode=str(_label_cfg.get("target_mode") or "return"),
                    transform_type=str(_label_cfg.get("label_transform") or "rank"),
                    top_pct=float(_label_cfg.get("label_top_pct") or 0.2),
                    test_start=_test_range[0],
                    test_end=_test_range[1],
                    horizon_days=int(_label_cfg.get("target_horizon_days") or 1),
                    lag_days=_EXECUTION_LAG_DAYS,
                )
                _label_stats = enforce_label_diagnostics(
                    _label_stats,
                    target_mode=str(_label_cfg.get("target_mode") or "return"),
                    transform_type=str(_label_cfg.get("label_transform") or "rank"),
                    gate_mode=_diag_gate,
                    market=market,
                )
            except LabelDiagnosticError as exc:
                raise RuntimeError(f"{exc.code}: {exc.message}") from exc
            cfg["_label_diagnostics"] = _label_stats
            logger.info(
                "Label diagnostics: rows=%s valid=%s nan=%.4f daily_min=%s pos=%s warnings=%s",
                _label_stats.get("rows"),
                _label_stats.get("label_valid_rows"),
                float(_label_stats.get("nan_ratio") or 0.0),
                _label_stats.get("daily_count_min"),
                _label_stats.get("pos_rate"),
                _label_stats.get("warnings"),
            )

        # ─ 行业编码开关：load_data 只负责 merge 列，不会自动进入特征集 ──
        # 此前 ind_code_l1 从未被加入 valid_features，开关空转。
        # 此处显式补入（要求 CatBoost 侧已声明 cat_features，见 trainers_gbdt）。
        if bool(context_cfg.get("industry_as_feature", False)):
            if "ind_code_l1" in df.columns and "ind_code_l1" not in valid_features:
                valid_features = [*valid_features, "ind_code_l1"]
                logger.info("industry_as_feature enabled: appended ind_code_l1 to features")
            elif "ind_code_l1" not in df.columns:
                logger.warning(
                    "industry_as_feature enabled but ind_code_l1 unavailable in data; continuing without it"
                )

        # ── 因子筛选 ──
        factor_selection_cfg = cfg.get("factor_selection", {}) or {}
        factor_selection_method = str(factor_selection_cfg.get("method", "")).strip().lower()
        factor_selection_report: dict[str, Any] | None = None
        if factor_selection_method in ("ic_icir", "combined") or submitted_features and len(submitted_features) == 1 and submitted_features[0].lower().startswith("auto_top"):
            n_top = int(factor_selection_cfg.get("n_top", 80))
            ic_thresh = float(factor_selection_cfg.get("ic_threshold", 0.01))
            icir_thresh = float(factor_selection_cfg.get("icir_threshold", 0.15))
            corr_thresh = float(factor_selection_cfg.get("correlation_threshold", 0.9))
            # 质量闸门（PFS 扰动保真度 / DH 多样性增益，见 data/factor_quality.py）：
            # 默认开启；字符串 "false"/"0"/"off" 一律按关闭解析（防 bool("false")=True 坑）
            _falsey = ("0", "false", "no", "off")
            pfs_enabled = str(factor_selection_cfg.get("pfs_enabled", True)).strip().lower() not in _falsey
            pfs_threshold = float(factor_selection_cfg.get("pfs_threshold", 0.9))
            dh_enabled = str(factor_selection_cfg.get("dh_enabled", True)).strip().lower() not in _falsey
            dh_min_gain = float(factor_selection_cfg.get("dh_min_gain", 0.1))
            logger.info(
                "=== Auto Factor Selection: top-%d (pfs=%s@%.2f, dh=%s@%.2f) ===",
                n_top, pfs_enabled, pfs_threshold, dh_enabled, dh_min_gain,
            )
            # 特征选择属于拟合过程的一部分：只能看到训练段。此前直接把完整
            # train/valid/test df 传入，会让 test 标签影响入选因子及最终样本外指标。
            selection_train_df, _, _ = _split_data(df, cfg)
            valid_features, factor_selection_report = select_top_factors(
                selection_train_df, valid_features, label_col="label",
                n_top=n_top, ic_threshold=ic_thresh,
                icir_threshold=icir_thresh, correlation_threshold=corr_thresh,
                pfs_enabled=pfs_enabled, pfs_threshold=pfs_threshold,
                dh_enabled=dh_enabled, dh_min_gain=dh_min_gain,
            )
            logger.info(
                "Selected %d features from training segment only (%d rows)",
                len(valid_features), len(selection_train_df),
            )
            if factor_selection_report:
                _log_factor_selection_summary(factor_selection_report)

        # ── WFA 稳定性诊断（可选）：数据就绪后、正式训练前执行 ──
        wfa_result = train_wfa(df, valid_features, cfg)

        # ── 数据漂移检测（PSI）：训练区间 vs 最近交易日分布对比 ──
        drift_cfg = cfg.get("drift") or {}
        if drift_cfg.get("enabled") is False:
            psi_result = {"enabled": False, "reason": "disabled by config"}
        elif len(valid_features) > 250:
            # 大特征集内存保护：PSI 内部造 3~4 份整帧临时量，300 特征 × 1000 万行
            # 会击穿训练容器 mem_limit（2026-11-09 Exit 137 实证）。PSI 只是诊断，
            # 不能让它阻断训练；需要漂移报告时用 ≤250 特征的子集单独跑。
            psi_result = {
                "enabled": False,
                "reason": f"skipped: {len(valid_features)} features > 250",
            }
            logger.info(
                "PSI skipped: %d features > 250 (memory guard)",
                len(valid_features),
            )
        else:
            # PSI 内部要造 3~4 份**整帧级**临时量（`df[train_mask]` → `train_df[usable]`
            # → `.dropna(how="all")`）；train 窗覆盖全区间时每份 ≈ 一整个全帧。
            # 先清零高水位，把 PSI 自己的峰值与切分段的峰值分开归因：VmHWM 进程内
            # 单调，不分开就会像 2026-09-23 那轮一样把上游的高水位记到切分头上。
            reset_peak()
            _psi_rss0 = rss_gb()
            psi_result = compute_psi_drift(
                df,
                valid_features,
                cfg["data"]["train_start"],
                cfg["data"]["train_end"],
                n_recent_days=int(drift_cfg.get("n_recent_days", 30)),
            )
            log_rss("PSI 完成", f"该步峰值增量 {peak_gb() - _psi_rss0:.2f}G")
            # PSI 造的整帧临时量（每份 ≈ 全帧）释放后默认滞留在 glibc 空闲链里：
            # 不 trim，切分就会在这块未归还的堆上**再叠**一份，把峰值推成
            # PSI 峰值 + 切分峰值。2026-09-23 实测 cgroup 冲到 47.06G、宿主可用
            # 只剩 3.71G，切分段报出的 `peak=48.6G` 其实多半继承自这里。
            _trim_memory("after PSI")
        if psi_result.get("enabled"):
            logger.info(
                "Data drift (PSI): overall=%s max_rank_disp=%.4f stable=%d medium=%d severe=%d",
                psi_result.get("overall"),
                psi_result.get("max_psi", float("nan")),
                psi_result.get("drift", {}).get("stable", 0),
                psi_result.get("drift", {}).get("medium", 0),
                psi_result.get("drift", {}).get("severe", 0),
            )

        train_t0 = time.time()

        # ── 判断单模型 vs 多模型 ──
        model_cfg = cfg.get("model", {})
        model_types_raw = model_cfg.get("types", None)
        is_multi_model = bool(model_types_raw and isinstance(model_types_raw, list) and len(model_types_raw) > 1)

        if is_multi_model:
            # ── 多模型训练路径 ──
            ensemble_method = str(model_cfg.get("ensemble", "none")).strip().lower()
            if ensemble_method == "stacking":
                multi_result = train_stacking(
                    df, valid_features, cfg,
                    model_types=[str(t).strip().lower() for t in model_types_raw],
                    n_folds=int(model_cfg.get("n_folds", 3)),
                    hardware=hardware,
                )
            else:
                multi_result = train_multi_models(df, valid_features, cfg, hardware=hardware)
            elapsed = float(time.time() - train_t0)
            primary_type = multi_result["primary_model_type"]
            is_stacking = multi_result.get("ensemble_method") == "stacking"

            # 保存各基模型
            saved_models: dict[str, str] = {}
            for mt, res in multi_result["models"].items():
                suffix_map = {"lightgbm": "_lgb", "xgboost": "_xgb", "catboost": "_cbm", "linear": "_lin"}
                suffix = suffix_map.get(mt, f"_{mt}")
                model_filename = _save_model(res["model"], mt, workspace)
                ext = Path(model_filename).suffix
                new_name = f"model{suffix}{ext}"
                if model_filename != new_name:
                    (workspace / model_filename).rename(workspace / new_name)
                    model_filename = new_name
                saved_models[mt] = model_filename
                logger.info("Saved %s model: %s", mt, model_filename)

            # 获取主模型指标和预测
            primary_res = multi_result["models"][primary_type]
            if is_stacking:
                # Stacking: 使用集成预测和集成指标
                model = primary_res["model"]
                fill_values = primary_res["fill_values"]
                val_m = multi_result["val_ensemble_m"]
                test_m = multi_result["test_ensemble_m"]
                train_m = primary_res["train_m"]
                pred_df = multi_result["pred_df"]
                split_frames = primary_res["split_frames"]
                actual_model_type = "stacking"
                dl_metadata = primary_res.get("dl_metadata")
            else:
                model = primary_res["model"]
                fill_values = primary_res["fill_values"]
                train_m, val_m, test_m = primary_res["train_m"], primary_res["val_m"], primary_res["test_m"]
                pred_df = primary_res["pred_df"]
                split_frames = primary_res["split_frames"]
                actual_model_type = primary_type
                dl_metadata = primary_res.get("dl_metadata")

            best_iteration = getattr(model, "best_iteration", None)
            if best_iteration is None and hasattr(model, "get_best_iteration"):
                try:
                    best_iteration = model.get_best_iteration()
                except Exception:
                    best_iteration = None

            # 保存预测：反向模型先取负，保证 pred 产物符合平台「正分=看涨」口径
            # （pred.parquet 同时喂给 parquet 与 pkl 两条产物，必须一致）
            primary_direction = _score_direction_from_ic(
                next((r.get("val_ic") for r in (multi_result.get("comparison") or [])
                      if r.get("model_type") == primary_type), None)
            )
            pred_df = _apply_score_direction(pred_df, primary_direction)
            # 风险层：在主 pred 之外补 pred_vol（一次运行只训一个 vol 模型）。
            pred_df, vol_meta = _attach_vol_model(
                pred_df, split_frames, df, valid_features, cfg, workspace
            )
            pred_path = workspace / "pred.parquet"
            # 只裁剪落盘副本：内存 pred_df 保留 eval_report 需要的附加列。
            pred_out = compact_pred_frame(pred_df)
            pred_out.to_parquet(pred_path, engine="pyarrow", compression="zstd", index=False)
            logger.info(
                "Predictions saved to %s (%.1f MB, cols=%s, score_direction=%s)",
                pred_path, pred_path.stat().st_size / 1024 / 1024,
                list(pred_out.columns), primary_direction,
            )

            pred_qlib = (
                pred_df[["trade_date", "symbol", "pred"]]
                .rename(columns={"trade_date": "datetime", "symbol": "instrument", "pred": "score"})
                .assign(datetime=lambda d: pd.to_datetime(d["datetime"]))
                .set_index(["datetime", "instrument"])
                .sort_index()
            )
            pred_pkl_path = workspace / "pred.pkl"
            pred_qlib.to_pickle(pred_pkl_path)
            logger.info(f"Backtest-compatible pred.pkl saved ({len(pred_qlib):,} rows)")

            # ── 模型评估报告（与单模型路径同口径）──
            # 缺了它，评估中心对 stacking 模型整页空白 —— 不是「没数据」，是产物没生成。
            eval_report = None
            try:
                eval_report = compute_eval_report(
                    pred_df,
                    horizon_days=int((cfg.get("label", {}) or {}).get("target_horizon_days") or 1),
                    execution_price=str((cfg.get("label", {}) or {}).get("execution_price") or "close"),
                )
                (workspace / "eval_report.json").write_text(
                    json.dumps(eval_report, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                _ric = eval_report.get("rank_ic") or {}
                _ls = eval_report.get("long_short") or {}
                logger.info(
                    "Eval report: basis=%s rank_ic=%s icir=%s ls_sharpe=%s groups_mono=%s",
                    eval_report.get("return_basis"), _ric.get("mean"), _ric.get("icir"),
                    _ls.get("sharpe"), (eval_report.get("groups") or {}).get("monotonicity"),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Eval report failed: %s", exc, exc_info=True)

            # ── 四道闸（horizon / residual / permutation / random batch）──
            gates = None
            try:
                gates_df, gates_scope = _gates_frame(pred_df)
                gates = compute_gates(gates_df, seed=int(cfg.get("seed") or 42))
                gates["scope"] = gates_scope
                (workspace / "gates.json").write_text(
                    json.dumps(gates, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                _perm = gates.get("permutation") or {}
                _rb = gates.get("random_batches") or {}
                logger.info(
                    "Gates: perm_p=%s resid_ic=%s random_batch_ic=%s",
                    _perm.get("p_value"),
                    (gates.get("residual_ic") or {}).get("resid_mean"),
                    _rb.get("rank_ic_mean"),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Gates failed: %s", exc, exc_info=True)

            # 保存对比报告
            comparison_path = workspace / "model_comparison.json"
            comparison_path.write_text(json.dumps(multi_result["comparison"], ensure_ascii=False, indent=2, default=str))

            # SHAP（仅 LightGBM 基模型）
            shap_info: dict[str, Any] = {"enabled": False, "status": "disabled"}
            if "lightgbm" in multi_result["models"]:
                lgb_res = multi_result["models"]["lightgbm"]
                shap_summary_path = workspace / "shap_summary.csv"
                shap_info = _compute_shap_summary(
                    model=lgb_res["model"],
                    split_frames=lgb_res["split_frames"],
                    features=valid_features,
                    fill_values=lgb_res["fill_values"],
                    explain_cfg=explain_cfg,
                    out_path=shap_summary_path,
                )
            else:
                logger.info("SHAP skipped: no LightGBM in multi-model run")

            # 保存各基模型独立预测（parquet）—— 同样按各自的方向取负
            for mt, res in multi_result["models"].items():
                base_pred_path = workspace / f"pred_{mt}.parquet"
                # stacking 模式为省内存已 pop 掉 base 的 pred_df（用 OOF 做元特征），这里跳过即可
                base_pred = res.get("pred_df")
                if base_pred is None:
                    logger.info("Skip saving %s base pred (pred_df=None, stacking mode)", mt)
                    continue
                base_direction = _score_direction_from_ic(
                    next((r.get("val_ic") for r in (multi_result.get("comparison") or [])
                          if r.get("model_type") == mt), None)
                )
                compact_pred_frame(
                    _apply_score_direction(base_pred, base_direction)
                ).to_parquet(
                    base_pred_path, engine="pyarrow", compression="zstd", index=False
                )
                if base_direction == "reversed":
                    logger.info("base pred %s 已按反向模型取负", mt)

            # 构造 metadata
            cfg["_seed_stability"] = _maybe_run_seed_audit(
                cfg, valid_features, train_df, val_df
            )
            metadata = {
                "run_id": run_id, "job_name": job_name,
                "is_multi_model": True,
                "is_ensemble": is_stacking,
                "model_types": multi_result["model_types"],
                "primary_model_type": primary_type,
                "framework": _get_model_framework(primary_type),
                "model_type": actual_model_type,
                "model_file": saved_models.get(primary_type, ""),
                "saved_models": saved_models,
                "comparison": multi_result["comparison"],
                # 每个基模型自己的 dl_metadata（架构/输入规格/feat_norm）。
                # 顶层那几个字段只记录主模型（上面的 ensemble 分支只取 primary_res），
                # 拆分子模型时只有这里是权威来源 —— 缺了它，主模型是树模型时
                # DL 子模型的标准化统计量（feat_norm）无法复原。
                "algorithm_metadata": {
                    mt: res["dl_metadata"]
                    for mt, res in multi_result["models"].items()
                    if res.get("dl_metadata")
                },
                "ensemble_method": multi_result["ensemble_method"],
                "hardware": hardware,
                "feature_count": len(valid_features),
                "requested_feature_count": len(submitted_features),
                "requested_features": submitted_features,
                "auto_appended_feature_count": len(auto_appended_features),
                "auto_appended_features": auto_appended_features,
                "factor_selection": factor_selection_report,
                "features": valid_features,
                "feature_columns": valid_features,
                "fill_values": fill_values,
                "train_start": cfg["data"]["train_start"],
                "train_end":   cfg["data"]["train_end"],
                "val_start":   (cfg.get("split", {}).get("valid") or [None, None])[0] or "",
                "val_end":     (cfg.get("split", {}).get("valid") or [None, None])[1] or "",
                "test_start":  (cfg.get("split", {}).get("test")  or [None, None])[0] or "",
                "test_end":    (cfg.get("split", {}).get("test")  or [None, None])[1] or "",
                "data_source": "quantdb_factors" if factor_source else "parquet",
                "factor_source": factor_source or None,
                "factor_catalog_version": str((cfg.get("data", {}) or {}).get("factor_catalog_version") or "") or None,
                "factor_catalog_versions": (cfg.get("data", {}) or {}).get("factor_catalog_versions") or {},
                "factor_schema_hash": str((cfg.get("data", {}) or {}).get("factor_schema_hash") or "") or None,
                "quantdb_dir": str((cfg.get("data", {}) or {}).get("quantdb_dir") or "") or None,
                # 全局股票池（P3/P4）：记录池版本以便复现 + 供引用回填
                **_pool_metadata(cfg),
                "factor_field_sources": (cfg.get("data", {}) or {}).get("factor_field_sources") or {},
                "factor_catalog_published_at": str((cfg.get("data", {}) or {}).get("factor_catalog_published_at") or "") or None,
                "factor_coverage": (cfg.get("data", {}) or {}).get("factor_coverage") or {},
                "context": context_cfg,
                "best_iteration": best_iteration,
                **_target_metadata(cfg),
                "preprocessing": (cfg.get("preprocessing") or {}) if (cfg.get("preprocessing") or {}).get("enabled") else None,
                "sample_weight": cfg.get("_sample_weight_stats"),
                "seed_stability": cfg.get("_seed_stability"),
                # 滚动训练溯源（P1）：campaign 关联（config.yaml 透传；缺失为 None）
                "rolling_meta": cfg.get("rolling_meta") if isinstance(cfg.get("rolling_meta"), dict) else None,
                # 数据指纹（P1 · §4.5）：可复现三件套的数据面——实况区间/行数、
                # 价格与标签截止日、因子源 manifest 摘要。best-effort，绝不炸训练。
                "data_fingerprint": build_data_fingerprint(
                    cfg=cfg, split_frames=split_frames, market=market
                ),
                "metrics": {
                    "train_ic": train_m["ic"], "train_rank_ic": train_m["rank_ic"], "train_rank_icir": train_m["rank_icir"],
                    "val_ic": val_m["ic"], "val_rank_ic": val_m["rank_ic"], "val_rank_icir": val_m["rank_icir"],
                    "test_ic": test_m["ic"], "test_rank_ic": test_m["rank_ic"], "test_rank_icir": test_m["rank_icir"],
                    "score_direction": val_m.get("score_direction", "normal"),
                },
                "pred_coverage_start": str(pred_df["trade_date"].min().date()) if not pred_df.empty else "",
                "pred_coverage_end": str(pred_df["trade_date"].max().date()) if not pred_df.empty else "",
                "pred_rows": int(len(pred_df)),
                "shap": shap_info,
                "eval_report": eval_report,
                "vol": vol_meta,
                "gates": gates,
                "generated_at": datetime.utcnow().isoformat(),
                "elapsed_seconds": elapsed,
            }
            if is_stacking:
                metadata["base_model_files"] = saved_models
                metadata["meta_model_file"] = "meta_model.pkl"
                metadata["n_folds"] = int(model_cfg.get("n_folds", 5))
                metadata["base_model_fill_values"] = multi_result.get("base_fill_values", {})
                metadata["fold_method"] = "expanding_window"
                metadata["meta_learner"] = "ridge"
            if dl_metadata:
                metadata.update(dl_metadata)

            # 顶层 market 显式落盘：管理后台按 `metadata.market` 识别市场，
            # 只写 context.market 会让模型在扫描列表里显示成默认的「A股」。
            metadata["market"] = market
            metadata_bytes = json.dumps(_sanitize_nan_inf(metadata), ensure_ascii=False, indent=2).encode()
            (workspace / "metadata.json").write_bytes(metadata_bytes)
            logger.info("metadata.json saved locally")

            # 复制推理脚本模板
            template_path = _resolve_inference_template(workspace)
            inference_dest = workspace / "inference.py"
            if template_path is not None:
                inference_dest.write_text(template_path.read_text(encoding="utf-8"), encoding="utf-8")
                logger.info("inference.py copied from unified template: %s", template_path)

            result = {
                "status": "completed",
                "run_id": run_id,
                "job_name": job_name,
                "metrics": {
                    "train": {"rmse": train_m["rmse"], "auc": train_m["auc"]},
                    "val": {"rmse": val_m["rmse"], "auc": val_m["auc"]},
                    "test": {"rmse": test_m["rmse"], "auc": test_m["auc"]},
                },
                "artifacts": [
                    {"name": saved_models.get(primary_type, "model.lgb"), "local": str(workspace / saved_models.get(primary_type, "model.lgb"))},
                    {"name": "pred.parquet",  "local": str(workspace / "pred.parquet")},
                    {"name": "metadata.json", "local": str(workspace / "metadata.json")},
                    {"name": "inference.py",  "local": str(workspace / "inference.py")},
                    {"name": "config.yaml",   "local": str(workspace / "config.yaml")},
                    {"name": "result.json",   "local": str(workspace / "result.json")},
                    {"name": "model_comparison.json", "local": str(workspace / "model_comparison.json")},
                ] + [
                    {"name": f"pred_{mt}.parquet", "local": str(workspace / f"pred_{mt}.parquet")}
                    for mt in multi_result["model_types"]
                ] + [
                    {"name": fn, "local": str(workspace / fn)}
                    for fn in saved_models.values() if fn != saved_models.get(primary_type)
                ],
                "summary": {
                    "status": "Stacking集成训练完成" if is_stacking else "多模型训练完成",
                    "message": f"{'Stacking集成' if is_stacking else '训练'}完成({len(multi_result['model_types'])}个模型)，最佳={primary_type}，val_icir={val_m['rank_icir']:.4f}",
                },
                "metadata": metadata,
                "error": "",
                "logs": f"val_rmse={val_m['rmse']:.6f}, val_auc={val_m['auc']:.6f}, best={primary_type}",
            }
            if eval_report:
                result["eval_report"] = eval_report
                result["artifacts"].append(
                    {"name": "eval_report.json", "local": str(workspace / "eval_report.json")}
                )
            if vol_meta.get("enabled"):
                result["artifacts"].append(
                    {"name": VOL_MODEL_FILENAME, "local": str(vol_meta.get("model_path"))}
                )
            if gates:
                result["gates"] = gates
                result["artifacts"].append(
                    {"name": "gates.json", "local": str(workspace / "gates.json")}
                )
            if is_stacking:
                result["artifacts"].extend([
                    {"name": "meta_model.pkl", "local": str(workspace / "meta_model.pkl")},
                    {"name": "oof_predictions.parquet", "local": str(workspace / "oof_predictions.parquet")},
                ])
            if shap_info.get("status") == "completed" and (workspace / "shap_summary.csv").exists():
                result["artifacts"].append({"name": "shap_summary.csv", "local": str(workspace / "shap_summary.csv")})

        else:
            # ── 单模型训练路径（向后兼容） ──
            train_result = train_model(df, valid_features, cfg, hardware=hardware)
            # train_model 返回 11-tuple (分位 LightGBM) / 10-tuple (树模型含 optuna)
            # / 9-tuple (DL 含 dl_metadata) / 8-tuple。
            quantile_result = None
            # 注意：train_model 各分支的元组尾部语义不同——
            #   11/10 元组: ..., dl_metadata, optuna_result, quantile_result（树模型）
            #   9 元组:     ..., model_type, dl_metadata（DL 模型）
            # 历史上 10 元组曾按 (..., dl_metadata, optuna_result) 解包，
            # 把含 LightGBM Booster 的 quantile_result 误当 optuna 结果，
            # 导致 metadata.json 序列化崩溃、训练被误判失败。
            if len(train_result) == 11:
                model, fill_values, train_m, val_m, test_m, pred_df, split_frames, actual_model_type, dl_metadata, optuna_result, quantile_result = train_result
            elif len(train_result) == 10:
                model, fill_values, train_m, val_m, test_m, pred_df, split_frames, actual_model_type, optuna_result, quantile_result = train_result
                dl_metadata = None
            elif len(train_result) == 9:
                model, fill_values, train_m, val_m, test_m, pred_df, split_frames, actual_model_type, dl_metadata = train_result
                optuna_result = None
            else:
                model, fill_values, train_m, val_m, test_m, pred_df, split_frames, actual_model_type = train_result
                dl_metadata = None
                optuna_result = None
            elapsed = float(time.time() - train_t0)

            # 获取 best_iteration（不同框架方式不同）
            best_iteration = getattr(model, "best_iteration", None)
            if best_iteration is None and hasattr(model, "get_best_iteration"):
                try:
                    best_iteration = model.get_best_iteration()
                except Exception:
                    best_iteration = None
            logger.info("Training finished in %.2fs, best_iteration=%s, model_type=%s", elapsed, best_iteration, actual_model_type)

            # 保存模型（多框架）
            model_filename = _save_model(model, actual_model_type, workspace)
            logger.info(f"Model saved to {workspace / model_filename}")
            quantile_model_files: dict[str, str] = {}
            if quantile_result:
                for quantile_key, quantile_model in quantile_result["models"].items():
                    filename = f"model_{quantile_key}.lgb"
                    quantile_model.save_model(str(workspace / filename))
                    quantile_model_files[quantile_key] = filename
                # `model.lgb` remains P50 for every existing consumer.
                model_filename = quantile_model_files["p50"]
                logger.info("Quantile model artifacts saved: %s", quantile_model_files)

            # 风险层：在主 pred 之外补 pred_vol（一次运行只训一个 vol 模型）。
            pred_df, vol_meta = _attach_vol_model(
                pred_df, split_frames, df, valid_features, cfg, workspace
            )

            # 保存预测结果（parquet 压缩用于存档，比 pickle 小 ~10x）
            # 只裁剪落盘副本：内存 pred_df 保留 eval_report 需要的附加列。
            pred_path = workspace / "pred.parquet"
            pred_out = compact_pred_frame(pred_df)
            pred_out.to_parquet(pred_path, engine="pyarrow", compression="zstd", index=False)
            logger.info(
                "Predictions saved to %s (%.1f MB, cols=%s)",
                pred_path, pred_path.stat().st_size / 1024 / 1024,
                list(pred_out.columns),
            )

            # 同时保存回测引擎兼容格式 pred.pkl
            # 回测引擎要求: MultiIndex(datetime, instrument) + 'score' 列
            pred_qlib = (
                pred_df[["trade_date", "symbol", "pred"]]
                .rename(columns={"trade_date": "datetime", "symbol": "instrument", "pred": "score"})
                .assign(datetime=lambda d: pd.to_datetime(d["datetime"]))
                .set_index(["datetime", "instrument"])
                .sort_index()
            )
            pred_pkl_path = workspace / "pred.pkl"
            pred_qlib.to_pickle(pred_pkl_path)
            logger.info(f"Backtest-compatible pred.pkl saved ({pred_pkl_path.stat().st_size/1024/1024:.1f} MB, {len(pred_qlib):,} rows)")

            # ── 模型评估报告（预测强弱结构化诊断：IC 时序 / 分层收益 / 多空组合）──
            eval_report = None
            try:
                eval_report = compute_eval_report(
                    pred_df,
                    horizon_days=int((cfg.get("label", {}) or {}).get("target_horizon_days") or 1),
                    execution_price=str((cfg.get("label", {}) or {}).get("execution_price") or "close"),
                )
                (workspace / "eval_report.json").write_text(
                    json.dumps(eval_report, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                _ric = eval_report.get("rank_ic") or {}
                _ls = eval_report.get("long_short") or {}
                logger.info(
                    "Eval report: basis=%s rank_ic=%s icir=%s ls_sharpe=%s groups_mono=%s",
                    eval_report.get("return_basis"), _ric.get("mean"), _ric.get("icir"),
                    _ls.get("sharpe"), (eval_report.get("groups") or {}).get("monotonicity"),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Eval report failed: %s", exc, exc_info=True)

            # ── 四道闸（horizon / residual / permutation / random batch）──
            gates = None
            try:
                gates_df, gates_scope = _gates_frame(pred_df)
                gates = compute_gates(gates_df, seed=int(cfg.get("seed") or 42))
                gates["scope"] = gates_scope
                (workspace / "gates.json").write_text(
                    json.dumps(gates, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                _perm = gates.get("permutation") or {}
                _rb = gates.get("random_batches") or {}
                logger.info(
                    "Gates: perm_p=%s resid_ic=%s random_batch_ic=%s",
                    _perm.get("p_value"),
                    (gates.get("residual_ic") or {}).get("resid_mean"),
                    _rb.get("rank_ic_mean"),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Gates failed: %s", exc, exc_info=True)

            shap_summary_path = workspace / "shap_summary.csv"
            # SHAP: pred_contrib 仅支持 LightGBM；其他框架暂跳过
            if actual_model_type != "lightgbm":
                explain_cfg_shap = {**explain_cfg, "enable_shap": False}
                logger.info("SHAP disabled: pred_contrib not supported for %s", actual_model_type)
            else:
                explain_cfg_shap = explain_cfg
            shap_info = _compute_shap_summary(
                model=model,
                split_frames=split_frames,
                features=valid_features,
                fill_values=fill_values,
                explain_cfg=explain_cfg_shap,
                out_path=shap_summary_path,
            )
            if shap_info.get("status") == "completed":
                logger.info(
                    "SHAP summary generated: split=%s rows=%s -> %s",
                    shap_info.get("split"),
                    shap_info.get("rows_used"),
                    shap_summary_path,
                )
            elif shap_info.get("status") == "disabled":
                logger.info("SHAP summary disabled by config")
            elif shap_info.get("status") == "skipped":
                logger.warning("SHAP summary skipped: %s", shap_info.get("error") or "unknown")
            else:
                logger.warning("SHAP summary failed: %s", shap_info.get("error") or "unknown")

            # 构造 metadata
            cfg["_seed_stability"] = _maybe_run_seed_audit(
                cfg, valid_features, train_df, val_df
            )
            metadata = {
                "run_id": run_id, "job_name": job_name,
                "framework": _get_model_framework(actual_model_type),
                "model_type": actual_model_type,
                "model_file": model_filename,
                "seed": int((cfg.get("seed") or 42)),
                "hardware": hardware,
                "feature_count": len(valid_features),
                "requested_feature_count": len(submitted_features),
                "requested_features": submitted_features,
                "auto_appended_feature_count": len(auto_appended_features),
                "auto_appended_features": auto_appended_features,
                "factor_selection": factor_selection_report,
                "features": valid_features,
                "feature_columns": valid_features,
                "fill_values": fill_values,
                "train_start": cfg["data"]["train_start"],
                "train_end":   cfg["data"]["train_end"],
                "val_start":   (cfg.get("split", {}).get("valid") or [None, None])[0] or "",
                "val_end":     (cfg.get("split", {}).get("valid") or [None, None])[1] or "",
                "test_start":  (cfg.get("split", {}).get("test")  or [None, None])[0] or "",
                "test_end":    (cfg.get("split", {}).get("test")  or [None, None])[1] or "",
                "data_source": "quantdb_factors" if factor_source else "parquet",
                "factor_source": factor_source or None,
                "factor_catalog_version": str((cfg.get("data", {}) or {}).get("factor_catalog_version") or "") or None,
                "factor_catalog_versions": (cfg.get("data", {}) or {}).get("factor_catalog_versions") or {},
                "factor_schema_hash": str((cfg.get("data", {}) or {}).get("factor_schema_hash") or "") or None,
                "quantdb_dir": str((cfg.get("data", {}) or {}).get("quantdb_dir") or "") or None,
                # 全局股票池（P3/P4）：记录池版本以便复现 + 供引用回填
                **_pool_metadata(cfg),
                "factor_field_sources": (cfg.get("data", {}) or {}).get("factor_field_sources") or {},
                "factor_catalog_published_at": str((cfg.get("data", {}) or {}).get("factor_catalog_published_at") or "") or None,
                "factor_coverage": (cfg.get("data", {}) or {}).get("factor_coverage") or {},
                "context": context_cfg,
                "best_iteration": best_iteration,
                **_target_metadata(cfg),
                "prediction_mode": "quantile" if quantile_result else "point",
                "preprocessing": (cfg.get("preprocessing") or {}) if (cfg.get("preprocessing") or {}).get("enabled") else None,
                "sample_weight": cfg.get("_sample_weight_stats"),
                "seed_stability": cfg.get("_seed_stability"),
                # 滚动训练溯源（P1）：campaign 关联（config.yaml 透传；缺失为 None）
                "rolling_meta": cfg.get("rolling_meta") if isinstance(cfg.get("rolling_meta"), dict) else None,
                # 数据指纹（P1 · §4.5）：可复现三件套的数据面——实况区间/行数、
                # 价格与标签截止日、因子源 manifest 摘要。best-effort，绝不炸训练。
                "data_fingerprint": build_data_fingerprint(
                    cfg=cfg, split_frames=split_frames, market=market
                ),
                "metrics": {
                    "train_ic": train_m["ic"], "train_rank_ic": train_m["rank_ic"], "train_rank_icir": train_m["rank_icir"],
                    "val_ic": val_m["ic"], "val_rank_ic": val_m["rank_ic"], "val_rank_icir": val_m["rank_icir"],
                    "test_ic": test_m["ic"], "test_rank_ic": test_m["rank_ic"], "test_rank_icir": test_m["rank_icir"],
                    "score_direction": val_m.get("score_direction", "normal"),
                },
                "pred_coverage_start": str(pred_df["trade_date"].min().date()) if not pred_df.empty else "",
                "pred_coverage_end": str(pred_df["trade_date"].max().date()) if not pred_df.empty else "",
                "pred_rows": int(len(pred_df)),
                "shap": shap_info,
                "eval_report": eval_report,
                "vol": vol_meta,
                "gates": gates,
                "generated_at": datetime.utcnow().isoformat(),
                "elapsed_seconds": elapsed,
            }
            # Optuna 搜索结果写入 metadata（若启用）
            if optuna_result:
                metadata["optuna"] = optuna_result
            if quantile_result:
                metadata.update({
                    "prediction_contract": {
                        "kind": "quantile_return",
                        "quantiles": list(_QUANTILE_LEVELS),
                        "primary_score": "p50",
                    },
                    "quantile_models": quantile_model_files,
                    "calibration": quantile_result["calibration"],
                })
            # DL 模型特有元数据 (model_class_name, model_params, input_spec 等)
            if dl_metadata:
                metadata.update(dl_metadata)

            # 顶层 market 显式落盘：管理后台按 `metadata.market` 识别市场，
            # 只写 context.market 会让模型在扫描列表里显示成默认的「A股」。
            metadata["market"] = market
            metadata_bytes = json.dumps(_sanitize_nan_inf(metadata), ensure_ascii=False, indent=2).encode()
            (workspace / "metadata.json").write_bytes(metadata_bytes)
            logger.info("metadata.json saved locally")

            # 复制统一推理脚本模板（而非内联生成旧版脚本）
            template_path = _resolve_inference_template(workspace)
            inference_dest = workspace / "inference.py"
            if template_path is not None:
                inference_dest.write_text(template_path.read_text(encoding="utf-8"), encoding="utf-8")
                logger.info("inference.py copied from unified template: %s", template_path)
            else:
                # 兜底：模板不存在时写入简化版（仅记录警告）
                logger.warning(
                    "统一推理模板不存在（已查 /app/... 与 %s/templates），使用简化版",
                    workspace,
                )
                _INFERENCE_SCRIPT_FALLBACK = '''#!/usr/bin/env python3
"""
QuantMind Parquet 数据源推理脚本 (inference.py 模板)
=====================================================
适用于训练数据来自 feature_snapshots/*.parquet 的 LightGBM/XGBoost 模型。

平台注入环境变量：
    MODEL_DIR      模型目录绝对路径（含 metadata.json + model.lgb/model.xgb）
    TRADE_DATE     推理日期（同 --date 参数，互为备份）
    OUTPUT_FORMAT  固定值 json

调用方式（由 InferenceScriptRunner 自动调用）：
    python inference.py --date YYYY-MM-DD --output /path/to/out.json

输出格式（写入 --output 文件）：
    [{"symbol": "sh600519", "score": 0.82}, ...]

exit code：
    0  = 成功
    1  = 致命错误（模型/元数据损坏）
    2  = 该日期无可用数据（触发兜底）
"""
from __future__ import annotations
import argparse, json, logging, os, sys
from pathlib import Path
import pickle
import numpy as np
import pandas as pd

try:
    import lightgbm as lgb
except ImportError:
    lgb = None
try:
    import xgboost as xgb
except ImportError:
    xgb = None
try:
    from catboost import CatBoost
except ImportError:
    CatBoost = None
try:
    import torch
except ImportError:
    torch = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stderr)
logger = logging.getLogger("inference_parquet")

_DEFAULT_DATA_DIR = "/app/db/feature_snapshots"

def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--date", "-d", type=str, default=os.getenv("TRADE_DATE", ""))
    p.add_argument("--output", "-o", type=str, required=True)
    p.add_argument("--model-dir", type=str, default=os.getenv("MODEL_DIR", str(Path(__file__).parent)))
    p.add_argument("--data-dir", type=str, default=os.getenv("MODEL_TRAINING_DATA_DIR", _DEFAULT_DATA_DIR))
    return p.parse_args()

def load_metadata(model_dir):
    meta_path = Path(model_dir) / "metadata.json"
    if not meta_path.exists():
        logger.error("metadata.json 不存在: %s", meta_path); sys.exit(1)
    return json.loads(meta_path.read_text(encoding="utf-8"))

def load_model(model_dir, meta):
    model_file = meta.get("model_file", "")
    model_path = Path(model_dir) / model_file if model_file else None
    if not model_path or not model_path.exists():
        for ext in ("*.xgb", "*.lgb", "*.cbm", "*.pkl", "*.pth", "*.pt", "*.txt", "*.bin"):
            candidates = list(Path(model_dir).glob(ext))
            if candidates:
                model_path = candidates[0]; break
        else:
            logger.error("未找到模型文件: %s", model_dir); sys.exit(1)
    suffix = model_path.suffix.lower()
    logger.info("加载模型: %s (格式=%s)", model_path.name, suffix)
    if suffix == ".xgb":
        if xgb is None: logger.error("XGBoost 未安装"); sys.exit(1)
        booster = xgb.Booster(); booster.load_model(str(model_path)); return ("xgb", booster)
    elif suffix == ".cbm":
        if CatBoost is None: logger.error("CatBoost 未安装"); sys.exit(1)
        m = CatBoost(); m.load_model(str(model_path), format="cbm"); return ("catboost", m)
    elif suffix == ".pkl":
        with open(model_path, "rb") as f: m = pickle.load(f)
        return ("sklearn", m)
    elif suffix in (".pth", ".pt"):
        if torch is None: logger.error("PyTorch 未安装"); sys.exit(1)
        model_class_name = meta.get("model_class_name")
        _QLIB_MAP = {"GRU":("qlib.contrib.model.pytorch_gru_ts","GRU"),"LSTM":("qlib.contrib.model.pytorch_lstm_ts","LSTM"),"ALSTM":("qlib.contrib.model.pytorch_alstm_ts","ALSTM"),"Transformer":("qlib.contrib.model.pytorch_transformer_ts","Transformer"),"TCN":("qlib.contrib.model.pytorch_tcn_ts","TCN"),"TabNet":("qlib.contrib.model.pytorch_tabnet","TabNet")}
        if model_class_name and model_class_name in _QLIB_MAP:
            import importlib
            mod_path, cls_name = _QLIB_MAP[model_class_name]
            mod = importlib.import_module(mod_path); ModelCls = getattr(mod, cls_name)
            infer_device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
            logger.info("DL 推理模型 %s device: %s", cls_name, infer_device)
            mp = dict(meta.get("model_params", {})); mp["GPU"] = 0 if torch.cuda.is_available() else -1
            model_obj = ModelCls(**mp)
            sd = torch.load(str(model_path), map_location="cpu", weights_only=True)
            inner = getattr(model_obj, "model", None)
            if inner is None:
                for a in ("gru_model","lstm_model","alstm_model","transformer_model","tcn_model","tabnet_model"):
                    inner = getattr(model_obj, a, None)
                    if inner is not None: break
            if inner is not None and sd is not None:
                inner.load_state_dict(sd); inner.eval(); inner.to(infer_device)
            model_obj.device = infer_device  # 供调用方前向搬张量
            model_obj.fitted = True; return ("torch_qlib", model_obj)
        m = torch.load(str(model_path), map_location="cpu", weights_only=False)
        if hasattr(m, "eval"): m.eval()
        infer_device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
        if torch.cuda.is_available():
            m.to(infer_device)
        m.device = infer_device  # 供调用方前向搬张量
        return ("torch", m)
    else:
        if lgb is None: logger.error("LightGBM 未安装"); sys.exit(1)
        return ("lgb", lgb.Booster(model_file=str(model_path)))

_MARKET_PARQUET = {"HK": "model_features_hk.parquet", "US": "model_features_us.parquet", "CRYPTO": "model_features_crypto.parquet", "FUTURES": "model_features_futures.parquet"}

def load_date_data(trade_date, data_dir, meta):
    market = str((meta.get("context") or {}).get("market", "")).upper()
    if market in _MARKET_PARQUET:
        parquet_path = Path(data_dir) / _MARKET_PARQUET[market]
    else:
        year = int(trade_date[:4])
        parquet_path = Path(data_dir) / f"model_features_{year}.parquet"
    if not parquet_path.exists():
        logger.warning("parquet 文件不存在: %s", parquet_path); return None
    df = pd.read_parquet(parquet_path, engine="pyarrow")
    if "symbol" not in df.columns and "instrument" in df.columns:
        df = df.rename(columns={"instrument": "symbol"})
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
    day_df = df[df["trade_date"] == trade_date].copy()
    if len(day_df) == 0:
        logger.warning("日期 %s 无数据", trade_date); return None
    # 过滤不可交易（停牌、零成交、ST）
    if "close" in day_df.columns:
        day_df = day_df[pd.to_numeric(day_df["close"], errors="coerce") > 0]
    if "volume" in day_df.columns:
        day_df = day_df[pd.to_numeric(day_df["volume"], errors="coerce") > 0]
    if "is_st" in day_df.columns:
        day_df = day_df[pd.to_numeric(day_df["is_st"], errors="coerce") != 1]
    if len(day_df) == 0:
        logger.warning("日期 %s 过滤后无数据", trade_date); return None
    logger.info("找到 %d 条记录，日期=%s", len(day_df), trade_date)
    return day_df

def preprocess(df, meta):
    feature_cols = meta.get("feature_columns") or meta.get("features", [])
    fill_values  = meta.get("fill_values", {})
    missing = [c for c in feature_cols if c not in df.columns]
    if missing:
        logger.warning("缺少 %d 个特征列，填 0: %s", len(missing), missing[:8])
        for c in missing: df[c] = 0.0
    X_df = df[feature_cols].copy()
    for col, val in fill_values.items():
        if col in X_df.columns: X_df[col] = X_df[col].fillna(val)
    return X_df.fillna(0.0), df["symbol"].tolist()

def main():
    args = parse_args()
    trade_date = (args.date or "").strip()
    if not trade_date:
        logger.error("未指定推理日期"); sys.exit(1)
    model_dir, data_dir, out_path = Path(args.model_dir), Path(args.data_dir), Path(args.output)
    logger.info("=== parquet 推理脚本 === date=%s  model_dir=%s", trade_date, model_dir)
    meta  = load_metadata(model_dir)
    day_df = load_date_data(trade_date, data_dir, meta)
    if day_df is None:
        print(f"日期 {trade_date} 无数据，触发兜底", file=sys.stderr); sys.exit(2)
    model_type, model = load_model(model_dir, meta)
    X_df, symbols = preprocess(day_df, meta)
    if len(X_df) == 0:
        print(f"日期 {trade_date} 预处理后无有效行", file=sys.stderr); sys.exit(2)
    X_values = X_df.values.astype(np.float32)
    best_iter = meta.get("best_iteration")
    if model_type == "xgb":
        dmat = xgb.DMatrix(X_values, feature_names=list(X_df.columns))
        # xgboost>=3.2 不接受 iteration_range=None；无 best_iteration 时不传参
        # （全部树），与模板 inference_parquet.py 的处理保持一致
        if best_iter:
            scores = model.predict(dmat, iteration_range=(0, int(best_iter)))
        else:
            scores = model.predict(dmat)
    elif model_type == "catboost":
        scores = model.predict(X_values)
    elif model_type == "sklearn":
        scores = model.predict_proba(X_values)[:, 1] if hasattr(model, "predict_proba") else model.predict(X_values)
    elif model_type in ("torch_qlib", "torch"):
        inner = model
        if model_type == "torch_qlib":
            inner = getattr(model, "model", None)
            if inner is None:
                for a in ("gru_model","lstm_model","alstm_model","transformer_model","tcn_model","tabnet_model"):
                    inner = getattr(model, a, None)
                    if inner is not None: break
            if inner is None: logger.error("DL 内部模型未找到"); sys.exit(1)
        inner.eval()
        xt = torch.from_numpy(X_values)
        dev = getattr(model, "device", None) or getattr(inner, "device", None)
        if dev is not None: xt = xt.to(dev)
        with torch.no_grad(): pred = inner(xt).detach().cpu().numpy()
        scores = pred.flatten()
    else:
        scores = model.predict(X_values, num_iteration=best_iter)
    # 方向纠正：验证集 IC<0（反向模型）翻转分数，使正分=看涨。
    # 方向写在 metrics.score_direction（顶层 meta["score_direction"] 为历史写法）。
    _metrics = meta.get("metrics") or {}
    if (meta.get("score_direction") or _metrics.get("score_direction")) == "reversed":
        scores = -np.asarray(scores)
        print("[inference] 检测到反向模型 (score_direction=reversed)，已翻转分数", file=sys.stderr)
    signals = sorted(
        [{"symbol": s, "score": float(v)} for s, v in zip(symbols, scores) if v == v],
        key=lambda x: x["score"], reverse=True
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(signals, ensure_ascii=False), encoding="utf-8")
    logger.info("已写入信号文件: %s  (%d 条)", out_path, len(signals))

if __name__ == "__main__":
    main()
'''
                inference_dest.write_text(_INFERENCE_SCRIPT_FALLBACK, encoding="utf-8")
                logger.info("inference.py fallback version written to model directory")

            result = {
                "status": "completed",
                "run_id": run_id,
                "job_name": job_name,
                "metrics": {
                    "train": {"rmse": train_m["rmse"], "auc": train_m["auc"]},
                    "val": {"rmse": val_m["rmse"], "auc": val_m["auc"]},
                    "test": {"rmse": test_m["rmse"], "auc": test_m["auc"]},
                },
                "artifacts": [
                    {"name": model_filename,  "local": str(workspace / model_filename)},
                    {"name": "pred.parquet",  "local": str(workspace / "pred.parquet")},
                    {"name": "metadata.json", "local": str(workspace / "metadata.json")},
                    {"name": "inference.py",  "local": str(workspace / "inference.py")},
                    {"name": "config.yaml",   "local": str(workspace / "config.yaml")},
                    {"name": "result.json",   "local": str(workspace / "result.json")},
                ] + [
                    {"name": filename, "local": str(workspace / filename)}
                    for filename in quantile_model_files.values()
                    if filename != model_filename
                ],
                "summary": {
                    "status": "训练完成",
                    "message": f"训练完成({actual_model_type})，best_iteration={best_iteration}，产物已保存到本地模型目录",
                },
                "metadata": metadata,
                "error": "",
                "logs": f"val_rmse={val_m['rmse']:.6f}, val_auc={val_m['auc']:.6f}",
            }
            if eval_report:
                result["eval_report"] = eval_report
                result["artifacts"].append(
                    {"name": "eval_report.json", "local": str(workspace / "eval_report.json")}
                )
            if vol_meta.get("enabled"):
                result["artifacts"].append(
                    {"name": VOL_MODEL_FILENAME, "local": str(vol_meta.get("model_path"))}
                )
            if gates:
                result["gates"] = gates
                result["artifacts"].append(
                    {"name": "gates.json", "local": str(workspace / "gates.json")}
                )
            if shap_info.get("status") == "completed" and shap_summary_path.exists():
                result["artifacts"].append({"name": "shap_summary.csv", "local": str(workspace / "shap_summary.csv")})

        # ── 注入 WFA 诊断结果到 result 与 metadata ──
        if wfa_result.get("enabled"):
            result["wfa"] = wfa_result
            if isinstance(result.get("metadata"), dict):
                result["metadata"]["wfa"] = wfa_result
            logger.info(
                "WFA diagnosis attached: %d windows, IC mean=%.4f std=%.4f",
                len(wfa_result.get("windows", [])),
                wfa_result.get("ic_mean", float("nan")),
                wfa_result.get("ic_std", float("nan")),
            )

        # ── 注入数据漂移检测（PSI）结果 ──
        if psi_result.get("enabled"):
            result["drift"] = psi_result
            if isinstance(result.get("metadata"), dict):
                result["metadata"]["drift"] = psi_result

    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        _error_code = getattr(e, "code", None)
        logger.exception(f"Training failed [{_error_code or 'error'}]: {e}")
        result = {
            "status": "failed",
            "run_id": run_id,
            "error": str(e),
            "error_code": _error_code,
            "traceback": tb,
        }

    finally:
        if not _validate_only:
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_clean = _sanitize_nan_inf(result)
            result_json = json.dumps(result_clean, ensure_ascii=False, indent=2)
            result_path.write_text(result_json)
            logger.info(f"result.json → {result_path}")

            if callback_url:
                try:
                    resp = requests.post(
                        callback_url, json=result_clean,
                        headers={"X-Internal-Call-Secret": callback_secret},
                        timeout=15,
                    )
                    logger.info(f"Callback → HTTP {resp.status_code}")
                except Exception as cb_err:
                    logger.warning(f"Callback failed (non-fatal): {cb_err}")
        else:
            logger.info("validate-only: skip result.json/callback")

    logger.info("=== Training Complete ===")
    return 0 if result.get("status") == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
