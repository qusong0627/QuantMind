"""回归测试：QuantDB 的 ST / 退市标志及涨跌停过滤。"""

import pandas as pd
import pytest

from backend.services.engine.alpha_agent.statistical.panel import (
    build_symbol_metadata,
    map_to_panel,
)
from backend.services.engine.alpha_agent.statistical.tradability import (
    TradabilityConfig,
    build_mask,
)


@pytest.mark.parametrize("arrow_backed", [False, True], ids=["string", "arrow"])
def test_symbol_metadata_parses_string_flags(arrow_backed: bool) -> None:
    dtype = object
    if arrow_backed:
        pa = pytest.importorskip("pyarrow")
        dtype = pd.ArrowDtype(pa.large_string())
    raw = pd.DataFrame(
        {
            "Symbol": ["000001.SZ", "000002.SZ", "000004.SZ", "000005.SZ"],
            "IsSTGP": pd.array(["0", "1", None, "invalid"], dtype=dtype),
            "IsQuitGP": pd.array(["1", "0", "invalid", None], dtype=dtype),
        },
        index=[4, 3, 2, 1],
    )

    metadata = build_symbol_metadata(raw)

    assert metadata["is_st"].tolist() == [False, True, False, False]
    assert metadata["is_quit"].tolist() == [True, False, False, False]


def test_symbol_metadata_preserves_numeric_and_boolean_flags() -> None:
    raw = pd.DataFrame(
        {
            "Symbol": ["000001.SZ", "000002.SZ", "000004.SZ"],
            "IsSTGP": pd.array([0, 1, None], dtype="Int64"),
            "IsQuitGP": pd.array([True, False, None], dtype="boolean"),
        }
    )

    metadata = build_symbol_metadata(raw)

    assert metadata["is_st"].tolist() == [False, True, False]
    assert metadata["is_quit"].tolist() == [True, False, False]


def test_symbol_metadata_defaults_missing_flags_to_false() -> None:
    metadata = build_symbol_metadata(pd.DataFrame({"Symbol": ["000001.SZ"]}))

    assert metadata["is_st"].tolist() == [False]
    assert metadata["is_quit"].tolist() == [False]


def test_string_st_flags_do_not_filter_ordinary_stock_at_six_percent() -> None:
    metadata = build_symbol_metadata(
        pd.DataFrame({"Symbol": ["000001.SZ", "000002.SZ"], "IsSTGP": ["0", "1"]})
    )
    dates = pd.to_datetime(["2024-01-02", "2024-01-03"])
    index = pd.MultiIndex.from_product(
        [dates, ["sz000001", "sz000002"]], names=["trade_date", "symbol"]
    )
    prices = pd.DataFrame({"close": [100.0, 100.0, 106.0, 106.0]}, index=index)
    prices["is_st"] = map_to_panel(prices, metadata["is_st"])

    mask, report = build_mask(prices, cfg=TradabilityConfig(exclude_suspended=False))

    assert mask.loc[dates[1]].to_dict() == {"sz000001": True, "sz000002": False}
    assert report.n_limit_locked == 1
