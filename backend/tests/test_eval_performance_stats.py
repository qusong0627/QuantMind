"""P0-5 / P2-1 账户收益风险口径。"""

from __future__ import annotations

import pytest

from backend.scripts.eval.performance_stats import (
    daily_returns_from_snapshots,
    performance_metrics,
    score_performance,
    var_cvar,
)
from backend.scripts.eval.risk_profile import (
    monthly_returns_from_daily,
    risk_profile,
    stress_tests,
)


def _rows(n: int = 40, daily: float = 0.001):
    out = []
    value = 1_000_000.0
    for i in range(n):
        pnl = value * daily
        value += pnl
        out.append(
            {
                "date": f"2026-01-{i + 1:02d}",
                "total_asset": value,
                "today_pnl": pnl,
            }
        )
    return out


@pytest.mark.unit
def test_daily_returns_prefers_today_pnl():
    out = daily_returns_from_snapshots(_rows(5))
    assert len(out["returns"]) == 4
    assert all(r == pytest.approx(0.001) for _d, r in out["returns"])
    assert "today_pnl" in out["convention"]


@pytest.mark.unit
def test_performance_metrics_sufficient_and_sharpe():
    metrics = performance_metrics(_rows(40), benchmark=[(f"2026-01-{i + 1:02d}", 100 + i * 0.1) for i in range(40)])
    assert metrics["sufficient"] is True
    assert metrics["n_days"] == 39
    assert metrics["annual_return"] > 0
    assert metrics["max_drawdown"] <= 0
    # 收益恒定 → std 0 → Sharpe 缺省（不是 0 也不是无穷）
    assert metrics["sharpe"] is None


@pytest.mark.unit
def test_performance_insufficient_sample():
    metrics = performance_metrics(_rows(5))
    assert metrics["sufficient"] is False
    score, red, detail = score_performance(metrics)
    assert score is None and red is False
    assert detail["insufficient"] is True


@pytest.mark.unit
def test_score_performance_red_line_drawdown():
    metrics = {
        "sufficient": True,
        "sharpe": -0.5,
        "excess_annual": -0.2,
        "max_drawdown": -0.4,
        "win_rate": 0.3,
        "n_days": 100,
    }
    score, red, detail = score_performance(metrics)
    assert score is not None
    assert red is True
    assert "回撤" in detail["red_line"] or "超额" in detail["red_line"]


@pytest.mark.unit
def test_var_cvar_handles_short_sample():
    assert var_cvar([0.01] * 10)["sufficient"] is False


@pytest.mark.unit
def test_monthly_returns_from_daily():
    pairs = [("2026-01-02", 0.01), ("2026-01-30", 0.02), ("2026-02-02", -0.01)]
    out = monthly_returns_from_daily(pairs)
    assert out[0][0] == "2026-01"
    assert out[0][1] == pytest.approx(1.01 * 1.02 - 1)


@pytest.mark.unit
def test_stress_tests_require_beta():
    assert stress_tests(None)["available"] is False
    out = stress_tests(1.2)
    assert out["available"] is True
    assert out["worst"]["estimated_loss"] <= 0


@pytest.mark.unit
def test_risk_profile_marks_var_breach():
    # 每 4 天一次 -15% → 95% 历史 VaR ≈15% >10%
    rows = []
    value = 1e6
    for i in range(80):
        ret = -0.15 if i % 4 == 0 else 0.01
        pnl = value * ret
        value += pnl
        rows.append(
            {
                "date": f"2026-03-{i + 1:02d}",
                "total_asset": value,
                "today_pnl": pnl,
            }
        )
    pairs = daily_returns_from_snapshots(rows)["returns"]
    block = risk_profile(pairs, beta=1.0, ff5=False)
    assert block["var95"]["sufficient"] is True
    assert block["var_breach"] is True
