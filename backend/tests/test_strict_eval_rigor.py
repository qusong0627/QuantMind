"""P4.2：严格评估 rigor 与晋升审批闸门。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

_PATH = _REPO / "backend" / "services" / "engine" / "training" / "strict_eval.py"
_spec = importlib.util.spec_from_file_location("qm_strict_eval", _PATH)
se = importlib.util.module_from_spec(_spec)
sys.modules["qm_strict_eval"] = se
_spec.loader.exec_module(se)


def _per_top(n_periods: int, good: float, bad: float):
    rng = np.random.default_rng(4)
    out = {}
    for n, mean in ((20, good), (50, bad)):
        out[str(n)] = [
            {"signal": f"202401{i:04d}", "gross": float(mean + rng.normal(scale=0.002))}
            for i in range(n_periods)
        ]
    return out


def test_strict_eval_rigor_promotes_stable_config():
    report = se.rigor_from_batches(_per_top(80, 0.02, -0.01), top_ns=(20, 50))
    assert report["sufficient"] is True
    assert report["best_topn"] == 20
    assert report["pbo"]["pbo"] <= 0.25
    assert report["dsr"]["dsr"] >= 0.95
    assert report["action"] == "promote"
    assert report["checks"]["hac_t_ge_2"] is True


def test_strict_eval_rigor_insufficient_matrix():
    report = se.rigor_from_batches(_per_top(10, 0.02, -0.01), top_ns=(20, 50))
    assert report["sufficient"] is False


def test_promotion_gate_blocks_high_pbo():
    from backend.services.engine.services.model_rollout_service import strict_report_gate

    report = {
        "results": {
            "test": {
                "top20": {"cost_25bp": {"total": 0.10, "hac_t": 3.0, "psr": 0.99}},
                "rigor": {
                    "sufficient": True,
                    "action": "block",
                    "pbo": {"sufficient": True, "pbo": 0.6},
                    "dsr": {"sufficient": True, "dsr": 0.99},
                    "hac_t": 3.0,
                },
            }
        }
    }
    blocked, reason, warnings = strict_report_gate(
        source_run_id="run_x", report_row={"status": "ready", "report": report}
    )
    assert blocked is True
    assert "PBO" in reason


def test_promotion_gate_warns_when_rigor_missing_old_report():
    from backend.services.engine.services.model_rollout_service import strict_report_gate

    report = {
        "results": {
            "test": {
                "top20": {"cost_25bp": {"total": 0.10, "hac_t": 3.0, "psr": 0.99}},
            }
        }
    }
    blocked, _, warnings = strict_report_gate(
        source_run_id="run_old", report_row={"status": "ready", "report": report}
    )
    assert blocked is False
    assert any("P4 rigor" in w for w in warnings)


def test_strict_data_includes_delisted(tmp_path):
    main = tmp_path / "main"; delisted = tmp_path / "delisted"
    for root, sym in ((main, "000001.SZ"), (delisted, "000004.SZ")):
        d = root / "dt=20240102"; d.mkdir(parents=True)
        pd.DataFrame({"symbol": [sym], "open": [10.0], "close": [11.0], "amount": [1e4], "volume": [1000.0]}).to_parquet(d / "data.parquet")
    data = se.StrictEvalData(kline_dir=main, delisted_kline_dir=delisted, index_dir=tmp_path / "idx")
    assert data.calendar("20240101", "20240103") == ["20240102"]
    prices = data.prices("20240102")
    assert set(prices["symbol"]) == {"000001.SZ", "000004.SZ"}


class _FakeLoader:
    def prices(self, day):
        data = {
            "20240103": {"symbol": ["A"], "close": [11.0], "volume": [1000.0]},
            "20240104": {"symbol": ["A"], "close": [12.0], "volume": [1000.0]},
        }
        return pd.DataFrame(data[day])


def test_strict_delayed_exit_skips_blocked_short_day():
    price, day, extra = se._delayed_exit_price(
        _FakeLoader(), ["20240102", "20240103", "20240104"],
        0, "A", horizon=0, max_delay=2,
        blocked_short={("20240103", "A")},
    )
    assert price == 12.0
    assert day == "20240104"
    assert extra == 1
