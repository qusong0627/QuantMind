"""盘前 TDX 终端提醒：档位命中与 health 判定（纯函数）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from backend.services.live_trading.services.tdx_preopen_watch import (
    health_verdict,
    slot_due,
)

TZ = timezone(timedelta(hours=8))


def _dt(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, 7, hour, minute, second, tzinfo=TZ)


def test_slot_due_hits_three_preopen_windows_only():
    assert slot_due(_dt(8, 50, 0)) == "08:50"
    assert slot_due(_dt(8, 51, 29)) == "08:50"
    assert slot_due(_dt(9, 5, 10)) == "09:05"
    assert slot_due(_dt(9, 20, 59)) == "09:20"
    assert slot_due(_dt(9, 21, 30)) is None
    assert slot_due(_dt(9, 26, 0)) is None
    assert slot_due(_dt(8, 49, 59)) is None


def test_health_verdict_fail_closed():
    assert health_verdict({"tdx_connected": True}) == "ok"
    assert health_verdict({"tdx_connected": False}) == "down"
    assert health_verdict({"tdx_connected": None}) == "unknown"
    assert health_verdict({}) == "unknown"
    assert health_verdict(None) == "unknown"
