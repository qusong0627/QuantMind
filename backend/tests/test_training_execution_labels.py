"""P2.1 双侧可执行标签的机构验证。"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from backend.shared.training.execution import executable_forward_return  # noqa: E402


def _arrays(n=12):
    close = np.array([10.0, 10.0, 10.5, 11.0, 11.5, 12.0, 12.5, 13.0, 13.5, 14.0, 14.5, 15.0])
    entry = close.copy()
    volume = np.ones(n)
    bl = np.zeros(n, dtype=bool)
    bs = np.zeros(n, dtype=bool)
    return entry, close, volume, bl, bs


def test_exit_delays_when_limit_down_blocked():
    entry, close, vol, bl, bs = _arrays()
    bs[3] = True  # 原定 t+1+H 跌停
    bs[4] = True  # 次日仍跌停
    out = executable_forward_return(entry, close, vol, bl, bs, lag=1, horizon=2, max_delay=5)
    # 信号 0：t+1=1 买，t+1+2=3 卖不出 → 顺延到 5
    assert out[0] == (close[5] / entry[1] - 1.0)


def test_entry_limit_up_is_untradeable():
    entry, close, vol, bl, bs = _arrays()
    bl[1] = True
    out = executable_forward_return(entry, close, vol, bl, bs, lag=1, horizon=2, max_delay=5)
    assert np.isnan(out[0])


def test_max_delay_exhausted_returns_nan():
    entry, close, vol, bl, bs = _arrays()
    bs[3:12] = True
    out = executable_forward_return(entry, close, vol, bl, bs, lag=1, horizon=2, max_delay=2)
    assert np.isnan(out[0])


def test_suspension_volume_zero_delays_exit():
    entry, close, vol, bl, bs = _arrays()
    vol[3] = 0
    out = executable_forward_return(entry, close, vol, bl, bs, lag=1, horizon=2, max_delay=5)
    assert out[0] == (close[4] / entry[1] - 1.0)


def test_loader_applies_executable_labels_with_trade_mask(tmp_path):
    import importlib.util
    import pandas as pd

    from pathlib import Path

    _repo = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(_repo / "docker" / "training"))
    _path = _repo / "docker" / "training" / "data" / "loading.py"
    _spec = importlib.util.spec_from_file_location("qm_loading_exec", _path)
    loading = importlib.util.module_from_spec(_spec)
    sys.modules["qm_loading_exec"] = loading
    _spec.loader.exec_module(loading)

    mask_dir = tmp_path / "5_technical_derived" / "trade_mask"
    mask_dir.mkdir(parents=True)
    dates = pd.bdate_range("2024-01-02", periods=12)
    pd.DataFrame({
        "dt": [int(d.strftime("%Y%m%d")) for d in dates],
        "symbol": ["000001.SZ"] * 12,
        "blocked_long": [False] * 12,
        "blocked_short": [False, False, False, True, True] + [False] * 7,
    }).to_parquet(mask_dir / "trade_mask.parquet")
    narrow = pd.DataFrame({
        "symbol": ["000001.SZ"] * 12,
        "trade_date": dates,
        "open": np.linspace(10, 12, 12),
        "close": np.linspace(10, 12, 12),
        "volume": [1000] * 12,
        "label": 0.0,
    })
    out = loading._apply_executable_labels(
        narrow, entry_col="open", close_col="close",
        lag=1, horizon=2, max_delay=5, quantdb_dir=str(tmp_path),
    )
    # 信号 0：t+1=1 买，原定 3 卖；3/4 跌停 → 顺延到 5
    assert abs(float(out.loc[0, "label"]) - (float(out.loc[5, "close"]) / float(out.loc[1, "open"]) - 1.0)) < 1e-12


def test_net_of_cost_preserves_nan():
    from backend.shared.training.execution import net_of_cost
    out = net_of_cost(np.array([0.01, np.nan, -0.02]), 25.0)
    assert abs(float(out[0]) - (0.01 - 0.0025)) < 1e-12
    assert np.isnan(out[1])
    assert abs(float(out[2]) - (-0.02 - 0.0025)) < 1e-12


def test_max_delay_zero_does_not_sell_one_day_late():
    entry, close, vol, bl, bs = _arrays()
    bs[3] = True
    out = executable_forward_return(entry, close, vol, bl, bs, lag=1, horizon=2, max_delay=0)
    assert np.isnan(out[0])
