"""P1-3/P1-4 冲击成本、TCA、执行质量。"""

from __future__ import annotations

import pytest

from backend.scripts.eval.execution_quality import execution_quality, score_execution
from backend.scripts.eval.impact import (
    capacity_with_impact,
    implementation_shortfall,
    sqrt_impact_bps,
)


@pytest.mark.unit
def test_sqrt_impact_monotone():
    assert sqrt_impact_bps(0.0, 200) == 0.0
    assert sqrt_impact_bps(0.01, 200) < sqrt_impact_bps(0.04, 200)


@pytest.mark.unit
def test_capacity_impact_cap_declines_with_aum():
    out = capacity_with_impact(
        daily_turnover=0.1,
        median_amount_yuan=1e8,
        n_positions=20,
        daily_vol_bps=200,
        gross_annual=0.40,
        round_trip_cost=0.002,
    )
    assert out["sufficient"] is True
    assert out["max_aum_net_positive"] is not None
    first = out["grid"][0]
    last = out["grid"][-1]
    assert first["impact_bps"] < last["impact_bps"]


@pytest.mark.unit
def test_implementation_shortfall_buy_sell_direction():
    trades = [
        {"symbol": "600036.SH", "date": "20260105", "price": 11.0, "totalAmount": 11000, "action": "buy"},
        {"symbol": "600036.SH", "date": "20260106", "price": 9.0, "totalAmount": 9000, "action": "sell"},
    ]
    closes = {("600036.SH", "20260105"): 10.0, ("600036.SH", "20260106"): 10.0}
    out = implementation_shortfall(trades, closes)
    assert out["sufficient"] is True
    assert out["buy_slippage_bps"] == pytest.approx(1000.0)
    assert out["sell_slippage_bps"] == pytest.approx(1000.0)


@pytest.mark.unit
def test_implementation_shortfall_unpriced():
    out = implementation_shortfall(
        [{"symbol": "X", "date": "20260105", "price": 10}], {}
    )
    assert out["sufficient"] is False
    assert out["n_unpriced"] == 1


def _orders(n: int = 25, *, fill: float = 0.9, slip: float = 5.0):
    rows = []
    for i in range(n):
        filled = i < int(n * fill)
        side = "buy" if i % 2 == 0 else "sell"
        ref = 10.0
        avg = ref * (1 + slip / 10000.0) if side == "buy" else ref * (1 - slip / 10000.0)
        rows.append(
            {
                "status": "filled" if filled else "cancelled",
                "side": side,
                "ref_price": ref,
                "average_price": avg if filled else None,
                "filled_quantity": 100 if filled else 0,
            }
        )
    return rows


@pytest.mark.unit
def test_execution_quality_metrics_and_red_line():
    ev = execution_quality(_orders(fill=0.4, slip=60.0))
    assert ev["sufficient"] is True
    assert ev["fill_rate"] == pytest.approx(0.4)
    assert ev["slippage_bps_median"] == pytest.approx(60.0, abs=0.01)
    score, red, detail = score_execution(ev)
    assert red is True
    assert "成交率" in detail["red_line"]


@pytest.mark.unit
def test_execution_quality_insufficient():
    ev = execution_quality(_orders(n=5))
    assert ev["sufficient"] is False
    score, red, detail = score_execution(ev)
    assert score is None and red is False
    assert detail["insufficient"] is True
