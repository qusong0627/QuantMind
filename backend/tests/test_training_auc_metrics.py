"""训练评估 AUC 指标与回归护栏测试。"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
TRAINING_DIR = REPO_ROOT / "docker" / "training"
if str(TRAINING_DIR) not in sys.path:
    sys.path.insert(0, str(TRAINING_DIR))

from model_trainers.metrics import _binary_auc, _compute_metrics  # noqa: E402
from model_trainers.registry import DLAdapter  # noqa: E402


def test_daily_cross_sectional_auc_immune_to_interday_level_shift():
    """跨日预测分整体均值漂移不应压低日截面 AUC。"""
    n_per_day = 20
    # 每天内部正负样本各半，预测分与标签完全同序
    labels_day = np.linspace(-0.45, 0.45, n_per_day)
    preds_day1 = np.linspace(-1.0, 1.0, n_per_day)
    # 第 2 天预测分整体 +100，模拟不同市场状态下的日间尺度漂移
    preds_day2 = np.linspace(-1.0, 1.0, n_per_day) + 100.0

    df = pd.DataFrame({
        "trade_date": ["2026-01-05"] * n_per_day + ["2026-01-06"] * n_per_day,
        "symbol": [f"0000{i:02d}.SZ" for i in range(n_per_day)] * 2,
    })
    y_true = np.concatenate([labels_day, labels_day])
    y_pred = np.concatenate([preds_day1, preds_day2])

    # 旧逻辑（全局混池）会因日间漂移将 AUC 压低到 0.75
    pooled = _binary_auc(y_true, y_pred)
    assert pooled < 0.80

    # 新逻辑（按 trade_date 逐日截面均值）应精确为 1.0
    m = _compute_metrics(df, y_true, y_pred)
    assert math.isclose(m["auc"], 1.0, rel_tol=1e-9)
    assert math.isclose(m["rank_ic"], 1.0, rel_tol=1e-6)


def test_nan_predictions_filtered_instead_of_zero_filled():
    """缺失预测值保持 NaN 过滤后，不应被当作 0 污染 AUC。"""
    n_valid = 30
    n_missing = 30
    y_true_valid = np.linspace(-0.45, 0.45, n_valid)
    y_pred_valid = np.linspace(-1.0, 1.0, n_valid)

    y_true_missing = np.linspace(-0.45, 0.45, n_missing)
    y_pred_missing = np.full(n_missing, np.nan)

    df = pd.DataFrame({
        "trade_date": ["2026-01-05"] * n_valid + ["2026-01-06"] * n_missing,
    })
    y_true = np.concatenate([y_true_valid, y_true_missing])
    y_pred_nan = np.concatenate([y_pred_valid, y_pred_missing])
    y_pred_zero = np.nan_to_num(y_pred_nan, nan=0.0)

    m_clean = _compute_metrics(df, y_true, y_pred_nan)
    m_polluted = _compute_metrics(df, y_true, y_pred_zero)

    assert math.isclose(m_clean["auc"], 1.0, rel_tol=1e-9)
    assert m_polluted["auc"] < 0.80


def test_insufficient_samples_returns_nan_not_zero():
    """有效样本不足 10 条时，auc 应返回 NaN（而非 0.0），rmse 计算真实误差，0 样本返回 NaN。"""
    df = pd.DataFrame({"trade_date": ["2026-01-05"] * 5})
    y_true = np.array([-0.2, -0.1, 0.1, 0.2, 0.3])
    y_pred = np.array([0.1, 0.2, 0.3, 0.4, 0.5])

    m = _compute_metrics(df, y_true, y_pred)
    assert math.isnan(m["auc"])
    assert math.isclose(m["rmse"], float(np.sqrt(np.mean((y_pred - y_true) ** 2))), rel_tol=1e-9)

    m_empty = _compute_metrics(df.iloc[:0], np.array([]), np.array([]))
    assert math.isnan(m_empty["auc"])
    assert math.isnan(m_empty["rmse"])


def test_fallback_to_global_auc_when_no_trade_date():
    """无 trade_date 列时应优雅回退至全局 AUC。"""
    df = pd.DataFrame({"symbol": [f"S{i}" for i in range(20)]})
    y_true = np.linspace(-0.5, 0.5, 20)
    y_pred = np.linspace(-1.0, 1.0, 20)

    m = _compute_metrics(df, y_true, y_pred)
    assert math.isclose(m["auc"], 1.0, rel_tol=1e-9)


def test_dl_adapter_test_metrics_aligns_trade_date_from_full_pred_df():
    """DLAdapter._test_metrics 应直接按 full_pred_df 的 test 切片对齐 trade_date。"""
    n_per_day = 15
    labels_day = np.linspace(-0.4, 0.4, n_per_day)
    preds_day1 = np.linspace(-1.0, 1.0, n_per_day)
    preds_day2 = np.linspace(-1.0, 1.0, n_per_day) + 50.0

    full_pred_df = pd.DataFrame({
        "trade_date": ["2026-01-05"] * n_per_day + ["2026-01-06"] * n_per_day,
        "symbol": [f"0000{i:02d}.SZ" for i in range(n_per_day)] * 2,
        "label": np.concatenate([labels_day, labels_day]),
        "pred": np.concatenate([preds_day1, preds_day2]),
        "split": ["test"] * (2 * n_per_day),
    })
    # 故意传入打乱顺序的 test_df，验证不会错位
    shuffled_test_df = full_pred_df.sample(frac=1.0, random_state=42).reset_index(drop=True)

    m = DLAdapter._test_metrics(shuffled_test_df, full_pred_df)
    assert math.isclose(m["auc"], 1.0, rel_tol=1e-9)


def test_regression_guardrails_no_dl_fillna_zero_or_stacking_hardcoded_auc():
    """静态护栏：禁止 DL 评估 fillna(0) 与 Stacking 硬编码 auc=0.0。"""
    dl_src = (TRAINING_DIR / "model_trainers" / "trainers_dl.py").read_text(encoding="utf-8")
    assert 'merged["pred"].fillna(0)' not in dl_src

    train_src = (TRAINING_DIR / "train.py").read_text(encoding="utf-8")
    assert '"auc": 0.0' not in train_src
