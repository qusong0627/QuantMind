"""P0-3 HAC / 体检严格口径。"""

from __future__ import annotations

import numpy as np
import pytest

from backend.scripts.eval import stat_tools as st


@pytest.mark.unit
def test_hac_t_stat_accounts_for_autocorrelation():
    rng = np.random.default_rng(11)
    n = 500
    # AR(1) 正自相关：普通 t 会高估，HAC 应给出更保守的 t
    eps = rng.normal(0, 0.01, n)
    x = np.empty(n)
    x[0] = eps[0]
    for i in range(1, n):
        x[i] = 0.6 * x[i - 1] + eps[i]
    x += 0.001
    hac = st.hac_t_stat(x)
    naive = float(np.mean(x) / (np.std(x, ddof=1) / np.sqrt(n)))
    assert hac["sufficient"] is True
    assert hac["lag"] >= 1
    assert abs(hac["t"]) < abs(naive)


@pytest.mark.unit
def test_factor_regression_reports_hac_and_ols():
    rng = np.random.default_rng(5)
    n = 800
    bench = rng.normal(0.0002, 0.01, n)
    strat = 0.0004 + 0.4 * bench + rng.normal(0, 0.006, n)
    res = st.factor_regression(strat, bench)
    assert res["sufficient"] is True
    assert res["hac"] is True
    assert res["hac_lag"] >= 0
    assert res["alpha_t"] == res["alpha_t_hac"]
    assert res["alpha_t_ols"] is not None


@pytest.mark.unit
def test_health_strict_caps_missing_pbo_at_b():
    from backend.scripts.eval.health_check import run_health_check

    rng = np.random.default_rng(21)
    n = 1200
    bench = rng.normal(0, 0.01, n)
    strat = 0.001 + 0.2 * bench + rng.normal(0, 0.005, n)
    res = run_health_check(strat, benchmark_returns=bench, strict=True)
    assert res["policy"] == "strict"
    assert res["verdict"] in {"A", "B"}
    assert res["verdict"] != "A"
    assert res["tests"]["pbo"]["sufficient"] is False


@pytest.mark.unit
def test_pbo_high_flags_luck():
    from backend.scripts.eval.health_check import classify_backtest_health

    tests = {
        "factor_regression": {
            "sufficient": True,
            "alpha_significant": True,
            "alpha_t": 3.0,
            "alpha_annual": 0.1,
            "r2": 0.1,
        },
        "dsr": {"sufficient": True, "passes_095": True, "dsr": 0.99},
        "bootstrap": {"sufficient": True, "return_ci_crosses_zero": False},
        "concentration": {"sufficient": True, "kills_alpha": False},
        "regime": {"sufficient": True, "all_alive": True, "regimes_covered": ["牛", "熊"]},
        "min_trl": {"sufficient": True, "adequate": True},
        "pbo": {"sufficient": True, "pbo": 0.6},
        "_actual_annual": 0.2,
    }
    out = classify_backtest_health(tests, n_days=500)
    assert out["verdict"] == "L"
    assert any("PBO" in r for r in out["reasons"])
