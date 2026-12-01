"""P0-4 每日选股执行口径：T+1 开盘入场 / 涨停不可买 / 成本后红线。"""

from __future__ import annotations

import pytest

from backend.scripts.eval.daily_selection import (
    _forward_pick,
    _limit_pct,
    score_realized,
)


def _bars(entry_open=10.0, exit_close=11.0, prev_close=9.5):
    return [
        {"open": 9.6, "close": prev_close},
        {"open": entry_open, "close": 10.2},
        {"open": 10.3, "close": 10.5},
        {"open": 10.6, "close": exit_close},
    ]


@pytest.mark.unit
def test_forward_pick_uses_next_open_as_entry():
    out = _forward_pick("600036.SH", _bars(entry_open=10.0, exit_close=11.0), 2)
    assert out["realized_return"] == pytest.approx(0.10)
    assert out["entry_price"] == 10.0
    assert out["entry_fallback"] is False


@pytest.mark.unit
def test_forward_pick_marks_limit_up_untradable():
    # 前收 9.5，次日开盘 10.45 = +10% → 主板涨停，买不进
    out = _forward_pick("600036.SH", _bars(entry_open=10.45), 2)
    assert out["untradable"] is True
    assert "涨停" in out["untradable_reason"]


@pytest.mark.unit
def test_limit_pct_by_board():
    assert _limit_pct("300750.SZ") == 0.20
    assert _limit_pct("688981.SH") == 0.20
    assert _limit_pct("830799.BJ") == 0.30
    assert _limit_pct("600036.SH") == 0.10


@pytest.mark.unit
def test_realized_excludes_untradable_and_applies_cost():
    picks = [
        {"symbol": "A", "realized_return": 0.01, "untradable": False},
        {"symbol": "B", "realized_return": 0.02, "untradable": False},
        {"symbol": "C", "realized_return": 0.50, "untradable": True},
    ]
    dim = score_realized(picks, 0.0, horizon=5, round_trip_cost=0.002)
    assert dim.score is not None
    assert dim.detail["n"] == 2
    assert dim.detail["n_untradable"] == 1
    assert dim.detail["net_excess"] == pytest.approx(0.015 - 0.002)
    assert dim.detail["bootstrap_ci"] is None  # 样本 <5 不编 CI


@pytest.mark.unit
def test_realized_red_line_when_net_negative_and_ci_upper_negative():
    picks = [
        {"symbol": f"S{i}", "realized_return": -0.03 - i * 0.001, "untradable": False}
        for i in range(10)
    ]
    dim = score_realized(picks, 0.0, horizon=5, round_trip_cost=0.002)
    assert dim.red_line_failed is True
    assert "成本后超额" in dim.detail["red_line"]
