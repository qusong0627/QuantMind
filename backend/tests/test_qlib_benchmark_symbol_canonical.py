import pytest

from backend.services.engine.qlib_app.services.backtest_persistence import (
    BacktestPersistence,
)
from backend.services.engine.qlib_app.utils.benchmark_symbol import (
    canonical_benchmark_symbol,
    normalize_benchmark_symbol,
)


@pytest.mark.parametrize(
    ("raw", "expected_qlib", "expected_canonical"),
    [
        ("sh000300", "sh000300", "000300.SH"),
        ("SH000300", "sh000300", "000300.SH"),
        ("000300.SH", "sh000300", "000300.SH"),
        ("csi300", "sh000300", "000300.SH"),
        ("HS300", "sh000300", "000300.SH"),
        ("IDX_SH000300", "sh000300", "000300.SH"),
        ("SZ399300", "sh000300", "000300.SH"),
        ("399300.SZ", "sh000300", "000300.SH"),
        ("sh000905", "sh000905", "000905.SH"),
        ("csi500", "sh000905", "000905.SH"),
        ("sh000852", "sh000852", "000852.SH"),
        ("csi1000", "sh000852", "000852.SH"),
        ("sz399006", "sz399006", "399006.SZ"),
        (None, "sh000300", "000300.SH"),
        ("", "sh000300", "000300.SH"),
    ],
)
def test_benchmark_symbol_boundary_conversion(
    raw: str | None, expected_qlib: str, expected_canonical: str
) -> None:
    assert normalize_benchmark_symbol(raw) == expected_qlib
    assert canonical_benchmark_symbol(raw) == expected_canonical


def test_persistence_normalizes_benchmark_symbol_without_mutating_input() -> None:
    original = {
        "benchmark_symbol": "sh000300",
        "config": {"benchmark_symbol": "csi500", "initial_capital": 1000000},
    }
    normalized = BacktestPersistence._normalize_benchmark_in_mapping(original)
    assert normalized is not None
    assert normalized["benchmark_symbol"] == "000300.SH"
    assert normalized["config"]["benchmark_symbol"] == "000905.SH"
    assert original["benchmark_symbol"] == "sh000300"
    assert original["config"]["benchmark_symbol"] == "csi500"


def test_persistence_keeps_empty_benchmark_symbol_untouched() -> None:
    assert BacktestPersistence._normalize_benchmark_in_mapping(None) is None
    assert BacktestPersistence._normalize_benchmark_in_mapping({}) == {}
    assert BacktestPersistence._normalize_benchmark_in_mapping(
        {"benchmark_symbol": None}
    ) == {"benchmark_symbol": None}
    assert BacktestPersistence._normalize_benchmark_in_mapping(
        {"benchmark_symbol": ""}
    ) == {"benchmark_symbol": ""}
