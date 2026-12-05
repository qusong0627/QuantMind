"""news_feature_build 的纯 helper 口径（不连库、不连日历）。"""

from __future__ import annotations

from datetime import date, datetime, timezone

from backend.scripts.news_feature_build import _parse_day, _window_utc


def test_parse_day_accepts_compact_and_dashed():
    assert _parse_day("20261205") == date(2026, 12, 5)
    assert _parse_day("2026-12-05") == date(2026, 12, 5)
    assert _parse_day(None) is None


def test_window_utc_pads_both_ends_in_market_timezone():
    start, end = _window_utc("CN", [date(2026, 12, 4)])

    # 目标日 -10 天 = 11-24 00:00 上海 = 11-23 16:00 UTC
    assert start == datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc)
    # 目标日 +2 天 = 12-06 23:59:59 上海 = 12-06 15:59:59 UTC
    assert end == datetime(2026, 12, 6, 15, 59, 59, tzinfo=timezone.utc)
