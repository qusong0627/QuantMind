from datetime import date, datetime
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from backend.services.live_trading.services import (
    manual_execution_service as mes_module,
)
from backend.services.simulation import engine as engine_module
from backend.services.simulation.services import (
    simulation_hosted_scheduler as scheduler,
)
from backend.services.simulation.services.signal_loader import SignalLoader
from backend.services.simulation.services.simulation_hosted_scheduler import (
    _next_scheduled_trigger,
    _normalize_live_trade_config,
    _should_trigger,
    hosted_cycle_ready,
)
from backend.shared import trading_calendar


def test_same_sell_buy_time_triggers_all_phase():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "interval",
            "rebalance_days": 1,
            "enabled_sessions": ["PM"],
            "sell_time": "14:50",
            "buy_time": "14:50",
        }
    )

    decision = _should_trigger(
        now=datetime(2026, 6, 2, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=None,
    )

    assert decision.should_trigger is True
    assert decision.phase == "ALL"
    assert decision.trade_date == "2026-06-02"


def test_same_sell_buy_time_only_triggers_on_configured_minute():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "interval",
            "rebalance_days": 1,
            "enabled_sessions": ["AM"],
            "sell_time": "09:30",
            "buy_time": "09:30",
        }
    )

    decision = _should_trigger(
        now=datetime(2026, 6, 2, 10, 40, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=None,
    )

    assert decision.should_trigger is False
    assert decision.reason == "before_window"


def test_pm_config_does_not_trigger_at_am_open():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "interval",
            "rebalance_days": 1,
            "enabled_sessions": ["PM"],
            "sell_time": "14:45",
            "buy_time": "14:50",
        }
    )

    decision = _should_trigger(
        now=datetime(2026, 6, 2, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=None,
    )

    assert decision.should_trigger is False
    assert decision.reason == "outside_session"


def test_interval_schedule_uses_strategy_start_anchor():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "interval",
            "rebalance_days": 3,
            "enabled_sessions": ["PM"],
            "sell_time": "14:45",
            "buy_time": "14:50",
        }
    )

    decision = _should_trigger(
        now=datetime(2026, 6, 3, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=datetime(2026, 6, 2, tzinfo=ZoneInfo("Asia/Shanghai")).date(),
    )

    assert decision.should_trigger is False
    assert decision.reason == "interval_skip"


def test_weekly_schedule_respects_configured_weekday():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "weekly",
            "trade_weekdays": ["TUE"],
            "enabled_sessions": ["PM"],
            "sell_time": "14:45",
            "buy_time": "14:50",
        }
    )

    decision = _should_trigger(
        now=datetime(2026, 6, 2, 14, 45, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=None,
    )

    assert decision.should_trigger is True
    assert decision.phase == "SELL"


def test_scheduler_skips_non_trading_day():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "interval",
            "rebalance_days": 1,
            "enabled_sessions": ["PM"],
            "sell_time": "14:45",
            "buy_time": "14:50",
        }
    )

    decision = _should_trigger(
        now=datetime(2026, 6, 6, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=None,
    )

    assert decision.should_trigger is False
    assert decision.reason == "non_trading_day"


def test_am_same_time_interval_follows_configured_trade_days():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "interval",
            "rebalance_days": 3,
            "enabled_sessions": ["AM"],
            "sell_time": "09:30",
            "buy_time": "09:30",
            "sell_first": True,
            "order_type": "MARKET",
            "max_price_deviation": 0.02,
            "max_orders_per_cycle": 20,
        }
    )
    started_day = datetime(2026, 6, 3, tzinfo=ZoneInfo("Asia/Shanghai")).date()

    first_day = _should_trigger(
        now=datetime(2026, 6, 3, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=started_day,
    )
    skipped_day = _should_trigger(
        now=datetime(2026, 6, 4, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=started_day,
    )
    third_trade_day = _should_trigger(
        now=datetime(2026, 6, 8, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=started_day,
    )

    assert first_day.should_trigger is True
    assert first_day.phase == "ALL"
    assert skipped_day.should_trigger is False
    assert skipped_day.reason == "interval_skip"
    assert third_trade_day.should_trigger is True
    assert third_trade_day.phase == "ALL"


def test_next_scheduled_trigger_skips_missed_window_and_returns_next_interval_day():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "interval",
            "rebalance_days": 3,
            "enabled_sessions": ["AM"],
            "sell_time": "09:30",
            "buy_time": "09:30",
        }
    )

    next_trigger = _next_scheduled_trigger(
        now=datetime(2026, 6, 3, 13, 9, 46, tzinfo=ZoneInfo("Asia/Shanghai")),
        live_trade_config=cfg,
        started_day=datetime(2026, 6, 3, tzinfo=ZoneInfo("Asia/Shanghai")).date(),
    )

    assert next_trigger is not None
    assert next_trigger.phase == "ALL"
    assert next_trigger.trade_date == "2026-06-08"
    assert next_trigger.target_at.isoformat() == "2026-06-08T09:30:00+08:00"
    assert next_trigger.window_end_at.isoformat() == "2026-06-08T09:31:30+08:00"


@pytest.mark.asyncio
async def test_new_year_closure_keeps_three_session_rebalance_on_january_4(monkeypatch):
    class CalendarThrough2026:
        def is_session(self, day):
            if day.year > 2026:
                raise ValueError("Date is outside calendar coverage")
            return day.weekday() < 5

    monkeypatch.setattr(
        trading_calendar, "_get_xcal_calendar", lambda market: CalendarThrough2026()
    )
    monkeypatch.setattr(
        trading_calendar,
        "_exchange_sessions",
        trading_calendar._exchange_sessions.__wrapped__,
    )
    service = trading_calendar.TradingCalendarService()
    monkeypatch.setattr(service, "_find_db_override", AsyncMock(return_value=None))
    scope = {"market": "SSE", "tenant_id": "default", "user_id": "*"}
    holiday = date(2027, 1, 1)
    last_session = date(2026, 12, 31)
    next_session = date(2027, 1, 4)

    assert not await service.is_trading_day(trade_date=holiday, **scope)
    assert (
        await service.next_trading_day(trade_date=last_session, **scope) == next_session
    )
    assert await service.prev_trading_day(trade_date=next_session, **scope) == last_session

    config = _normalize_live_trade_config(
        {"rebalance_days": 3, "sell_time": "14:50", "buy_time": "14:50"}
    )
    zone = ZoneInfo("Asia/Shanghai")
    started_day = date(2026, 12, 29)
    prediction = _next_scheduled_trigger(
        now=datetime(2026, 12, 29, 15, tzinfo=zone),
        live_trade_config=config,
        started_day=started_day,
    )
    assert prediction is not None
    assert prediction.trade_date == "2027-01-04"
    assert prediction.target_at == datetime(2027, 1, 4, 14, 50, tzinfo=zone)

    closed = _should_trigger(
        now=datetime(2027, 1, 1, 14, 50, tzinfo=zone),
        live_trade_config=config,
        started_day=started_day,
    )
    assert not closed.should_trigger
    assert closed.reason == "non_trading_day"
    assert _should_trigger(
        now=prediction.target_at, live_trade_config=config, started_day=started_day
    ).should_trigger


def test_hosted_cycle_ready_skips_sell_only_window():
    assert hosted_cycle_ready("SELL") is False
    assert hosted_cycle_ready("BUY") is True
    assert hosted_cycle_ready("ALL") is True


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeDB:
    """最小 AsyncSession 替身：只记录 SQL 与参数，供批次解析断言使用。

    ``row`` 为 dict 时按 SQL 片段匹配返回不同结果，用于验证「默认模型批次
    优先、缺失时退化」的两段查询顺序。
    """

    def __init__(self, row):
        self.row = row
        self.sql = ""
        self.params = None
        self.sqls: list[str] = []

    async def execute(self, query, params=None):
        sql = str(query)
        self.sql = sql
        self.sqls.append(sql)
        self.params = params
        if isinstance(self.row, dict):
            for marker, value in self.row.items():
                if marker in sql:
                    return _FakeResult(value)
            return _FakeResult(None)
        return _FakeResult(self.row)


@pytest.mark.asyncio
async def test_resolve_effective_batch_only_picks_effective_trade_date():
    """trade_date 是生效日(T+1)：不得取到未来批次。"""
    db = _FakeDB(("run_effective",))

    got = await SignalLoader()._resolve_effective_batch(db, "default", "10000001")

    assert got == "run_effective"
    assert "trade_date <= :today" in db.sql
    assert db.params["today"] == datetime.now(ZoneInfo("Asia/Shanghai")).date()


@pytest.mark.asyncio
async def test_resolve_effective_batch_returns_none_when_all_batches_future():
    db = _FakeDB(None)

    assert await SignalLoader()._resolve_effective_batch(db, "default", "1") is None


@pytest.mark.asyncio
async def test_resolve_effective_batch_prefers_default_model_batch():
    """同一生效日多模型并存时，必须取默认模型的批次而非最近写入的那批。"""
    db = _FakeDB(
        {
            "qm_model_inference_runs": ("run_default_model",),
            "GROUP BY run_id": ("run_written_last",),
        }
    )

    got = await SignalLoader()._resolve_effective_batch(db, "default", "1")

    assert got == "run_default_model"
    assert len(db.sqls) == 1  # 首次查询即命中，不再退化


@pytest.mark.asyncio
async def test_resolve_effective_batch_falls_back_without_default_model_batch():
    db = _FakeDB(
        {
            "qm_model_inference_runs": None,
            "GROUP BY run_id": ("run_written_last",),
        }
    )

    got = await SignalLoader()._resolve_effective_batch(db, "default", "1")

    assert got == "run_written_last"
    assert len(db.sqls) == 2


@pytest.mark.asyncio
async def test_hosted_gate_rejects_unavailable_batch(monkeypatch):
    async def _unavailable(*, tenant_id, user_id):
        return {
            "available": False,
            "reason_code": "window_expired",
            "message": "结果已超过可执行窗口",
        }

    monkeypatch.setattr(
        mes_module.manual_execution_service,
        "get_default_model_hosted_status",
        _unavailable,
    )

    run_id, err = await scheduler._resolve_hosted_signal_run_id("default", "1")

    assert run_id is None
    assert err is not None and "window_expired" in err


@pytest.mark.asyncio
async def test_hosted_gate_binds_default_model_batch(monkeypatch):
    async def _ready(*, tenant_id, user_id):
        return {"available": True, "latest_run_id": "run_default_model_1"}

    monkeypatch.setattr(
        mes_module.manual_execution_service,
        "get_default_model_hosted_status",
        _ready,
    )

    assert await scheduler._resolve_hosted_signal_run_id("default", "1") == (
        "run_default_model_1",
        None,
    )


@pytest.mark.asyncio
async def test_run_cycle_skips_without_placing_orders_when_batch_missing(monkeypatch):
    """无可用批次时必须跳过，绝不能退回「取最新交易日全部信号」。"""

    async def _unavailable(*, tenant_id, user_id):
        return {
            "available": False,
            "reason_code": "missing_default_model",
            "message": "未找到默认模型",
        }

    monkeypatch.setattr(
        mes_module.manual_execution_service,
        "get_default_model_hosted_status",
        _unavailable,
    )

    calls: dict[str, Any] = {}

    class _ExplodingEngine:
        async def run_cycle(self, **kwargs):
            calls["kwargs"] = kwargs
            raise AssertionError("无可用批次时不得下单")

    monkeypatch.setattr(engine_module, "simulation_engine", _ExplodingEngine())

    result = await scheduler.run_simulation_cycle_for_active(
        tenant_id="default",
        user_id="10000001",
        strategy_id="12",
    )

    assert result["status"] == "skipped"
    assert "missing_default_model" in str(result["error"])
    assert "kwargs" not in calls


@pytest.mark.asyncio
async def test_run_cycle_passes_signal_run_id_to_engine(monkeypatch):
    async def _ready(*, tenant_id, user_id):
        return {"available": True, "latest_run_id": "run_bound_1"}

    monkeypatch.setattr(
        mes_module.manual_execution_service,
        "get_default_model_hosted_status",
        _ready,
    )

    calls: dict[str, Any] = {}

    class _FakeReport:
        run_id = "task_1"
        error = None
        signal_count = 3
        order_count = 1
        filled_count = 1

    class _FakeEngine:
        async def run_cycle(self, **kwargs):
            calls["kwargs"] = kwargs
            return _FakeReport()

    monkeypatch.setattr(engine_module, "simulation_engine", _FakeEngine())

    synced: list[dict[str, Any]] = []

    async def _capture(**kwargs):
        synced.append(kwargs)

    monkeypatch.setattr(scheduler, "_sync_hosted_sim_task", _capture)

    result = await scheduler.run_simulation_cycle_for_active(
        tenant_id="default",
        user_id="10000001",
        strategy_id="12",
        run_id="task_1",
    )

    assert result["status"] == "succeeded"
    assert calls["kwargs"]["signal_run_id"] == "run_bound_1"
    # 托管模拟任务必须登记进实盘日志链路：开始（result=None）+ 结束各一次
    assert [c["task_id"] for c in synced] == ["task_1", "task_1"]
    assert synced[0].get("result") is None
    assert synced[1]["result"]["status"] == "succeeded"


def test_should_catchup_after_missed_window():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "interval",
            "rebalance_days": 1,
            "enabled_sessions": ["PM"],
            "sell_time": "14:45",
            "buy_time": "14:50",
            "trigger_window_seconds": 90,
        }
    )
    tz = ZoneInfo("Asia/Shanghai")
    # 策略前一日已启动，今日 14:50 窗口已过，18:00 重启 → 应以开盘价补跑 BUY 相位
    decision = scheduler._should_catchup(
        now=datetime(2026, 6, 2, 18, 0, tzinfo=tz),
        live_trade_config=cfg,
        started_at=datetime(2026, 6, 1, 10, 0, tzinfo=tz),
    )
    assert decision is not None
    assert decision.should_trigger is True
    assert decision.phase == "BUY"
    assert decision.trade_date == "2026-06-02"
    assert decision.reason == "catchup_missed_window"


