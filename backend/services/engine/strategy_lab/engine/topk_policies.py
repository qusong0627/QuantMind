"""Pure, testable policy building blocks for all 8 long-only TopK templates."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

SUPPORTED_LONG_ONLY_TEMPLATES = frozenset(
    {
        "standard_topk",
        "adaptive_drift",
        "score_weighted",
        "alpha_cross_section",
        "stoploss_topk",
        "momentum_fusion",
        "value_growth",
        "dynamic_exposure_topk",
    }
)


def rotation_targets(
    ranked: list[str], held: list[str], count: int, limit: int, *, zero_means_full: bool = True,
) -> list[str]:
    """Remove ineligible names, fill vacancies and swap only for better ranks."""
    if count <= 0:
        return []
    if limit == 0 and zero_means_full:
        return ranked[:count]
    current = set(held)
    keep = [s for s in ranked if s in current][:count]
    outsiders = [s for s in ranked if s not in current]
    candidates = set(keep + outsiders[:count - len(keep) + limit])
    return [s for s in ranked if s in candidates][:count]


def compute_score_weights(
    scores: dict[str, float],
    ranked: list[str],
    *,
    topk: int,
    min_score: float = 0.0,
    max_weight: float = 1.0,
) -> dict[str, float]:
    """Allocate weights proportional to positive excess score, capped at max_weight.

    Residual weight above the cap is redistributed iteratively among uncapped
    names; if all names hit the cap, the sum remains ``<= 1.0`` (cash buffer).
    """
    if topk <= 0 or max_weight <= 0:
        return {}
    chosen: list[tuple[str, float]] = []
    for sym in ranked:
        if len(chosen) >= topk:
            break
        val = float(scores.get(sym, float("nan")))
        if not math.isfinite(val) or val < min_score:
            continue
        chosen.append((sym, val))
    if not chosen:
        return {}
    # Shift to strictly positive weights when raw scores include negatives/zeros
    floor = min(v for _, v in chosen)
    raw = {
        sym: (v - floor + 1e-6) if floor <= 0 else v
        for sym, v in chosen
    }
    total = sum(raw.values())
    if total <= 0:
        equal = min(max_weight, 1.0 / len(chosen))
        return {sym: equal for sym, _ in chosen}

    weights = {sym: val / total for sym, val in raw.items()}
    remaining = 1.0
    fixed: dict[str, float] = {}
    free = dict(weights)
    for _ in range(len(chosen)):
        over = {sym: w for sym, w in free.items() if w > max_weight}
        if not over:
            break
        for sym in over:
            fixed[sym] = max_weight
            remaining -= max_weight
            free.pop(sym, None)
        if not free or remaining <= 0:
            break
        free_sum = sum(free.values())
        if free_sum <= 0:
            break
        free = {sym: remaining * (w / free_sum) for sym, w in free.items()}
    merged = {**fixed, **free}
    return {sym: round(max(0.0, w), 8) for sym, w in merged.items() if w > 0}


def find_stoploss_takeprofit_exits(
    holdings_cost: dict[str, tuple[int, float]],
    prices: dict[str, float],
    *,
    stop_loss: float | None = None,
    take_profit: float | None = None,
) -> list[tuple[str, str]]:
    """Return ``(symbol, reason)`` for holdings hitting stop-loss or take-profit.

    ``holdings_cost`` maps ``symbol -> (total_qty, total_cost)``.
    """
    exits: list[tuple[str, str]] = []
    for sym, (qty, total_cost) in sorted(holdings_cost.items()):
        if qty <= 0 or total_cost <= 0:
            continue
        price = float(prices.get(sym, 0.0) or 0.0)
        if not math.isfinite(price) or price <= 0:
            continue
        avg_cost = total_cost / qty
        ret = price / avg_cost - 1.0
        if stop_loss is not None and ret <= stop_loss:
            exits.append((sym, "stop_loss"))
        elif take_profit is not None and ret >= take_profit:
            exits.append((sym, "take_profit"))
    return exits


def blend_momentum_scores(
    base_scores: dict[str, float],
    momentum_returns: dict[str, float],
    *,
    momentum_weight: float = 0.5,
) -> dict[str, float]:
    """Cross-sectionally z-score normalize base scores and momentum, then blend."""
    common = [
        sym
        for sym in base_scores
        if sym in momentum_returns
        and math.isfinite(base_scores[sym])
        and math.isfinite(momentum_returns[sym])
    ]
    if len(common) < 2 or momentum_weight == 0.0:
        return dict(base_scores)

    def _zscore(values: list[float]) -> dict[str, float]:
        arr = np.asarray(values, dtype=np.float64)
        std = float(np.std(arr))
        mean = float(np.mean(arr))
        if std <= 1e-12:
            return dict.fromkeys(common, 0.0)
        return {sym: float((v - mean) / std) for sym, v in zip(common, arr, strict=True)}

    z_base = _zscore([base_scores[sym] for sym in common])
    z_mom = _zscore([momentum_returns[sym] for sym in common])
    blended = dict(base_scores)
    for sym in common:
        blended[sym] = z_base[sym] + momentum_weight * z_mom[sym]
    return blended


def filter_symbols_by_fundamentals(
    ranked: list[str],
    features_row: dict[str, dict[str, Any]],
    *,
    f_total_mv_min: float | None = None,
    f_total_mv_max: float | None = None,
    f_float_mv_min: float | None = None,
    f_pe_ttm_min: float | None = None,
    f_pe_ttm_max: float | None = None,
    f_pb_max: float | None = None,
    f_ps_ttm_max: float | None = None,
    f_net_profit_ttm_min: float | None = None,
    f_revenue_ttm_min: float | None = None,
) -> list[str]:
    """Filter ranked symbols strictly using PIT ``features_daily`` snapshot values."""
    bounds = (
        ("total_mv", f_total_mv_min, f_total_mv_max),
        ("float_mv", f_float_mv_min, None),
        ("pe_ttm", f_pe_ttm_min, f_pe_ttm_max),
        ("pb", None, f_pb_max),
        ("ps_ttm", None, f_ps_ttm_max),
        ("net_profit_ttm", f_net_profit_ttm_min, None),
        ("revenue_ttm", f_revenue_ttm_min, None),
    )
    active_bounds = [b for b in bounds if b[1] is not None or b[2] is not None]
    if not active_bounds:
        return list(ranked)

    kept: list[str] = []
    for sym in ranked:
        row = features_row.get(sym)
        if not row:
            continue
        ok = True
        for col, lo, hi in active_bounds:
            raw = row.get(col)
            if raw is None or (isinstance(raw, float) and not math.isfinite(raw)):
                ok = False
                break
            val = float(raw)
            if not math.isfinite(val) or (lo is not None and val < lo):
                ok = False
                break
            if hi is not None and val > hi:
                ok = False
                break
        if ok:
            kept.append(sym)
    return kept


@dataclass
class DynamicExposureController:
    """Three-gate dynamic exposure controller (regime / volatility / drawdown brake).

    Matches ``strategy_templates/dynamic_exposure_topk.py`` semantics:
    all three gates return an exposure in ``(0, 1]`` and the final gross
    exposure is their minimum.
    """

    exposure_threshold: float = 0.0
    low_exposure: float = 0.5
    exposure_lookback: int = 60
    exposure_percentile: float = 40.0
    exposure_min_history: int = 20
    vol_window: int = 20
    target_vol: float = 0.18
    vol_floor: float = 0.3
    brake_dd: float = 0.08
    brake_exp: float = 0.3
    brake_release: float = 0.05
    _score_history: list[float] = field(default_factory=list)
    _peak_equity: float = 0.0
    _brake_active: bool = False

    def compute_exposure(
        self,
        *,
        mean_signal: float | None,
        index_closes: pd.Series | list[float] | None,
        current_equity: float,
    ) -> tuple[float, dict[str, float | bool]]:
        # 1. State / regime gate
        state_exp = 1.0
        if mean_signal is not None and math.isfinite(mean_signal):
            window = self._score_history[-self.exposure_lookback :]
            if len(window) >= self.exposure_min_history:
                thresh = float(np.percentile(window, self.exposure_percentile))
                if mean_signal < thresh:
                    state_exp = self.low_exposure
            elif mean_signal < self.exposure_threshold:
                state_exp = self.low_exposure

            self._score_history.append(float(mean_signal))

        # 2. Volatility target gate
        vol_exp = 1.0
        if index_closes is not None:
            arr = np.asarray(index_closes, dtype=np.float64)
            arr = arr[np.isfinite(arr) & (arr > 0)]
            if len(arr) >= self.vol_window + 1:
                tail = arr[-(self.vol_window + 1) :]
                rets = np.diff(tail) / tail[:-1]
                ann_vol = float(np.std(rets, ddof=1) * math.sqrt(252.0)) if len(rets) > 1 else 0.0
                if ann_vol > 1e-12:
                    vol_exp = max(self.vol_floor, min(1.0, self.target_vol / ann_vol))

        # 3. Drawdown brake with hysteresis
        if current_equity > self._peak_equity:
            self._peak_equity = current_equity
        dd = (
            max(0.0, 1.0 - current_equity / self._peak_equity)
            if self._peak_equity > 0
            else 0.0
        )
        if not self._brake_active and dd >= self.brake_dd:
            self._brake_active = True
        elif self._brake_active and dd <= self.brake_release:
            self._brake_active = False
        brake_exp = self.brake_exp if self._brake_active else 1.0

        final_exp = max(0.0, min(1.0, min(state_exp, vol_exp, brake_exp)))
        return final_exp, {
            "state_exp": round(state_exp, 4),
            "vol_exp": round(vol_exp, 4),
            "brake_exp": round(brake_exp, 4),
            "brake_active": self._brake_active,
            "drawdown": round(dd, 4),
            "final_exp": round(final_exp, 4),
        }
