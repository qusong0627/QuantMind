"""投研平台 T+1 入场收益口径（2026-11-23 核对）。"""

from __future__ import annotations

from backend.services.api.routers import research_features_service as svc


def _prepare(monkeypatch, *, entry_status: str = "ok", exit_status: str = "ok"):
    dates = ["20260101", "20260102", "20260105", "20260106"]
    monkeypatch.setattr(svc, "_trading_dates_from", lambda dt, n: dates)
    monkeypatch.setattr(
        svc, "_entry_status_map", lambda *a, **k: {"SH600000": entry_status}
    )
    monkeypatch.setattr(
        svc, "_exit_status_map", lambda *a, **k: {"SH600000": exit_status}
    )
    monkeypatch.setattr(
        svc,
        "_prices_on_dt",
        lambda symbols, dt, column="close", view="qdb_daily_forward": (
            {"SH600000": 11.0} if column == "close" else {"SH600000": 10.0}
        ),
    )
    monkeypatch.setattr(
        svc,
        "_closes_on_dt",
        lambda symbols, dt: {"SH600000": 11.0 if dt == 20260102 else 12.0},
    )


def test_entry_open_uses_t1_open_as_base(monkeypatch):
    _prepare(monkeypatch)
    result = {"SH600000": {"values": {"return1d": 99.0, "return3d": 99.0}}}
    svc._fill_forward_returns(
        result, ["SH600000"], frozenset({"return1d", "return3d"}), 20260101, "open"
    )
    values = result["SH600000"]["values"]
    assert values["entryDate"] == "20260102"
    assert values["entryPrice"] == 10.0
    assert values["return1d"] == 10.0
    assert values["return3d"] == 20.0
    assert values["t1BuyReturn"] == 10.0
    assert values["entryStatus"] == "ok"
    assert values["entryBlocked"] is False
    assert values["exitStatus1d"] == "ok"
    assert values["exitStatus3d"] == "ok"


def test_entry_close_uses_t1_close_as_base(monkeypatch):
    _prepare(monkeypatch)
    monkeypatch.setattr(
        svc,
        "_prices_on_dt",
        lambda symbols, dt, column="close", view="qdb_daily_forward": {"SH600000": 10.5},
    )
    result = {"SH600000": {"values": {}}}
    svc._fill_forward_returns(
        result, ["SH600000"], frozenset({"return1d"}), 20260101, "close"
    )
    values = result["SH600000"]["values"]
    assert values["entryPrice"] == 10.5
    assert round(values["return1d"], 4) == round((11.0 / 10.5 - 1) * 100, 4)


def test_blocked_entry_is_flagged_but_return_kept(monkeypatch):
    _prepare(monkeypatch, entry_status="limit_up")
    result = {"SH600000": {"values": {}}}
    svc._fill_forward_returns(
        result, ["SH600000"], frozenset({"return1d"}), 20260101, "open"
    )
    values = result["SH600000"]["values"]
    assert values["entryBlocked"] is True
    assert values["entryStatus"] == "limit_up"
    assert values["return1d"] == 10.0


def test_exit_limit_down_defers_to_next_sellable_day(monkeypatch):
    _prepare(monkeypatch)
    monkeypatch.setattr(
        svc,
        "_exit_status_map",
        lambda symbols, *, exit_dt, prev_dt: {
            s: ("limit_down" if exit_dt == 20260102 else "ok") for s in symbols
        },
    )
    result = {"SH600000": {"values": {}}}
    svc._fill_forward_returns(
        result, ["SH600000"], frozenset({"return1d"}), 20260101, "open"
    )
    values = result["SH600000"]["values"]
    assert values["exitStatus1d"] == "ok"
    assert values["exitDelay1d"] == 1
    assert values["exitDate1d"] == "20260105"
    # 20260102 跌停卖不出 → 顺延到 20260105 收盘（12.0），按实际卖出价算
    assert values["return1d"] == 20.0


def test_exit_limit_up_is_sellable_and_marked(monkeypatch):
    _prepare(monkeypatch, exit_status="limit_up")
    result = {"SH600000": {"values": {}}}
    svc._fill_forward_returns(
        result, ["SH600000"], frozenset({"return1d"}), 20260101, "open"
    )
    values = result["SH600000"]["values"]
    assert values["exitStatus1d"] == "limit_up"
    assert values["exitDelay1d"] == 0
    assert values["return1d"] == 10.0


def test_exit_never_sellable_is_unresolved_without_return(monkeypatch):
    _prepare(monkeypatch, exit_status="limit_down")
    result = {"SH600000": {"values": {"return1d": 99.0}}}
    svc._fill_forward_returns(
        result, ["SH600000"], frozenset({"return1d"}), 20260101, "open"
    )
    values = result["SH600000"]["values"]
    assert values["exitStatus1d"] == "unresolved"
    assert "return1d" not in values


def test_suspended_entry_clears_returns(monkeypatch):
    _prepare(monkeypatch)
    monkeypatch.setattr(
        svc, "_entry_status_map", lambda *a, **k: {"SH600000": "suspended"}
    )
    monkeypatch.setattr(
        svc,
        "_prices_on_dt",
        lambda symbols, dt, column="close", view="qdb_daily_forward": {},
    )
    result = {"SH600000": {"values": {"return1d": 99.0}}}
    svc._fill_forward_returns(
        result, ["SH600000"], frozenset({"return1d"}), 20260101, "open"
    )
    values = result["SH600000"]["values"]
    assert "return1d" not in values
    assert values["entryStatus"] == "suspended"