def test_should_catchup_guards():
    cfg = _normalize_live_trade_config(
        {
            "schedule_type": "interval",
            "rebalance_days": 1,
            "enabled_sessions": ["PM"],
            "sell_time": "14:45",
            "buy_time": "14:50",
            "trigger_window_seconds": 90,
        }
    )
    tz = ZoneInfo("Asia/Shanghai")
    started_before = datetime(2026, 6, 1, 10, 0, tzinfo=tz)

    # 窗口尚未结束（14:50:30）→ 不补跑（正常实时窗口负责）
    assert (
        scheduler._should_catchup(
            now=datetime(2026, 6, 2, 14, 50, 30, tzinfo=tz),
            live_trade_config=cfg,
            started_at=started_before,
        )
        is None
    )
    # 策略在目标时刻之后才新建 → 不补跑
    assert (
        scheduler._should_catchup(
            now=datetime(2026, 6, 2, 18, 0, tzinfo=tz),
            live_trade_config=cfg,
            started_at=datetime(2026, 6, 2, 15, 30, tzinfo=tz),
        )
        is None
    )
    # 非交易日（周六）→ 不补跑
    assert (
        scheduler._should_catchup(
            now=datetime(2026, 6, 6, 18, 0, tzinfo=tz),
            live_trade_config=cfg,
            started_at=started_before,
        )
        is None
    )
    # 显式关闭 catchup_on_restart → 不补跑
    assert (
        scheduler._should_catchup(
            now=datetime(2026, 6, 2, 18, 0, tzinfo=tz),
            live_trade_config={**cfg, "catchup_on_restart": False},
            started_at=started_before,
        )
        is None
    )


