"""事件行情上下文：pre5 / volume_ratio 的 PIT 口径。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from backend.shared.news_market_context import compute_context, lookup


def _panels(days: int = 40):
    dates = pd.date_range("2026-12-01", periods=days, freq="D")
    close = pd.DataFrame(
        {
            "A": np.arange(1, days + 1, dtype=float),
            "B": np.arange(1, days + 1, dtype=float) * 2,
        },
        index=dates,
    )
    volume = pd.DataFrame({"A": [100.0] * days, "B": [200.0] * days}, index=dates)
    return dates, close, volume


def test_context_uses_only_prior_days_and_volume_ratio():
    dates, close, volume = _panels()

    ctx = compute_context(close, volume)
    day = dates[25]
    got = lookup(ctx, day, "A")

    # 价格单调上涨 → 截至 D-1 的 5 日收益为正
    assert got["pre5"] is not None and got["pre5"] > 0
    # 成交量恒定 → D-1 量 / 前 20 日均量 = 1
    assert got["volume_ratio"] == 1.0


def test_context_missing_symbol_or_date_returns_none():
    dates, close, volume = _panels()
    ctx = compute_context(close, volume)

    assert lookup(ctx, dates[25], "NOPE") == {"pre5": None, "volume_ratio": None}
    assert lookup(ctx, pd.Timestamp("2030-01-01"), "A") == {
        "pre5": None,
        "volume_ratio": None,
    }


def test_sector_neutralization_removes_common_move():
    dates, close, volume = _panels()
    sector = pd.Series({"A": "bank", "B": "bank"})

    ctx = compute_context(close, volume, sector)
    got = lookup(ctx, dates[25], "A")

    # 同行业同涨幅 → 行业调整后的 5 日收益为 0
    assert got["pre5"] == 0.0
