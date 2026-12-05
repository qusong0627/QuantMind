"""概率校准：isotonic / Platt + Brier / ECE / 阈值选择（纯函数）。

机构口径：
- 任何进入决策的模型分必须先校准，且只用**样本外时间切分**拟合；
- 阈值由精度目标反推（例如 P0 目标 precision≥70%），不写死 0.55；
- 小样本/单类样本直接回退恒等映射，不制造虚假校准。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np


def _as_arrays(y_true: Sequence[float], y_prob: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    y = np.asarray(y_true, dtype=float).reshape(-1)
    p = np.asarray(y_prob, dtype=float).reshape(-1)
    if y.shape != p.shape:
        raise ValueError("y_true and y_prob must have the same length")
    if y.size == 0:
        raise ValueError("empty calibration sample")
    return y, np.clip(p, 1e-6, 1 - 1e-6)


def brier_score(y_true: Sequence[float], y_prob: Sequence[float]) -> float:
    y, p = _as_arrays(y_true, y_prob)
    return float(np.mean((p - y) ** 2))


def expected_calibration_error(
    y_true: Sequence[float],
    y_prob: Sequence[float],
    *,
    bins: int = 10,
) -> float:
    """ECE：按预测概率分箱，|平均预测 - 实际正率| 的样本加权和。"""
    y, p = _as_arrays(y_true, y_prob)
    edges = np.linspace(0.0, 1.0, bins + 1)
    total = 0.0
    for i in range(bins):
        low, high = edges[i], edges[i + 1]
        mask = (p >= low) & (p < high if i < bins - 1 else p <= high)
        if not np.any(mask):
            continue
        total += float(np.mean(mask)) * abs(float(np.mean(p[mask])) - float(np.mean(y[mask])))
    return total


@dataclass
class IsotonicCalibrator:
    """PAV 保序回归；predict 用线性插值，外推取端点。"""

    x: list[float] | None = None
    y: list[float] | None = None

    def fit(self, y_true: Sequence[float], y_prob: Sequence[float]) -> IsotonicCalibrator:
        y, p = _as_arrays(y_true, y_prob)
        if len(y) < 2 or len(set(y.tolist())) < 2:
            self.x, self.y = [0.0, 1.0], [float(np.mean(y)), float(np.mean(y))]
            return self

        order = np.argsort(p)
        p_sorted = p[order]
        y_sorted = y[order]
        blocks: list[list[float]] = []  # [sum_y, count, max_p]
        for yi, pi in zip(y_sorted, p_sorted, strict=True):
            blocks.append([float(yi), 1.0, float(pi)])
            while len(blocks) >= 2:
                prev = blocks[-2]
                cur = blocks[-1]
                if prev[0] / prev[1] <= cur[0] / cur[1]:
                    break
                blocks[-2] = [prev[0] + cur[0], prev[1] + cur[1], cur[2]]
                blocks.pop()

        xs: list[float] = []
        ys: list[float] = []
        for total, count, max_p in blocks:
            value = total / count
            if xs and max_p <= xs[-1]:
                ys[-1] = value
            else:
                xs.append(max_p)
                ys.append(value)
        if len(xs) == 1:
            xs = [0.0, 1.0]
            ys = [ys[0], ys[0]]
        self.x, self.y = xs, ys
        return self

    def predict(self, y_prob: Sequence[float]) -> np.ndarray:
        if self.x is None or self.y is None:
            return np.asarray(y_prob, dtype=float).reshape(-1)
        p = np.asarray(y_prob, dtype=float).reshape(-1)
        return np.interp(p, self.x, self.y, left=self.y[0], right=self.y[-1])

    def brier(self, y_true: Sequence[float], y_prob: Sequence[float]) -> float:
        return brier_score(y_true, self.predict(y_prob))

    def ece(self, y_true: Sequence[float], y_prob: Sequence[float]) -> float:
        return expected_calibration_error(y_true, self.predict(y_prob))


@dataclass
class PlattCalibrator:
    """Platt scaling：sigmoid(a * logit(p) + b)，梯度下降拟合。"""

    a: float = 1.0
    b: float = 0.0
    lr: float = 0.1
    steps: int = 2000

    def fit(self, y_true: Sequence[float], y_prob: Sequence[float]) -> PlattCalibrator:
        y, p = _as_arrays(y_true, y_prob)
        if len(y) < 2 or len(set(y.tolist())) < 2:
            self.a, self.b = 1.0, 0.0
            return self
        x = np.log(p / (1 - p))
        a, b = 1.0, 0.0
        for _ in range(self.steps):
            q = 1.0 / (1.0 + np.exp(-(a * x + b)))
            grad_a = float(np.mean((q - y) * x)) + 1e-4 * a
            grad_b = float(np.mean(q - y))
            a -= self.lr * grad_a
            b -= self.lr * grad_b
        self.a, self.b = float(a), float(b)
        return self

    def predict(self, y_prob: Sequence[float]) -> np.ndarray:
        p = np.clip(np.asarray(y_prob, dtype=float).reshape(-1), 1e-6, 1 - 1e-6)
        x = np.log(p / (1 - p))
        return 1.0 / (1.0 + np.exp(-(self.a * x + self.b)))


def select_threshold(
    y_true: Sequence[float],
    y_prob: Sequence[float],
    *,
    target_precision: float = 0.70,
    min_coverage: float = 0.0,
) -> dict[str, Any]:
    """在满足 precision 目标的前提下选覆盖率最大的阈值。"""
    y, p = _as_arrays(y_true, y_prob)
    order = np.argsort(-p)
    y_sorted = y[order]
    p_sorted = p[order]
    total = len(y)
    tp = 0
    fp = 0
    best: dict[str, Any] | None = None
    for rank, (label, prob) in enumerate(zip(y_sorted, p_sorted, strict=True), start=1):
        if label >= 0.5:
            tp += 1
        else:
            fp += 1
        precision = tp / rank
        if precision >= target_precision and rank / total >= min_coverage:
            best = {
                "threshold": float(prob),
                "precision": precision,
                "recall": tp / max(1, int(np.sum(y >= 0.5))),
                "coverage": rank / total,
                "n_selected": rank,
            }
    if best is None:
        best = {
            "threshold": float(p_sorted[0]) if total else 1.0,
            "precision": 0.0,
            "recall": 0.0,
            "coverage": 0.0,
            "n_selected": 0,
            "achieved": False,
        }
    best["target_precision"] = target_precision
    best["achieved"] = best.get("precision", 0.0) >= target_precision
    return best


class CalibrationRegistry:
    """按 ``market × event_family × horizon`` 管理校准器，小样本回退父级。"""

    def __init__(self) -> None:
        self._items: dict[tuple[str, str, str], Any] = {}

    def fit(
        self,
        key: tuple[str, str, str],
        y_true: Sequence[float],
        y_prob: Sequence[float],
        *,
        method: str = "isotonic",
        min_samples: int = 50,
    ) -> Any:
        if len(y_true) < min_samples:
            calibrator: Any = None
        elif method == "platt":
            calibrator = PlattCalibrator().fit(y_true, y_prob)
        else:
            calibrator = IsotonicCalibrator().fit(y_true, y_prob)
        self._items[key] = calibrator
        return calibrator

    def predict(self, key: tuple[str, str, str], y_prob: Sequence[float]) -> np.ndarray:
        calibrator = self._items.get(key)
        p = np.asarray(y_prob, dtype=float).reshape(-1)
        if calibrator is None:
            return np.clip(p, 0.0, 1.0)
        return np.clip(calibrator.predict(p), 0.0, 1.0)

    def metrics(
        self,
        key: tuple[str, str, str],
        y_true: Sequence[float],
        y_prob: Sequence[float],
    ) -> Mapping[str, float]:
        p = self.predict(key, y_prob)
        return {
            "brier": brier_score(y_true, p),
            "ece": expected_calibration_error(y_true, p),
        }
