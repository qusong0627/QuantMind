"""合约到期日规则与交易日历。"""

from __future__ import annotations

from datetime import date

import pytest

from backend.shared.futures_factors.expiry import (
    ContractCode,
    TradingCalendar,
    estimate_last_trade_date,
    last_trading_day_of_month,
    next_trading_day,
    nth_trading_day,
    parse_contract_code,
    third_friday,
)


def _weekdays(start: date, end: date, holidays: set[date]) -> list[date]:
    out = []
    d = start
    while d <= end:
        if d.weekday() < 5 and d not in holidays:
            out.append(d)
        d = date.fromordinal(d.toordinal() + 1)
    return out


_HOLIDAYS = {
    date(2026, 1, 1),
    *[date(2026, 2, d) for d in range(16, 21)],
    date(2026, 4, 6),
    *[date(2026, 5, d) for d in (1, 4, 5)],
    date(2026, 6, 19),
    date(2026, 9, 25),
    *[date(2026, 10, d) for d in range(1, 9)],
}
CAL = TradingCalendar.from_dates(
    _weekdays(date(2026, 1, 1), date(2027, 12, 31), _HOLIDAYS)
)


class TestParseContractCode:
    def test_parses_four_digit_month(self):
        cc = parse_contract_code("CU2706.CN")
        assert cc == ContractCode(variety="CU", year=2027, month=6)

    def test_parses_exchange_suffix(self):
        assert parse_contract_code("CU2706.SHF").variety == "CU"
        assert parse_contract_code("IF2612.CFE").month == 12

    def test_parses_three_digit_czce_code_with_reference_date(self):
        cc = parse_contract_code("AP610.CN", ref_date=date(2026, 10, 15))
        assert (cc.year, cc.month) == (2026, 10)

    def test_three_digit_code_rolls_to_next_decade_when_expired(self):
        cc = parse_contract_code("AP501.CN", ref_date=date(2026, 10, 15))
        assert cc.year == 2035

    def test_rejects_symbol_without_month(self):
        with pytest.raises(ValueError):
            parse_contract_code("CU.CN")

    def test_rejects_invalid_month(self):
        with pytest.raises(ValueError):
            parse_contract_code("CU2713.CN")


class TestCalendarPrimitives:
    def test_next_trading_day_returns_same_day_when_trading(self):
        assert next_trading_day(date(2026, 10, 15), CAL) == date(2026, 10, 15)

    def test_next_trading_day_skips_weekend(self):
        assert next_trading_day(date(2026, 8, 15), CAL) == date(2026, 8, 17)

    def test_third_friday(self):
        assert third_friday(2026, 10) == date(2026, 10, 16)

    def test_nth_trading_day_counts_within_month(self):
        # 2026-10-01..08 是国庆假期，日历里没有；第 1 个交易日 = 10-09
        assert nth_trading_day(2026, 10, 1, CAL) == date(2026, 10, 9)
        assert nth_trading_day(2026, 10, 10, CAL) == date(2026, 10, 22)

    def test_nth_trading_day_falls_back_to_weekdays_beyond_calendar(self):
        # 日历只到 2027-12-31，2028-01 用工作日回退
        assert nth_trading_day(2028, 1, 3, CAL) == date(2028, 1, 5)

    def test_last_trading_day_of_month(self):
        assert last_trading_day_of_month(2026, 10, CAL) == date(2026, 10, 30)

    def test_days_to_month_end(self):
        assert CAL.days_to_month_end(date(2026, 10, 28)) == 2
        assert CAL.days_to_month_end(date(2026, 10, 30)) == 0


class TestEstimateLastTradeDate:
    def test_shfe_uses_fifteenth_and_rolls_weekend(self):
        assert estimate_last_trade_date("CU", 2026, 10, CAL, exchange="SHFE") == date(
            2026, 10, 15
        )
        # 2026-08-15 是周六 → 顺延到 08-17
        assert estimate_last_trade_date("CU", 2026, 8, CAL, exchange="SHFE") == date(
            2026, 8, 17
        )

    def test_dce_czce_gfex_use_tenth_trading_day(self):
        expected = nth_trading_day(2026, 10, 10, CAL)
        for exchange in ("DCE", "CZCE", "GFEX"):
            assert (
                estimate_last_trade_date("M", 2026, 10, CAL, exchange=exchange)
                == expected
            )

    def test_cffex_index_uses_third_friday(self):
        assert estimate_last_trade_date("IF", 2026, 10, CAL, exchange="CFFEX") == date(
            2026, 10, 16
        )

    def test_cffex_treasury_uses_second_friday(self):
        assert estimate_last_trade_date("T", 2026, 10, CAL, exchange="CFFEX") == date(
            2026, 10, 9
        )

    def test_ine_energy_uses_last_trading_day_of_previous_month(self):
        assert estimate_last_trade_date("SC", 2027, 1, CAL, exchange="INE") == date(
            2026, 12, 31
        )

    def test_ine_container_freight_uses_delivery_month(self):
        assert estimate_last_trade_date("EC", 2027, 1, CAL, exchange="INE") == date(
            2027, 1, 29
        )

    def test_unknown_exchange_falls_back_to_shfe_rule(self):
        assert estimate_last_trade_date("XX", 2026, 10, CAL, exchange="") == date(
            2026, 10, 15
        )

    def test_explicit_override_wins(self):
        override = {("CU", 2026, 10): date(2026, 10, 14)}
        got = estimate_last_trade_date(
            "CU", 2026, 10, CAL, exchange="SHFE", overrides=override
        )
        assert got == date(2026, 10, 14)
