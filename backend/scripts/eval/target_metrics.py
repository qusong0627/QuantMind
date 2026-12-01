"""目标模式指标（P0-2）：回归 / 分类 / 分位数三类目标的统一实证口径。

**为什么必须分派**：`pred.parquet` 的 `pred` 在回归模型里是排序分，在分类模型里
是概率，在分位数模型里是某个分位点。拿同一个 RankIC 给三类模型打分，会把
「概率校准差」伪装成「排序差」，也会把「分位覆盖错」读成「没有 alpha」。

本模块只做**纯统计**（numpy/pandas，无 IO、无评分口径）。评分映射在
``model_realized.py``，证据层级与降级在 ``model_card.py``。
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

TRADING_DAYS = 252
MIN_CLASS_DAYS = 5
MIN_CLASS_ROWS = 30
MIN_QUANTILE_ROWS = 30


def resolve_target_mode(meta: dict[str, Any] | None) -> str:
    """metadata → ``regression | classification | quantile``（缺省回归）。

    优先级：``target_spec.mode`` > ``prediction_mode`` > ``target_mode``。
    历史 metadata 只有 ``target_mode=return/classification``；quantile 在旧容器里
    记作 ``target_mode=return + prediction_mode=quantile``，故先看 prediction_mode。
    """
    meta = meta or {}
    spec = meta.get("target_spec")
    if isinstance(spec, dict):
        mode = str(spec.get("mode") or "").strip().lower()
        if mode in {"regression", "classification", "quantile"}:
            return mode
        family = str(spec.get("family") or "").strip().lower()
        if family == "classification_binary":
            return "classification"
        if family == "quantile_return":
            return "quantile"
    pred_mode = str(meta.get("prediction_mode") or "").strip().lower()
    if pred_mode == "quantile":
        return "quantile"
    raw = str(meta.get("target_mode") or "").strip().lower()
    if raw in {"classification", "binary", "updown"}:
        return "classification"
    return "regression"


def _clean_arrays(
    pred: Any, label: Any, dates: Any
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    p = np.asarray(pred, dtype=float).ravel()
    y = np.asarray(label, dtype=float).ravel()
    d = np.asarray(dates).ravel()
    keep = np.isfinite(p) & np.isfinite(y) & ~pd.isna(d)
    return p[keep], y[keep], d[keep]


def _grouped(
    p: np.ndarray, y: np.ndarray, d: np.ndarray
) -> list[tuple[str, np.ndarray, np.ndarray]]:
    out: list[tuple[str, np.ndarray, np.ndarray]] = []
    for day in pd.unique(d):
        mask = d == day
        out.append((str(day), p[mask], y[mask]))
    out.sort(key=lambda item: item[0])
    return out


def _binary_labels(y: np.ndarray) -> np.ndarray | None:
    """标签必须可解释为 0/1（允许布尔与 0.0/1.0）；否则返回 None。"""
    uniq = np.unique(y[np.isfinite(y)])
    if uniq.size == 0 or uniq.size > 2:
        return None
    if not np.all(np.isin(uniq, (0.0, 1.0))):
        return None
    return y.astype(int)


def _auc(p: np.ndarray, y: np.ndarray) -> float | None:
    """Mann-Whitney AUC；单一类别或常数预测 → None（无定义，不填 0.5）。"""
    pos = y == 1
    n_pos = int(pos.sum())
    n_neg = int((~pos).sum())
    if n_pos == 0 or n_neg == 0:
        return None
    ranks = pd.Series(p).rank(method="average").to_numpy()
    return float((ranks[pos].sum() - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg))


def _ece(p: np.ndarray, y: np.ndarray, *, bins: int = 10) -> float | None:
    """Expected Calibration Error（等宽概率桶，按样本量加权）。"""
    if p.size == 0:
        return None
    edges = np.linspace(0.0, 1.0, bins + 1)
    idx = np.clip(np.digitize(p, edges[1:-1], right=True), 0, bins - 1)
    ece = 0.0
    for b in range(bins):
        mask = idx == b
        if not mask.any():
            continue
        ece += mask.mean() * abs(float(p[mask].mean()) - float(y[mask].mean()))
    return float(ece)


def classification_stats(
    pred: Any,
    label: Any,
    dates: Any,
    *,
    top_frac: float = 0.2,
    min_days: int = MIN_CLASS_DAYS,
    min_rows: int = MIN_CLASS_ROWS,
) -> dict[str, Any]:
    """分类模型实证：逐日 AUC / 总体 AUC / Brier / LogLoss / ECE / Top 精度与 Lift。

    - 标签必须是 0/1（updown 目标）；否则 ``sufficient=False`` 并说明；
    - 预测被视为**正类概率**，越界 [0,1] 的行剔除并计数（不截断，截断会伪造校准）；
    - 逐日 AUC 先按日算再平均（日等权），避免大样本日淹没小样本日。
    """
    p, y, d = _clean_arrays(pred, label, dates)
    binary = _binary_labels(y) if p.size else None
    if binary is None:
        return {
            "sufficient": False,
            "reason": "标签不是 0/1 二分类（分类目标要求 updown/binary 标签）",
            "metric": "classification",
        }
    in_range = (p >= 0.0) & (p <= 1.0)
    n_out_of_range = int((~in_range).sum())
    p = p[in_range]
    y = binary[in_range]
    d = d[in_range]
    if p.size < int(min_rows):
        return {
            "sufficient": False,
            "reason": f"有效样本不足（{p.size} < {min_rows}）",
            "metric": "classification",
            "n_out_of_range": n_out_of_range,
        }

    daily_auc: dict[str, float] = {}
    daily_precision: list[float] = []
    daily_base: list[float] = []
    daily_lift: list[float] = []
    k = min(1.0, max(0.01, float(top_frac)))
    for day, dp, dy in _grouped(p, y, d):
        auc = _auc(dp, dy)
        if auc is not None:
            daily_auc[day] = auc
        n_top = max(1, int(np.ceil(dp.size * k)))
        order = np.argsort(dp)[::-1][:n_top]
        precision = float(dy[order].mean())
        base = float(dy.mean())
        daily_precision.append(precision)
        daily_base.append(base)
        if base > 0:
            daily_lift.append(precision / base)
    if len(daily_auc) < int(min_days):
        return {
            "sufficient": False,
            "reason": f"可算 AUC 的交易日不足（{len(daily_auc)} < {min_days}）",
            "metric": "classification",
            "n_rows": int(p.size),
            "n_out_of_range": n_out_of_range,
        }

    auc_mean = float(np.mean(list(daily_auc.values())))
    eps = 1e-12
    brier = float(np.mean((p - y) ** 2))
    logloss = float(
        -np.mean(y * np.log(np.clip(p, eps, 1 - eps)) + (1 - y) * np.log(np.clip(1 - p, eps, 1 - eps)))
    )
    ece = _ece(p, y)
    pos_rate = float(y.mean())
    # Brier/LogLoss 的常数基准：永远预测正类率
    base_brier = float(np.mean((pos_rate - y) ** 2))
    base_logloss = float(
        -np.mean(
            y * np.log(max(pos_rate, eps))
            + (1 - y) * np.log(max(1 - pos_rate, eps))
        )
    )
    return {
        "sufficient": True,
        "reason": None,
        "metric": "classification",
        "auc": round(auc_mean, 6),
        "auc_by_day": {day: round(v, 6) for day, v in daily_auc.items()},
        "n_auc_days": len(daily_auc),
        "brier": round(brier, 6),
        "base_brier": round(base_brier, 6),
        "brier_skill": round(1.0 - brier / base_brier, 6) if base_brier > 0 else None,
        "logloss": round(logloss, 6),
        "base_logloss": round(base_logloss, 6),
        "logloss_skill": round(1.0 - logloss / base_logloss, 6) if base_logloss > 0 else None,
        "ece": round(ece, 6) if ece is not None else None,
        "precision_top": round(float(np.mean(daily_precision)), 6),
        "base_rate": round(pos_rate, 6),
        "lift": round(float(np.mean(daily_lift)), 6) if daily_lift else None,
        "top_frac": top_frac,
        "n_rows": int(p.size),
        "n_out_of_range": n_out_of_range,
        "n_days": len(daily_auc),
    }


def quantile_stats(
    pred: Any,
    label: Any,
    dates: Any,
    *,
    alpha: float = 0.5,
    min_rows: int = MIN_QUANTILE_ROWS,
) -> dict[str, Any]:
    """分位数模型实证：Pinball Loss、覆盖率、相对常数分位基准的改善。

    ``pred`` 是 alpha 分位点。常数基准 = 每个交易日标签的 alpha 分位，
    这样比较的是"横截面条件信息"而不是"市场整体水平"。
    """
    p, y, d = _clean_arrays(pred, label, dates)
    if p.size < int(min_rows):
        return {
            "sufficient": False,
            "reason": f"有效样本不足（{p.size} < {min_rows}）",
            "metric": "quantile",
        }
    alpha = float(min(0.99, max(0.01, alpha)))
    base_losses: list[float] = []
    model_losses: list[float] = []
    coverage_by_day: dict[str, float] = {}
    for day, dp, dy in _grouped(p, y, d):
        base_q = float(np.quantile(dy, alpha))
        bdiff = dy - base_q
        base_losses.append(
            float(np.mean(np.where(bdiff >= 0, alpha * bdiff, (alpha - 1.0) * bdiff)))
        )
        mdiff = dy - dp
        model_losses.append(
            float(np.mean(np.where(mdiff >= 0, alpha * mdiff, (alpha - 1.0) * mdiff)))
        )
        coverage_by_day[day] = float(np.mean(dy <= dp))
    model_loss = float(np.mean(model_losses))
    base_loss = float(np.mean(base_losses))
    return {
        "sufficient": True,
        "reason": None,
        "metric": "quantile",
        "alpha": alpha,
        "pinball": round(model_loss, 6),
        "base_pinball": round(base_loss, 6),
        "pinball_skill": round(1.0 - model_loss / base_loss, 6) if base_loss > 0 else None,
        "coverage": round(float(np.mean(y <= p)), 6),
        "coverage_gap": round(float(np.mean(y <= p)) - alpha, 6),
        "coverage_by_day": {day: round(v, 6) for day, v in coverage_by_day.items()},
        "n_rows": int(p.size),
        "n_days": len(coverage_by_day),
    }


def segment_classification_auc(
    pred: Any, label: Any, dates: Any, segments: Any, *, min_days: int = 5
) -> dict[str, Any]:
    """分类分段稳健性：每段日均 AUC（标签必须 0/1）。"""
    p, y, d = _clean_arrays(pred, label, dates)
    binary = _binary_labels(y) if p.size else None
    seg = np.asarray(segments).ravel()
    if binary is None or seg.size != np.asarray(pred).ravel().size:
        return {"sufficient": False, "reason": "标签非 0/1 或分段长度不匹配"}
    keep = (
        np.isfinite(np.asarray(pred, dtype=float).ravel())
        & np.isfinite(np.asarray(label, dtype=float).ravel())
        & ~pd.isna(np.asarray(dates).ravel())
    )
    seg = seg[keep]
    by_split: dict[str, dict[str, Any]] = {}
    for name in pd.unique(seg):
        mask = seg == name
        aucs = [
            auc
            for _day, dp, dy in _grouped(p[mask], binary[mask], d[mask])
            if (auc := _auc(dp, dy)) is not None
        ]
        by_split[str(name)] = {
            "auc_mean": round(float(np.mean(aucs)), 6) if aucs else None,
            "n_days": len(aucs),
        }
    scored = {k: v for k, v in by_split.items() if v["auc_mean"] is not None}
    qualified = {k: v for k, v in scored.items() if v["n_days"] >= int(min_days)}
    if not qualified:
        return {"sufficient": False, "reason": "无可评分段（天数为 0）", "by_split": by_split}
    values = [float(v["auc_mean"]) for v in qualified.values()]
    min_name = min(qualified, key=lambda k: qualified[k]["auc_mean"])
    return {
        "sufficient": True,
        "reason": None,
        "by_split": by_split,
        "min_segment": qualified[min_name]["auc_mean"],
        "min_segment_name": min_name,
        "segments_used": sorted(qualified),
        "broken_segments": sorted(
            k for k, v in qualified.items() if float(v["auc_mean"]) <= 0.5
        ),
        "spread": round(max(values) - min(values), 6),
        "min_segment_days": int(min_days),
        "segment_axis": "split/year",
    }
