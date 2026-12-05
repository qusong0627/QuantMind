"""P4 严格回测机构闸门：PBO / DSR / HAC / 高成本净收益。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

_PATH = _REPO / "backend" / "scripts" / "model_eval" / "strict_backtest.py"
_spec = importlib.util.spec_from_file_location("qm_strict_backtest", _PATH)
sb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sb)


def _records(n_periods: int, configs: dict[int, float], seed: int) -> dict[int, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-02", periods=n_periods).strftime("%Y%m%d")
    out = {}
    for n, mean in configs.items():
        out[n] = pd.DataFrame({
            "date": dates,
            "ret": mean + rng.normal(scale=0.002, size=n_periods),
            "amt": np.full(n_periods, 1e8),
        })
    return out


def test_rigor_gate_promotes_stable_dominant_config():
    rec = _records(180, {3: 0.020, 5: -0.010}, seed=1)
    out = sb.rigor_summary(rec, [3, 5], [0.0015, 0.0025, 0.0040], horizon=5)
    assert out["sufficient"] is True
    assert out["best_topn"] == 3
    assert out["pbo"]["pbo"] <= 0.25
    assert out["dsr"]["dsr"] >= 0.95
    assert out["hac_t"] >= 2
    assert out["action"] == "promote"
    assert out["checks"]["pbo_low"] is True


def test_rigor_gate_insufficient_matrix_not_promotable():
    rec = _records(60, {3: 0.01, 5: 0.0}, seed=2)
    out = sb.rigor_summary(rec, [3, 5], [0.0025], horizon=5)
    assert out["sufficient"] is False
    assert "矩阵不足" in out["reason"]


def test_rigor_gate_blocks_high_pbo():
    # 两组配置噪声很大，IS 选出的赢家 OOS 不稳定 → PBO 高
    rng = np.random.default_rng(3)
    dates = pd.bdate_range("2024-01-02", periods=240).strftime("%Y%m%d")
    rec = {
        n: pd.DataFrame({"date": dates, "ret": rng.normal(0, 0.03, len(dates)), "amt": 1e8})
        for n in (3, 5)
    }
    out = sb.rigor_summary(rec, [3, 5], [0.0025], horizon=5)
    assert out["sufficient"] is True
    assert out["action"] in ("block", "watch", "hold")
    assert "promote" != out["action"]


def test_legacy_strict_exit_respects_blocked_short_mask():
    px = {
        ("20240103", "A"): (10.0, 10.0, 10.0, 1000.0, 1e4),
        ("20240104", "A"): (10.0, 11.0, 10.0, 1000.0, 1e4),
    }
    cal = ["20240102", "20240103", "20240104"]
    cidx = {d: i for i, d in enumerate(cal)}
    ret, extra = sb.exit_return(
        px, cal, cidx, "20240102", "A", 10.0, horizon=1,
        blocked_short={("20240103", "A")},
    )
    assert abs(ret - 0.10) < 1e-12
    assert extra == 1
