"""QMT 数据工具箱的纯函数单测（口径/占位行/文档 diff）。"""

from __future__ import annotations

import pandas as pd
import pytest

from backend.scripts.qmt_api.doc_sync import Heading, diff, function_names, parse_headings
from backend.scripts.qmt_api.export_fundamentals import collapse_by_anntime, long_frame
from backend.scripts.qmt_api.backfill_financials import (
    align_to_quantdb,
    collapse_reports,
    to_date_str,
)
from backend.scripts.qmt_api.models import (
    Bar,
    as_float,
    coverage_by_date,
    dividend_rows,
    dividend_warning,
    is_placeholder,
    ms_to_trade_date,
    qmt_bars,
    split_batches,
    tdx_bars,
    validate_dividend_type,
)


class TestAsFloat:
    def test_parses_bridge_string_values(self):
        # Arrange / Act / Assert
        assert as_float("1032418.94") == pytest.approx(1032418.94)
        assert as_float(None) is None
        assert as_float("") is None
        assert as_float(True) is None


class TestSplitBatches:
    def test_splits_evenly_and_keeps_remainder(self):
        batches = list(split_batches(["a", "b", "c"], 2))
        assert batches == [["a", "b"], ["c"]]

    def test_rejects_non_positive_size(self):
        with pytest.raises(ValueError):
            list(split_batches(["a"], 0))


class TestPlaceholder:
    def test_zero_volume_is_placeholder(self):
        assert is_placeholder(0, 3.18) is True

    def test_zero_close_is_placeholder(self):
        assert is_placeholder(100, 0) is True

    def test_normal_bar_is_not_placeholder(self):
        assert is_placeholder(100, 3.18) is False


class TestQmtBars:
    def _records(self, volume=100, close=10.5):
        return {
            "stime": ["20261117"],
            "open": [10.0],
            "high": [10.8],
            "low": [9.9],
            "close": [close],
            "preClose": [10.2],
            "volume": [volume],
            "amount": [1050000.0],
            "suspendFlag": [0],
        }

    def test_builds_bar_with_qmt_units(self):
        bar = qmt_bars("600519.SH", "贵州茅台", self._records(), 0)
        assert bar is not None
        assert bar.trade_date == "20261117"
        assert bar.volume_hand == 100
        assert bar.change_pct == pytest.approx(2.9412, abs=1e-3)

    def test_drops_placeholder_row(self):
        assert qmt_bars("600519.SH", "贵州茅台", self._records(volume=0), 0) is None

    def test_out_of_range_index_returns_none(self):
        assert qmt_bars("600519.SH", "贵州茅台", self._records(), 5) is None


class TestTdxBars:
    def _row(self):
        return {
            "Date": ["20261117"],
            "Open": ["74.04"],
            "High": ["75.16"],
            "Low": ["70.52"],
            "Close": ["71.76"],
            "Volume": ["141797952.00"],
            "Amount": ["1032418.94"],
        }

    def test_converts_shares_to_hands_and_wan_to_yuan(self):
        bar = tdx_bars("002384.SZ", "东山精密", self._row(), 0)
        assert bar is not None
        assert bar.volume_hand == pytest.approx(1417979.52)
        assert bar.amount_yuan == pytest.approx(10324189400.0)
        assert bar.pre_close is None  # TDX 日线不带前收


class TestBarDerived:
    def test_change_pct_is_none_without_pre_close(self):
        bar = Bar("600519.SH", "贵州茅台", "20261117", 1, 1, 1, 10, None, 100, 1000)
        assert bar.change is None and bar.change_pct is None


class TestDividendGuard:
    def test_front_over_long_span_warns(self):
        warning = dividend_warning("front", "20100101", "20261117")
        assert warning is not None and "back_ratio" in warning

    def test_front_over_short_span_is_fine(self):
        assert dividend_warning("front", "20250101", "20261117") is None

    def test_back_is_never_warned(self):
        assert dividend_warning("back", "20100101", "20261117") is None

    def test_invalid_type_rejected(self):
        with pytest.raises(ValueError):
            validate_dividend_type("qfq")


class TestCoverage:
    def test_counts_rows_per_trade_date(self):
        rows = [{"trade_date": "20261117"}, {"trade_date": "20261117"}, {"trade_date": "20261116"}]
        assert coverage_by_date(rows) == {"20261116": 1, "20261117": 2}


class TestDividendRows:
    def test_parses_slots_and_ex_date(self):
        payload = {"1718726400000": [30.876, 0, 0, 0, 0, 0, 1.020716]}
        rows = dividend_rows("600519.SH", payload)
        assert rows[0]["ex_date"] == "20240619"
        assert rows[0]["dividend"] == pytest.approx(30.876)
        assert rows[0]["factor"] == pytest.approx(1.020716)

    def test_sorted_by_ex_date(self):
        payload = {"1734624000000": [2.0, 0, 0, 0, 0, 0, 1.01], "1718726400000": [1.0, 0, 0, 0, 0, 0, 1.02]}
        rows = dividend_rows("600519.SH", payload)
        assert [r["ex_date"] for r in rows] == ["20240619", "20241220"]

    def test_ignores_non_dict_or_bad_keys(self):
        assert dividend_rows("x", None) == []
        assert dividend_rows("x", {"bad": [1]}) == []

    def test_ms_to_trade_date(self):
        assert ms_to_trade_date(1718726400000) == "20240619"
        assert ms_to_trade_date(0) is None


