"""Regression tests for the L2 factor evaluation metrics."""

import numpy as np
import pandas as pd
import pytest

from backend.scripts.evaluate_factors import (
    compute_ic_series_vectorized,
    estimate_turnover,
    evaluate_l2_factors,
)


def test_batch_rank_ic_ranks_each_factor_on_its_valid_pairs():
    dates = pd.date_range("2024-01-02", periods=2)
    day = pd.DataFrame(
        {
            "fwd": np.r_[np.arange(12.0) // 2, np.nan, np.nan, 6.0, 7.0],
            "tied": [0, 1, np.nan, 2, 2, 1, 3, np.nan, 4, 3, 5, 5, 0, 0, 4, 5],
            "sparse": np.r_[np.arange(9.0), np.full(3, np.nan), 9, 10, np.nan, np.nan],
            "constant": 1.0,
            "disjoint": np.where(np.arange(16) == 12, 5.0, np.nan),
        }
    )
    frame = pd.concat(
        [
            day.assign(trade_date=dates[1], perfect=day["fwd"]),
            day.assign(trade_date=dates[0], perfect=-day["fwd"]),
        ]
    )
    factors = ["perfect", "tied", "sparse", "constant", "disjoint"]

    result = compute_ic_series_vectorized(frame, factors, "fwd")

    assert result.index.tolist() == dates.tolist()
    assert result.columns.tolist() == factors
    assert result["perfect"].tolist() == pytest.approx([-1.0, 1.0])
    expected = day[["tied", "fwd"]].corr(method="spearman").iloc[0, 1]
    assert result["tied"].tolist() == pytest.approx([expected, expected])
    assert result[["sparse", "constant", "disjoint"]].isna().all().all()


def test_batch_rank_ic_does_not_report_zero_when_all_pairs_are_missing():
    frame = pd.DataFrame(
        {
            "trade_date": "2024-01-02",
            "factor": np.r_[np.arange(12.0), np.full(12, np.nan)],
            "fwd": np.r_[np.full(12, np.nan), np.arange(12.0)],
        }
    )

    result = compute_ic_series_vectorized(frame, ["factor"], "fwd")

    assert pd.isna(result.at["2024-01-02", "factor"])


def _turnover_panel(*orders):
    dates = pd.bdate_range("2024-01-02", periods=len(orders))
    return pd.DataFrame(
        [
            (date, f"S{symbol:03d}", float(rank))
            for date, order in zip(dates, orders, strict=True)
            for rank, symbol in enumerate(order)
        ],
        columns=["trade_date", "symbol", "factor"],
    )


@pytest.mark.parametrize(
    ("second_day", "expected"),
    [
        ([*range(20), *reversed(range(20, 80)), *range(80, 100)], 0.0),
        ([*range(60), *range(80, 100), *range(60, 80)], 0.5),
        (list(reversed(range(100))), 1.0),
    ],
)
def test_turnover_counts_new_holdings_in_both_tails(second_day, expected):
    frame = _turnover_panel(range(100), second_day)

    assert estimate_turnover(frame, "factor") == pytest.approx(expected)


def test_turnover_uses_requested_group_size():
    first_day = list(range(100))
    second_day = first_day.copy()
    second_day[79:81] = [80, 79]
    frame = _turnover_panel(first_day, second_day)

    assert estimate_turnover(frame, "factor", n_quantiles=5) == pytest.approx(0.025)
    assert estimate_turnover(frame, "factor", n_quantiles=10) == 0.0


def test_turnover_skips_unobservable_portfolios():
    frame = _turnover_panel(range(100), range(100), reversed(range(100)))
    dates = frame["trade_date"].unique()
    frame.loc[frame["trade_date"] == dates[1], "factor"] = np.nan

    assert estimate_turnover(frame, "factor") == 1.0
    assert estimate_turnover(frame[frame["trade_date"] == dates[0]], "factor") == 0.0
    assert estimate_turnover(frame.iloc[:0], "factor") == 0.0


def test_l2_evaluation_uses_corrected_ic_and_turnover():
    forward = tuple(range(100))
    backward = forward[::-1]
    frame = _turnover_panel(forward, backward, forward, backward, forward, backward)
    frame["fwd_ret_3d"] = frame["factor"]
    frame["fwd_ret_1d"] = -frame["factor"]

    summary, daily_ic = evaluate_l2_factors(frame, ["factor"])

    assert daily_ic["factor"].tolist() == pytest.approx([1.0] * 6)
    assert summary.loc[0, "ic_1d"] == pytest.approx(-1.0)
    assert summary.loc[0, "turnover"] == 1.0
    assert summary.loc[0, "net_ic"] == pytest.approx(1.0 - 6.0 / 10000)