def test_quotes_and_ticks_from_bars_open_mode():
    from types import SimpleNamespace

    bars = {
        "600036.SH": SimpleNamespace(
            open=35.0,
            close=36.5,
            limit_up=35.0,  # 一字涨停开盘
            limit_down=28.0,
            pre_close=31.82,
            suspended=False,
        ),
        "000001.SZ": SimpleNamespace(
            open=0.0,
            close=12.0,
            limit_up=13.2,
            limit_down=10.8,
            pre_close=12.0,
            suspended=True,
        ),
    }
    quotes = engine_module.SimulationEngine._quotes_from_bars(bars, price_mode="open")
    ticks = engine_module.SimulationEngine._ticks_from_bars(bars, price_mode="open")

    assert quotes["600036.SH"].current_price == 35.0
    assert quotes["600036.SH"].is_limit_up is True
    assert "000001.SZ" not in quotes
    assert ticks["600036.SH"]["price"] == 35.0
    assert ticks["600036.SH"]["price_source"] == "local_daily_open"
    assert "000001.SZ" not in ticks


def test_catchup_open_bar_unavailable_maps_to_skipped():
    from types import SimpleNamespace

    res = scheduler.report_to_hosted_result(
        SimpleNamespace(
            run_id="t1",
            error="catchup_open_bar_unavailable",
            signal_count=0,
            order_count=0,
            filled_count=0,
            rejected_count=0,
        )
    )
    assert res["status"] == "skipped"
    assert res["error"] == "catchup_open_bar_unavailable"