class TestFinancialReshape:
    def test_long_frame_splits_multiindex(self):
        columns = pd.MultiIndex.from_tuples(
            [("index", ""), ("600519.SH", "m_timetag"), ("600519.SH", "revenue")]
        )
        df = pd.DataFrame([[0, 20240102, 100.0]], columns=columns)
        out = long_frame(df, ["600519.SH"])
        assert out.loc[0, "stock_code"] == "600519.SH"
        assert out.loc[0, "revenue"] == pytest.approx(100.0)
        assert "index" not in out.columns

    def test_long_frame_handles_rpc_stringified_columns(self):
        # Redis RPC 把 (股票, 字段) 元组序列化成字符串
        df = pd.DataFrame(
            [[0, 20240102, 100.0]],
            columns=["('index', '')", "('600519.SH', 'm_timetag')", "('600519.SH', 'revenue')"],
        )
        out = long_frame(df, ["600519.SH", "000001.SZ"])
        assert out["stock_code"].tolist() == ["600519.SH"]
        assert out.loc[0, "m_timetag"] == 20240102
        assert out.loc[0, "revenue"] == pytest.approx(100.0)

    def test_collapse_keeps_one_row_per_announcement(self):
        df = pd.DataFrame(
            {
                "stock_code": ["600519.SH"] * 4,
                "m_timetag": [20240102, 20240103, 20240402, 20240403],
                "m_anntime": [20231231, 20231231, 20240331, 20240331],
                "revenue": [100.0, 100.0, 200.0, 200.0],
            }
        )
        out = collapse_by_anntime(df)
        assert len(out) == 2
        assert out["effective_from"].tolist() == [20240102, 20240402]
        assert out["effective_to"].tolist() == [20240103, 20240403]


class TestAdjustmentChain:
    def test_apply_cum_uses_last_event_on_or_before(self):
        from backend.scripts.qmt_api.backfill_adjustment_chain import apply_cum

        frame = pd.DataFrame(
            {
                "symbol": ["600519.SH", "600519.SH"],
                "time": pd.to_datetime(["2015-01-05", "2015-12-31"]),
            }
        )
        factors = pd.DataFrame(
            {
                "symbol": ["600519.SH", "600519.SH"],
                "ex_date": ["20140717", "20150717"],
                "cum": [1.10, 1.10 * 1.12],
            }
        )
        cum = apply_cum(frame, factors)
        assert cum.tolist() == pytest.approx([1.10, 1.232])

    def test_apply_cum_without_events_is_one(self):
        from backend.scripts.qmt_api.backfill_adjustment_chain import apply_cum

        frame = pd.DataFrame({"symbol": ["000001.SZ"], "time": pd.to_datetime(["2015-06-30"])})
        factors = pd.DataFrame({"symbol": [], "ex_date": [], "cum": []})
        assert apply_cum(frame, factors).tolist() == [1.0]


class TestRefdata:
    def test_baostock_code_to_symbol(self):
        from backend.scripts.qmt_api.refdata_baostock import baostock_symbol

        assert baostock_symbol("sh.600005") == "600005.SH"
        assert baostock_symbol("sz.000022") == "000022.SZ"


class TestBackfillFinancials:
    def test_to_date_str_handles_ms_and_yyyymmdd(self):
        assert to_date_str(1427731200000) == "20150331"   # 北京时间零点
        assert to_date_str("20160331") == "20160331"
        assert to_date_str(None) is None

    def test_collapse_reports_keeps_one_row_per_period(self):
        frame = pd.DataFrame(
            {
                "m_timetag": [1427731200000, 1427731200000, 1438300800000],
                "m_anntime": [1427731200000, 1427731200000, 1438300800000],
                "tot_assets": [100.0, 100.0, 200.0],
            }
        )
        out = collapse_reports(frame)
        assert out["m_timetag"].tolist() == ["20150331", "20150731"]
        assert out["tot_assets"].tolist() == [100.0, 200.0]

    def test_align_to_quantdb_fills_missing_columns(self):
        frame = pd.DataFrame({"m_timetag": ["20150331"], "tot_assets": [100.0]})
        out = align_to_quantdb(frame, ["m_timetag", "tot_assets", "goodwill", "Symbol"], "600519.SH")
        assert list(out.columns) == ["m_timetag", "tot_assets", "goodwill", "Symbol"]
        assert out.loc[0, "goodwill"] != out.loc[0, "goodwill"]  # NaN
        assert out.loc[0, "Symbol"] == "600519.SH"


class TestDocSync:
    HTML = """
    <h2>获取行情数据</h2>
    <h3>ContextInfo.get_market_data_ex - 获取行情数据</h3>
    <h3>ContextInfo.get_full_tick - 获取全推数据</h3>
    <h4>资产负债表 (ASHAREBALANCESHEET)</h4>
    """

    def test_parse_headings_keeps_levels(self):
        headings = parse_headings(self.HTML)
        assert headings[0] == Heading(2, "获取行情数据")
        assert [h.level for h in headings] == [2, 3, 3, 4]

    def test_function_names_strips_context_prefix(self):
        names = function_names(parse_headings(self.HTML))
        assert names == ["get_full_tick", "get_market_data_ex"]

    def test_diff_reports_added_and_removed(self):
        before = {"functions": ["a", "b"]}
        after = {"functions": ["b", "c"]}
        assert diff(before, after)["new"] == ["c"]
        assert diff(before, after)["removed"] == ["a"]

    def test_first_run_marks_everything_new(self):
        result = diff(None, {"functions": ["a"]})
        assert result["first_run"] is True and result["new"] == ["a"]
