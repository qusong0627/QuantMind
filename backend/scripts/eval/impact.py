"""冲击成本 / TCA / 容量上限（P1-3）：策略容量的执行级口径。

**模型**（平方根冲击，Almgren 简化）：
``impact_bps = k × sqrt(participation) × daily_vol_bps``，k 默认 10。
参与率 = 单日成交额 / (标的日成交额 × 持仓数)。这是**假设模型**，不是实测；
结果必须带 ``assumption`` 与各参数，禁止只给一个裸 AUM。

TCA：成交价相对**当日收盘**的滑点（买入 (price/close−1)，卖出 (1−price/close)），
成交额加权。没有行情 → 缺省，不拿成交价倒推。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np

DEFAULT_K = 10.0
TRADING_DAYS = 252
AUM_GRID = (1e7, 5e7, 1e8, 2e8, 5e8, 1e9, 2e9)


def _as_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def sqrt_impact_bps(participation: float, daily_vol_bps: float, *, k: float = DEFAULT_K) -> float:
    """平方根冲击（bps）；参与率 ≤0 → 0。"""
    p = max(0.0, float(participation))
    return float(k) * math.sqrt(p) * max(0.0, float(daily_vol_bps))


def capacity_with_impact(
    *,
    daily_turnover: float | None,
    median_amount_yuan: float | None,
    n_positions: float | None,
    daily_vol_bps: float | None,
    gross_annual: float | None,
    round_trip_cost: float,
    k: float = DEFAULT_K,
) -> dict[str, Any]:
    """在冲击成本下，净年化收益转负前的 AUM 上限（网格搜索，不解析求根）。"""
    if (
        not daily_turnover
        or daily_turnover <= 0
        or not median_amount_yuan
        or median_amount_yuan <= 0
        or not n_positions
        or daily_vol_bps is None
    ):
        return {
            "sufficient": False,
            "reason": "容量输入不足（换手/成交额/持仓数/波动率任一缺失）",
            "impact_model": "sqrt",
        }
    annual_turnover = float(daily_turnover) * TRADING_DAYS
    rows: list[dict[str, Any]] = []
    max_aum = 0.0
    for aum in AUM_GRID:
        trade_per_day = aum * float(daily_turnover)
        participation = trade_per_day / (
            float(median_amount_yuan) * float(n_positions)
        )
        impact = sqrt_impact_bps(participation, float(daily_vol_bps), k=k)
        total_cost = float(round_trip_cost) + impact / 10000.0
        net = (
            float(gross_annual) - annual_turnover * total_cost
            if gross_annual is not None
            else None
        )
        rows.append(
            {
                "aum": aum,
                "participation": round(participation, 6),
                "impact_bps": round(impact, 2),
                "total_cost_annual": round(annual_turnover * total_cost, 6),
                "net_annual": round(net, 6) if net is not None else None,
            }
        )
        if net is None or net > 0:
            max_aum = aum
    return {
        "sufficient": True,
        "impact_model": "sqrt",
        "k": k,
        "daily_vol_bps": round(float(daily_vol_bps), 2),
        "annual_turnover": round(annual_turnover, 4),
        "gross_annual": round(float(gross_annual), 6) if gross_annual is not None else None,
        "round_trip_cost": round_trip_cost,
        "max_aum_net_positive": max_aum or None,
        "grid": rows,
        "assumption": (
            f"impact_bps={k:.0f}×sqrt(参与率)×日波动bps；"
            "参与率=AUM×日换手/(中位日成交额×持仓数)。网格搜索，非实测。"
        ),
    }


def implementation_shortfall(
    trades: Sequence[dict[str, Any]],
    close_by_symbol_date: dict[tuple[str, str], float],
    *,
    max_trades: int = 5000,
) -> dict[str, Any]:
    """成交价 vs 当日收盘的滑点（成交额加权）。"""
    rows = [r for r in (trades or []) if isinstance(r, dict)][: int(max_trades)]
    samples: list[tuple[float, float, str]] = []
    unpriced = 0
    for row in rows:
        symbol = str(row.get("symbol") or "")
        day = str(row.get("date") or "")[:10].replace("-", "")
        close = close_by_symbol_date.get((symbol, day))
        price = _as_float(row.get("price"))
        amount = _as_float(row.get("totalAmount")) or 0.0
        if close is None or close <= 0 or price is None or price <= 0:
            unpriced += 1
            continue
        side = str(row.get("action") or row.get("side") or "buy").lower()
        slip = (price / close - 1.0) if side.startswith("b") else (1.0 - price / close)
        samples.append((slip * 10000.0, abs(amount), side))
    if not samples:
        return {
            "sufficient": False,
            "reason": "无可定价成交（缺行情或价格）",
            "n_trades": len(rows),
            "n_unpriced": unpriced,
        }
    weights = np.asarray([w for _s, w, _side in samples], dtype=float)
    slips = np.asarray([s for s, _w, _side in samples], dtype=float)
    if weights.sum() <= 0:
        weights = np.ones_like(weights)
    weighted = float(np.average(slips, weights=weights))
    buys = [s for s, _w, side in samples if side.startswith("b")]
    sells = [s for s, _w, side in samples if not side.startswith("b")]
    return {
        "sufficient": True,
        "n_trades": len(rows),
        "n_priced": len(samples),
        "n_unpriced": unpriced,
        "slippage_bps_weighted": round(weighted, 2),
        "slippage_bps_median": round(float(np.median(slips)), 2),
        "slippage_bps_p90": round(float(np.percentile(slips, 90)), 2),
        "buy_slippage_bps": round(float(np.mean(buys)), 2) if buys else None,
        "sell_slippage_bps": round(float(np.mean(sells)), 2) if sells else None,
        "benchmark": "当日收盘（不是 VWAP；无 VWAP 源时最接近的可复现基准）",
        "note": (
            "滑点=成交价相对当日收盘；正数=吃亏。收盘基准会低估日内择时，"
            "但方向一致、可复现；有 VWAP 源应替换。"
        ),
    }
