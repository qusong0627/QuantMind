from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from backend.shared.trading_calendar import next_exchange_trading_day


def test_next_exchange_trading_day_crosses_2026_to_2027_with_new_year_closure():
    assert next_exchange_trading_day("XSHG", date(2026, 12, 31)) == date(2027, 1, 4)


def test_next_exchange_trading_day_skips_2027_spring_festival_closure():
    assert next_exchange_trading_day("XSHG", date(2027, 2, 4)) == date(2027, 2, 15)


def test_script_runner_resolve_prediction_trade_date_year_boundary():
    pytest.importorskip("exchange_calendars")
    from backend.services.engine.inference.script_runner import InferenceScriptRunner

    assert InferenceScriptRunner._resolve_prediction_trade_date("2026-12-31", "A") == "2027-01-04"
    assert InferenceScriptRunner._resolve_prediction_trade_date("2026-12-31", "CN") == "2027-01-04"
    assert InferenceScriptRunner._resolve_prediction_trade_date("2026-12-31", "CRYPTO") == "2027-01-01"


def test_model_training_next_trade_date_str_year_boundary():
    pytest.importorskip("exchange_calendars")
    from backend.services.api.routers.model_training import _next_trade_date_str

    assert _next_trade_date_str("2026-12-31") == "2027-01-04"


def test_persistence_compute_next_run_at_year_boundary():
    pytest.importorskip("exchange_calendars")
    from backend.services.engine.services.model_inference_persistence import (
        ModelInferencePersistence,
    )

    ref = datetime(2026, 12, 31, 18, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    nxt = ModelInferencePersistence._compute_next_run_at("09:00", reference=ref)
    assert nxt.date() == date(2027, 1, 4)
    assert nxt.hour == 9 and nxt.minute == 0
