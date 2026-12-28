"""Constrained long-only portfolio weights shared by preview and Qlib."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from math import isfinite
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.shared.stock_utils import StockCodeUtil

MIN_HOLDING_WEIGHT = 0.0001
TOLERANCE = 1e-7
STRATEGY_TYPE = "PortfolioConstruction"


class PortfolioSolverUnavailable(RuntimeError):
    """The current runtime cannot load the portfolio solver."""


class PortfolioConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    candidate_count: int = Field(100, ge=2, le=300)
    holding_count: int = Field(20, ge=2, le=100)
    cash_weight: float = Field(0.05, ge=0, lt=1)
    max_stock_weight: float = Field(0.08, ge=MIN_HOLDING_WEIGHT, le=1)
    max_industry_weight: float = Field(0.25, ge=MIN_HOLDING_WEIGHT, le=1)
    max_turnover: float | None = Field(None, ge=0, le=1)
    drop_ratio: float | None = Field(None, ge=0, le=1)
    exclude_st: bool = False
    weighting_mode: Literal["equal", "inverse_vol"] = "equal"
    turnover_penalty: float = Field(0.0, ge=0, le=2)

    @model_validator(mode="after")
    def validate_capacity(self) -> PortfolioConfig:
        if self.holding_count > self.candidate_count:
            raise ValueError("目标持股数不能超过候选数")
        if self.holding_count * self.max_stock_weight + TOLERANCE < self.invested:
            raise ValueError("目标持股数乘以单股上限低于目标股票仓位")
        if self.holding_count * MIN_HOLDING_WEIGHT > self.invested:
            raise ValueError("目标股票仓位不足以满足每只股票的最小权重")
        return self

    @property
    def invested(self) -> float:
        return 1 - self.cash_weight


class PortfolioBacktestSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1, max_length=128)
    config: PortfolioConfig
    variant: Literal["baseline", "constrained"]
    rebalance_days: int = Field(1, ge=1, le=20)


@dataclass(frozen=True)
class Candidate:
    symbol: str
    score: float
    industry: str
    name: str = ""
    is_st: bool = False
    volatility: float | None = None


def normalize_current_weights(weights: dict[str, float]) -> dict[str, float]:
    normalized = {}
    for raw, weight in weights.items():
        symbol = StockCodeUtil.to_suffix(raw)
        if (
            not StockCodeUtil.exchange(symbol)
            or not isfinite(weight)
            or not 0 <= weight <= 1
        ):
            raise ValueError(f"持仓权重无效：{raw}")
        if symbol in normalized:
            raise ValueError(f"持仓股票重复：{symbol}")
        normalized[symbol] = weight
    if sum(normalized.values()) > 1 + TOLERANCE:
        raise ValueError("当前股票权重合计不能超过 100%")
    return normalized


def turnover(target: dict[str, float], current: dict[str, float]) -> float:
    stock_change = sum(
        abs(target.get(symbol, 0) - current.get(symbol, 0))
        for symbol in target.keys() | current.keys()
    )
    return (stock_change + abs(sum(target.values()) - sum(current.values()))) / 2


def _is_st_candidate(row: Candidate) -> bool:
    if row.is_st:
        return True
    return "ST" in row.name.upper()


def select_candidates(
    rows: list[Candidate], config: PortfolioConfig
) -> list[Candidate]:
    ordered = sorted(
        (
            row
            for row in rows
            if isfinite(row.score) and not (config.exclude_st and _is_st_candidate(row))
        ),
        key=lambda row: (-row.score, row.symbol),
    )
    unique = {}
    for row in ordered:
        unique.setdefault(row.symbol, row)
    selected = list(unique.values())[: config.candidate_count]
    if len(selected) < config.holding_count:
        raise ValueError(f"有效候选仅有 {len(selected)} 只，少于目标持股数")
    return selected


def merge_held_candidates(
    candidates: list[Candidate],
    all_rows: list[Candidate] | dict[str, Candidate],
    current: dict[str, float] | None,
    config: PortfolioConfig,
) -> list[Candidate]:
    """Append existing holdings outside the top-N pool so n_drop / turnover buffer
    operate on the full held portfolio (strict TopkDropout semantics)."""
    if not current:
        return candidates
    needs_held = (
        (config.drop_ratio is not None and config.drop_ratio < 1.0 - TOLERANCE)
        or config.turnover_penalty > 0
        or config.max_turnover is not None
    )
    if not needs_held:
        return candidates
    existing = {row.symbol for row in candidates}
    lookup = (
        all_rows
        if isinstance(all_rows, dict)
        else {row.symbol: row for row in all_rows}
    )
    extras: list[Candidate] = []
    for symbol, weight in current.items():
        if weight <= TOLERANCE or symbol in existing:
            continue
        found = lookup.get(symbol)
        if found is not None:
            if config.exclude_st and _is_st_candidate(found):
                continue
            if isfinite(found.score):
                extras.append(found)
                continue
        extras.append(Candidate(symbol, -1e9, "未知", symbol))
    if not extras:
        return candidates
    extras.sort(key=lambda row: (-row.score, row.symbol))
    return [*candidates, *extras]


def _reference_weights(
    candidates: list[Candidate], config: PortfolioConfig
) -> list[float]:
    equal_weight = config.invested / config.holding_count
    if config.weighting_mode != "inverse_vol":
        return [min(equal_weight, config.max_stock_weight)] * len(candidates)
    valid_vols = [
        row.volatility
        for row in candidates
        if row.volatility is not None and isfinite(row.volatility) and row.volatility > 0
    ]
    if not valid_vols:
        return [min(equal_weight, config.max_stock_weight)] * len(candidates)
    med = float(median(valid_vols))
    low, high = med / 3.0, med * 3.0
    refs: list[float] = []
    for row in candidates:
        vol = row.volatility
        if vol is None or not isfinite(vol) or vol <= 0:
            multiplier = 1.0
        else:
            clipped = min(max(float(vol), low), high)
            multiplier = min(max(med / clipped, 0.5), 1.5)
        refs.append(min(equal_weight * multiplier, config.max_stock_weight))
    return refs


def solve_weights(
    candidates: list[Candidate],
    config: PortfolioConfig,
    variant: Literal["baseline", "constrained"],
    current: dict[str, float] | None = None,
) -> dict[str, float]:
    if variant == "baseline":
        return {
            row.symbol: config.invested / config.holding_count
            for row in candidates[: config.holding_count]
        }

    try:
        import numpy as np
        from scipy.optimize import Bounds, LinearConstraint, milp
        from scipy.sparse import lil_matrix
    except ImportError as exc:
        raise PortfolioSolverUnavailable("运行环境缺少组合求解器") from exc

    groups: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(candidates):
        groups[row.industry].append(index)
    industry_capacity = sum(
        min(len(group) * config.max_stock_weight, config.max_industry_weight)
        for group in groups.values()
    )
    if industry_capacity + TOLERANCE < config.invested:
        raise ValueError(
            f"候选行业（共 {len(groups)} 个）在当前上限下最大可配仓位为 {industry_capacity * 100:.2f}%，"
            f"低于目标股票仓位 {config.invested * 100:.2f}%，建议放宽行业上限或扩大候选数"
        )

    # Variables: weights (w), inclusion indicators (z), L1 deviation from reference (e),
    # and (if turnover cap or soft turnover penalty applies) absolute stock changes (d).
    size = len(candidates)
    limit_turnover = current is not None and config.max_turnover is not None
    penalize_turnover = current is not None and config.turnover_penalty > 0
    track_turnover = limit_turnover or penalize_turnover
    held_indices = (
        [
            index
            for index, row in enumerate(candidates)
            if current.get(row.symbol, 0.0) > TOLERANCE
        ]
        if current is not None
        else []
    )
    min_keep = 0
    if (
        held_indices
        and config.drop_ratio is not None
        and config.drop_ratio < 1.0 - TOLERANCE
    ):
        max_drop = (
            0
            if config.drop_ratio <= TOLERANCE
            else max(1, round(config.holding_count * config.drop_ratio))
        )
        min_keep = max(0, min(len(held_indices), config.holding_count) - max_drop)
    apply_drop_limit = min_keep > 0

    width = size * (4 if track_turnover else 3)
    height = (
        2
        + size * 2
        + size * 2
        + len(groups)
        + (1 if apply_drop_limit else 0)
        + (size * 2 + (1 if limit_turnover else 0) if track_turnover else 0)
    )
    matrix = lil_matrix((height, width))
    lower = np.full(height, -np.inf)
    upper = np.zeros(height)

    equal_weight = config.invested / config.holding_count
    effective_min_weight = (
        MIN_HOLDING_WEIGHT
        if limit_turnover
        else max(
            MIN_HOLDING_WEIGHT,
            min(equal_weight * 0.25, config.max_stock_weight),
        )
    )
    ref_weights = _reference_weights(candidates, config)

    matrix[0, :size] = 1
    lower[0] = upper[0] = config.invested
    matrix[1, size : 2 * size] = 1
    lower[1] = upper[1] = config.holding_count
    for index in range(size):
        cap_row = 2 + index * 2
        matrix[cap_row, index] = 1
        matrix[cap_row, size + index] = -config.max_stock_weight
        matrix[cap_row + 1, index] = -1
        matrix[cap_row + 1, size + index] = effective_min_weight

    # L1 deviation from target reference weight: |w_i - ref_i * z_i| <= e_i
    dev_start = 2 + size * 2
    for index, ref in enumerate(ref_weights):
        row_idx = dev_start + index * 2
        matrix[row_idx, index] = 1
        matrix[row_idx, size + index] = -ref
        matrix[row_idx, 2 * size + index] = -1
        matrix[row_idx + 1, index] = -1
        matrix[row_idx + 1, size + index] = ref
        matrix[row_idx + 1, 2 * size + index] = -1

    next_row = dev_start + size * 2
    for indices in groups.values():
        matrix[next_row, indices] = 1
        upper[next_row] = config.max_industry_weight
        next_row += 1

    if apply_drop_limit:
        matrix[next_row, [size + index for index in held_indices]] = 1
        lower[next_row] = min_keep
        upper[next_row] = config.holding_count
        next_row += 1

    if track_turnover:
        previous = current or {}
        if limit_turnover:
            symbols = {row.symbol for row in candidates}
            outside = sum(
                weight for symbol, weight in previous.items() if symbol not in symbols
            )
            cash_change = abs(config.invested - sum(previous.values()))
            turnover_limit = config.max_turnover
            assert turnover_limit is not None
            budget = 2 * turnover_limit - outside - cash_change
            if budget < -TOLERANCE:
                min_required = (outside + cash_change) / 2
                raise ValueError(
                    f"仅候选池外的卖出及现金变化已需至少 {min_required * 100:.2f}% 换手，"
                    f"超过当前换手上限 {turnover_limit * 100:.2f}%，建议调高换手上限"
                )
        for index, row in enumerate(candidates):
            prior_weight = previous.get(row.symbol, 0.0)
            matrix[next_row, index] = 1
            matrix[next_row, 3 * size + index] = -1
            upper[next_row] = prior_weight
            matrix[next_row + 1, index] = -1
            matrix[next_row + 1, 3 * size + index] = -1
            upper[next_row + 1] = -prior_weight
            next_row += 2
        if limit_turnover:
            matrix[next_row, 3 * size :] = 1
            upper[next_row] = max(0.0, budget)

    ranks = np.arange(size) / size
    objective = np.zeros(width)
    # Primary: stay close to smooth reference weights (eliminates 0.01% dust & corner piling)
    objective[2 * size : 3 * size] = 1.0
    # Secondary: prefer higher-ranked candidates smoothly
    objective[:size] = 0.35 * ranks
    objective[size : 2 * size] = 0.01 * ranks
    if penalize_turnover:
        objective[3 * size :] = config.turnover_penalty

    integrality = np.zeros(width)
    integrality[size : 2 * size] = 1
    result = milp(
        objective,
        integrality=integrality,
        bounds=Bounds(np.zeros(width), np.ones(width)),
        constraints=LinearConstraint(matrix.tocsc(), lower, upper),
        options={"time_limit": 4.0},
    )
    if not result.success or result.x is None:
        if result.status == 2:
            raise ValueError(
                "无法同时满足持股数、目标股票仓位、行业或换手约束，可尝试放宽行业上限、换手上限或扩大候选数"
            )
        raise ValueError("组合求解未完成，请缩小候选范围或调整约束")
    weights = {
        row.symbol: float(weight)
        for row, weight in zip(candidates, result.x[:size], strict=True)
        if weight >= MIN_HOLDING_WEIGHT - TOLERANCE
    }
    industry_weights = exposure(candidates, weights)
    if (
        len(weights) != config.holding_count
        or abs(sum(weights.values()) - config.invested) > TOLERANCE
        or max(weights.values(), default=0) > config.max_stock_weight + TOLERANCE
        or max(industry_weights.values(), default=0)
        > config.max_industry_weight + TOLERANCE
        or (
            apply_drop_limit
            and sum(1 for index in held_indices if candidates[index].symbol in weights)
            < min_keep
        )
        or (
            current is not None
            and config.max_turnover is not None
            and turnover(weights, current) > config.max_turnover + TOLERANCE
        )
    ):
        raise ValueError("求解结果未通过约束核验")
    return weights


def exposure(
    candidates: list[Candidate], weights: dict[str, float]
) -> dict[str, float]:
    industries: dict[str, float] = defaultdict(float)
    for row in candidates:
        if row.symbol in weights:
            industries[row.industry] += weights[row.symbol]
    return dict(industries)
