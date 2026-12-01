"""两融/情绪/财务面板的单元测试（合成数据）。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backend.scripts.financial_pit_panel import build_quarterly
from backend.scripts.margin_research_panel import add_features, market_panel


def _stock_frame():
    dates = pd.bdate_range("2020-01-01", periods=25)
    rows = []
    for i, d in enumerate(dates):
        rows.append(
            {
                "date": d,
                "symbol": "A",
                "fin_bal": 100.0 + i,
                "fin_net": 1.0,
                "slo_vol": 10.0,
                "slo_net": 0.1,
            }
        )
    return pd.DataFrame(rows)


def test_fin_chg20_and_lag1_do_not_look_ahead():
    df = add_features(_stock_frame(), ["symbol"]).set_index("date")
    dates = df.index

    # 第 21 行（index 20）的 20 日变化 = 120/100-1
    assert df.loc[dates[20], "fin_chg20"] == pytest.approx(120 / 100 - 1)
    # lag1 必须是上一行（index 20）的值，不能用当日
    assert df.loc[dates[21], "fin_chg20_lag1"] == pytest.approx(
        df.loc[dates[20], "fin_chg20"]
    )
    assert df.loc[dates[21], "fin_chg20"] == pytest.approx(121 / 101 - 1)


def test_market_panel_sums_across_symbols():
    a = _stock_frame()
    b = _stock_frame()
    b["symbol"] = "B"
    b["fin_bal"] = 50.0
    stock = pd.concat([a, b], ignore_index=True)
    market = market_panel(stock).set_index("date")
    assert market.loc[market.index[0], "fin_bal"] == pytest.approx(150.0)
    assert market.loc[market.index[0], "n"] == 2


def test_financial_pit_uses_only_announced_reports():
    pit = pd.DataFrame(
        {
            "symbol": ["A", "A"],
            "report_date": pd.to_datetime(["2019-12-31", "2020-03-31"]),
            "ann_date": pd.to_datetime(["2020-01-15", "2020-04-20"]),
            "roe": [10.0, 12.0],
            "rev_growth": [5.0, 8.0],
            "profit_growth": [6.0, 9.0],
            "gross_margin": [30.0, 31.0],
            "net_profit": [1.0, 2.0],
            "eps": [0.1, 0.2],
        }
    )
    asofs = pd.DatetimeIndex(["2020-02-01", "2020-05-01"])
    out = build_quarterly(pit, asofs).set_index("asof")

    # 2 月只能用 1 月 15 日公告的年报；5 月才能用 4 月 20 日公告的一季报
    assert out.loc[pd.Timestamp("2020-02-01"), "report_date"] == pd.Timestamp("2019-12-31")
    assert out.loc[pd.Timestamp("2020-02-01"), "roe"] == pytest.approx(10.0)
    assert out.loc[pd.Timestamp("2020-05-01"), "report_date"] == pd.Timestamp("2020-03-31")
    assert out.loc[pd.Timestamp("2020-05-01"), "roe"] == pytest.approx(12.0)
    assert np.isfinite(out.loc[pd.Timestamp("2020-05-01"), "roe_cs"])
