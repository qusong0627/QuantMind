"""P3.2 多种子稳定性审计的机构级验证。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

_REPO = Path(__file__).resolve().parents[2]
_TRAINING = _REPO / "docker" / "training"
if str(_TRAINING) not in sys.path:
    sys.path.insert(0, str(_TRAINING))

_PATH = _TRAINING / "diagnostics" / "seed_stability.py"
_spec = importlib.util.spec_from_file_location("qm_seed_stability", _PATH)
seed_stability = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_stability)


def test_normalize_seed_audit_defaults_and_clamps():
    off = seed_stability.normalize_seed_audit({"enabled": False})
    assert off == {"enabled": False}
    n = seed_stability.normalize_seed_audit({"enabled": True, "n_seeds": 99})
    assert n["seeds"] == [42, 43, 44, 45, 46]
    assert n["std_threshold"] == 0.02
    one = seed_stability.normalize_seed_audit({"enabled": True, "seeds": [7]})
    assert one["seeds"] == [7, 8]


def test_summarize_seed_ics_stability_rules():
    stable = seed_stability.summarize_seed_ics([0.10, 0.11, 0.09], std_threshold=0.02)
    assert stable["n"] == 3
    assert stable["stable"] is True
    assert stable["ic_min"] == 0.09
    unstable = seed_stability.summarize_seed_ics([0.10, 0.15, -0.02], std_threshold=0.02)
    assert unstable["stable"] is False
    empty = seed_stability.summarize_seed_ics([], std_threshold=0.02)
    assert empty["stable"] is False and empty["n"] == 0


def _frame(n_days: int, n_symbols: int, seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-02", periods=n_days)
    rows = []
    for d in dates:
        for s in range(n_symbols):
            x1 = rng.normal()
            x2 = rng.normal()
            rows.append({
                "symbol": f"S{s:03d}",
                "trade_date": d,
                "f1": x1,
                "f2": x2,
                "f3": rng.normal(),
                "label": 0.4 * x1 - 0.2 * x2 + rng.normal(scale=0.05),
            })
    return pd.DataFrame(rows)


def test_run_seed_audit_lightgbm_synthetic_no_test():
    train = _frame(20, 30, 1)
    val = _frame(5, 30, 2)
    cfg = {
        "model": {
            "type": "lightgbm",
            "num_boost_round": 8,
            "early_stopping_rounds": 5,
            "params": {"learning_rate": 0.1, "num_leaves": 7, "verbose": -1},
        },
        "preprocessing": {"enabled": False},
        "seed_audit": {"enabled": True, "seeds": [42, 43], "max_seconds": 60},
        "label": {"target_mode": "return"},
    }
    report = seed_stability.run_seed_audit(cfg, ["f1", "f2", "f3"], train, val)
    assert report["enabled"] is True
    assert report["supported"] is True
    assert report["summary"]["n"] == 2
    assert len(report["trials"]) == 2
    assert all(np.isfinite(t["ic"]) for t in report["trials"])
    # 审计不接收 test 参数：结构上不可能读测试集
    assert "test" not in report


def test_run_seed_audit_skips_dl_model():
    report = seed_stability.run_seed_audit(
        {"model": {"type": "nativetft"}, "seed_audit": {"enabled": True}},
        ["f1"], _frame(5, 2, 3), _frame(2, 2, 4),
    )
    assert report["enabled"] is True
    assert report["supported"] is False
    assert "不支持" in report["reason"]