@pytest.mark.asyncio
async def test_run_cycle_for_active_passes_open_price_mode(monkeypatch):
    async def _ready(*, tenant_id, user_id):
        return {"available": True, "latest_run_id": "run_open_1"}

    monkeypatch.setattr(
        mes_module.manual_execution_service,
        "get_default_model_hosted_status",
        _ready,
    )
    calls: dict[str, Any] = {}

    class _FakeReport:
        run_id = "task_open"
        error = None
        signal_count = 2
        order_count = 1
        filled_count = 1
        rejected_count = 0

    class _FakeEngine:
        async def run_cycle(self, **kwargs):
            calls["kwargs"] = kwargs
            return _FakeReport()

    monkeypatch.setattr(engine_module, "simulation_engine", _FakeEngine())
    monkeypatch.setattr(scheduler, "_sync_hosted_sim_task", AsyncMock())

    result = await scheduler.run_simulation_cycle_for_active(
        tenant_id="default",
        user_id="10000001",
        strategy_id="12",
        run_id="task_open",
        price_mode="open",
        catchup_trade_date=date(2026, 6, 2),
    )

    assert result["status"] == "succeeded"
    assert calls["kwargs"]["allow_stale_quotes"] is True
    assert calls["kwargs"]["price_mode"] == "open"
    assert calls["kwargs"]["quote_trade_date"] == date(2026, 6, 2)
