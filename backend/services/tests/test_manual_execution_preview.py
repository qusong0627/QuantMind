from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from backend.services.live_trading.services.manual_execution_service import (
    ManualExecutionService,
    PreparedManualExecution,
    _build_execution_plan_from_signals,
    _build_preview_hash,
    _manual_task_account_poll_interval_seconds,
    _manual_task_buy_cancel_timeout_seconds,
    _manual_task_wait_next_account_timeout_seconds,
    _normalize_strategy_params,
    _parse_iso_datetime,
    _rebuild_buy_orders_with_budget,
    _resolve_board_lot_size,
    _shift_trading_sessions,
    _should_request_cancel_for_buy_status,
)
from backend.services.live_trading.services.manual_execution_persistence import manual_execution_persistence


def _topk_rotation_case():
    # 45 只持仓中只有 6 只仍在 Top 50，其余 39 只跌出。
    positions = [
        {
            "symbol": f"{600000 + i}.SH",
            "volume": 1000,
            "available_volume": 1000,
            "last_price": 10.0,
            "market_value": 10_000.0,
        }
        for i in range(45)
    ]
    target_symbols = [p["symbol"] for p in positions[:6]] + [
        f"{601000 + i}.SH" for i in range(44)
    ]
    signal_rows = [
        {"symbol": symbol, "fusion_score": 1 - i / 100, "expected_price": 10.0}
        for i, symbol in enumerate(target_symbols)
    ] + [
        {"symbol": p["symbol"], "fusion_score": -i, "expected_price": 10.0}
        for i, p in enumerate(positions[6:])
    ]
    return signal_rows, {"available_cash": 119_057.68, "positions": positions}


@pytest.mark.parametrize("explicit_buys", [False, True])
def test_manual_topk_reads_code_dropout_and_limits_rotation(explicit_buys):
    rows, account = _topk_rotation_case()
    if explicit_buys:
        for row in rows[:50]:
            row["signal_side"] = "BUY"
    strategy = {
        "parameters": {"strategy_type": "standard_topk", "topk": 50},
        "code": "STRATEGY_CONFIG = {'class': 'RedisTopkStrategy', "
        "'kwargs': {'signal': '<PRED>', 'topk': 50, 'n_drop': 10}}",
    }
    params = _normalize_strategy_params(strategy)
    plan = _build_execution_plan_from_signals(
        signal_rows=rows, strategy_params=params, account_snapshot=account
    )
    assert params["n_drop"] == 10
    assert "n_drop" not in strategy["parameters"]
    assert plan["summary"]["n_drop"] == 10
    assert len(plan["sell_orders"]) == 10
    # 持仓 45 / topk 50（缺口 5）+ 本轮卖出 10 = 15 只买入
    assert len(plan["buy_orders"]) == 15
    # 卖出分数最低的 10 只，保留其余 35 只。
    assert {order["symbol"] for order in plan["sell_orders"]} == {
        p["symbol"] for p in account["positions"][-10:]
    }


@pytest.mark.parametrize("n_drop", [0, 4])
def test_manual_topk_saved_dropout_overrides_code(n_drop):
    params = _normalize_strategy_params(
        {
            "parameters": {
                "strategy_type": "standard_topk",
                "topk": 50,
                "n_drop": n_drop,
            },
            "code": "STRATEGY_CONFIG: dict = {'kwargs': {'topk': 50, 'n_drop': 10}}",
        }
    )
    assert params["n_drop"] == n_drop


def test_manual_topk_resolves_ratio_before_explicit_count():
    rows, account = _topk_rotation_case()
    plan = _build_execution_plan_from_signals(
        signal_rows=rows,
        strategy_params={
            "strategy_type": "standard_topk",
            "topk": 50,
            "n_drop": 30,
            "n_drop_ratio": 0.2,
        },
        account_snapshot=account,
    )
    assert plan["summary"]["n_drop"] == 10
    assert len(plan["sell_orders"]) == 10
    assert len(plan["buy_orders"]) == 15


@pytest.mark.parametrize("explicit", [False, True])
def test_zero_dropout_keeps_topk_and_reserves_locked_slot(explicit):
    rows, account = _topk_rotation_case()
    account["positions"][-1]["available_volume"] = 0
    if explicit:
        for row in rows[:50]:
            row["signal_side"] = "BUY"
    plan = _build_execution_plan_from_signals(
        signal_rows=rows,
        strategy_params={
            "strategy_type": "dynamic_position_topk",
            "topk": 50,
            "n_drop": 0,
            "n_drop_ratio": 0.2,
        },
        account_snapshot=account,
    )
    assert plan["summary"]["n_drop"] == 0
    assert {o["symbol"] for o in plan["sell_orders"]} == {
        pos["symbol"] for pos in account["positions"][6:-1]
    }
    assert {o["symbol"] for o in plan["buy_orders"]} == {
        row["symbol"] for row in rows[6:49]
    }


def test_manual_topk_limits_explicit_sell_signals():
    rows, account = _topk_rotation_case()
    for row in rows[:50]:
        row["signal_side"] = "BUY"
    for row in rows[50:]:
        row["signal_side"] = "SELL"
    plan = _build_execution_plan_from_signals(
        signal_rows=rows,
        strategy_params={"strategy_type": "standard_topk", "topk": 50, "n_drop": 10},
        account_snapshot=account,
    )
    assert len(plan["sell_orders"]) == 10
    assert len(plan["buy_orders"]) == 15


def test_manual_topk_does_not_buy_when_dropout_sells_are_unavailable():
    rows, account = _topk_rotation_case()
    for position in account["positions"]:
        position["available_volume"] = 0
    plan = _build_execution_plan_from_signals(
        signal_rows=rows,
        strategy_params={"strategy_type": "standard_topk", "topk": 50, "n_drop": 10},
        account_snapshot=account,
    )
    assert plan["sell_orders"] == []
    # 持仓 45 / topk 50，T+1 锁定的 10 只不可卖，但允许补足真实缺口 5 只。
    assert len(plan["buy_orders"]) == 5
    assert len(plan["skipped_items"]) == 10


def test_manual_topk_does_not_overbuy_when_full_and_sells_locked():
    rows, account = _topk_rotation_case()
    # 补齐到满仓 50/50 且全部 T+1 锁定 -> 不可超买
    extra_positions = [
        {
            "symbol": f"{600100 + i}.SH",
            "volume": 1000,
            "available_volume": 0,
            "last_price": 10.0,
            "market_value": 10_000.0,
        }
        for i in range(5)
    ]
    for position in account["positions"]:
        position["available_volume"] = 0
    account["positions"].extend(extra_positions)
    plan = _build_execution_plan_from_signals(
        signal_rows=rows,
        strategy_params={"strategy_type": "standard_topk", "topk": 50, "n_drop": 10},
        account_snapshot=account,
    )
    assert plan["sell_orders"] == []
    assert plan["buy_orders"] == []
    assert len(plan["skipped_items"]) == 10


def test_manual_topk_refills_risk_exit_gap_plus_rotation():
    # topk=10, n_drop=2；被风控卖出 4 只后仅剩 6 只持仓，本轮卖出 2 只 -> 买入 6 只（4 补位 + 2 轮换）
    positions = [
        {
            "symbol": f"{600000 + i}.SH",
            "volume": 1000,
            "available_volume": 1000,
            "last_price": 10.0,
            "market_value": 10_000.0,
        }
        for i in range(6)
    ]
    signal_rows = [
        {"symbol": f"{600000 + i}.SH", "fusion_score": 1.0 - i / 100, "expected_price": 10.0}
        for i in range(4)
    ] + [
        {"symbol": f"{601000 + i}.SH", "fusion_score": 0.9 - i / 100, "expected_price": 10.0}
        for i in range(6)
    ] + [
        {"symbol": f"{600000 + i}.SH", "fusion_score": -1.0 - i, "expected_price": 10.0}
        for i in range(4, 6)
    ]
    plan = _build_execution_plan_from_signals(
        signal_rows=signal_rows,
        strategy_params={"strategy_type": "standard_topk", "topk": 10, "n_drop": 2},
        account_snapshot={"available_cash": 100_000.0, "positions": positions},
    )
    assert len(plan["sell_orders"]) == 2
    assert len(plan["buy_orders"]) == 6


def test_manual_topk_initial_purchase_is_not_limited_to_dropout_count():
    rows, _ = _topk_rotation_case()
    plan = _build_execution_plan_from_signals(
        signal_rows=rows,
        strategy_params={"strategy_type": "standard_topk", "topk": 50, "n_drop": 10},
        account_snapshot={"available_cash": 1_000_000.0, "positions": []},
    )
    assert plan["sell_orders"] == []
    assert len(plan["buy_orders"]) == 50


def test_manual_topk_refills_gap_when_existing_topk_holdings_are_unchanged():
    rows, account = _topk_rotation_case()
    account["positions"] = account["positions"][:6]
    plan = _build_execution_plan_from_signals(
        signal_rows=rows,
        strategy_params={"strategy_type": "standard_topk", "topk": 50, "n_drop": 10},
        account_snapshot=account,
    )
    assert plan["sell_orders"] == []
    # 缺口 44 只，全部来自 Top50 非持仓标的（且受现金预算约束，<= 44 只）
    assert len(plan["buy_orders"]) == 44


def test_manual_strategy_config_is_parsed_without_executing_code():
    params = _normalize_strategy_params(
        {
            "parameters": {"topk": 50},
            "code": "raise RuntimeError('must not execute')\n"
            "STRATEGY_CONFIG = {'kwargs': {'n_drop': 10}}",
        }
    )
    assert params == {"topk": 50, "n_drop": 10}


@pytest.mark.asyncio
async def test_manual_preview_uses_code_limit_and_rejects_previous_uncapped_hash():
    rows, account = _topk_rotation_case()
    strategy = {
        "parameters": {"strategy_type": "standard_topk", "topk": 50},
        "code": "STRATEGY_CONFIG = {'kwargs': {'topk': 50, 'n_drop': 10}}",
    }
    service = ManualExecutionService()
    service.prepare_manual_execution = AsyncMock(
        return_value=PreparedManualExecution(
            task_id="",
            tenant_id="default",
            user_id="10000001",
            strategy_id="12",
            strategy_name="默认 Top-K 选股策略",
            run_id="run-topk",
            model_id="model-topk",
            prediction_trade_date=date(2026, 10, 16),
            trading_mode="SIMULATION",
            request_payload={},
            run={},
            strategy=strategy,
        )
    )
    service._load_simulation_account_snapshot = AsyncMock(return_value=account)
    service._load_signal_rows = AsyncMock(return_value=rows)
    service._persist_task = AsyncMock()
    args = {
        "tenant_id": "default",
        "user_id": "10000001",
        "model_id": "model-topk",
        "run_id": "run-topk",
        "strategy_id": "12",
        "trading_mode": "SIMULATION",
    }
    preview = await service.build_execution_preview(**args)
    assert preview["strategy_context"]["strategy_params"]["n_drop"] == 10
    assert len(preview["sell_orders"]) == 10
    assert len(preview["buy_orders"]) == 15

    # 模拟修复前仅使用 parameters 生成的 39 卖 / 44 买预案。
    old_plan = _build_execution_plan_from_signals(
        signal_rows=rows,
        strategy_params=strategy["parameters"],
        account_snapshot=account,
    )
    assert len(old_plan["sell_orders"]) == 39
    assert len(old_plan["buy_orders"]) == 44
    old_context = {
        **preview["strategy_context"],
        "strategy_params": strategy["parameters"],
    }
    old_hash = _build_preview_hash({**old_plan, "strategy_context": old_context})
    with pytest.raises(HTTPException) as exc_info:
        await service.submit_execution_plan(**args, preview_hash=old_hash)
    assert exc_info.value.status_code == 409
    service._persist_task.assert_not_awaited()


def test_build_execution_plan_from_signals_generates_sell_and_buy_orders():
    account_snapshot = {
        "available_cash": 50_000.0,
        "positions": [
            {"symbol": "600001.SH", "available_volume": 500, "volume": 500, "last_price": 10.0, "market_value": 5_000.0},
            {"symbol": "600002.SH", "available_volume": 400, "volume": 400, "last_price": 8.0, "market_value": 3_200.0},
        ],
    }
    signal_rows = [
        {"symbol": "600010.SH", "fusion_score": 0.98, "signal_side": None, "expected_price": 12.5},
        {"symbol": "600011.SH", "fusion_score": 0.95, "signal_side": None, "expected_price": 10.0},
        {"symbol": "600012.SH", "fusion_score": 0.90, "signal_side": None, "expected_price": 8.0},
    ]
    plan = _build_execution_plan_from_signals(
        signal_rows=signal_rows,
        strategy_params={"strategy_type": "TopkDropout", "topk": 2, "n_drop": 1},
        account_snapshot=account_snapshot,
    )

    assert plan["summary"]["sell_order_count"] == 1
    assert plan["summary"]["buy_order_count"] == 1
    assert plan["sell_orders"][0]["symbol"] == "600001.SH"
    assert plan["sell_orders"][0]["quantity"] == 500
    assert plan["buy_orders"][0]["symbol"] == "600010.SH"
    assert plan["buy_orders"][0]["quantity"] % 100 == 0
    assert plan["summary"]["estimated_remaining_cash"] >= 0


def test_build_execution_plan_from_signals_marks_unexecutable_items_as_skipped():
    account_snapshot = {"available_cash": 20_000.0, "positions": []}
    signal_rows = [
        {"symbol": "600100.SH", "fusion_score": 0.90, "signal_side": "sell", "expected_price": 12.0},
        {"symbol": "600101.SH", "fusion_score": 0.88, "signal_side": "buy", "expected_price": 0.0},
    ]

    plan = _build_execution_plan_from_signals(
        signal_rows=signal_rows,
        strategy_params={"strategy_type": "alpha_cross_section", "topk": 2},
        account_snapshot=account_snapshot,
    )

    assert plan["sell_orders"] == []
    assert {item["symbol"] for item in plan["skipped_items"]} >= {"600100.SH"}


def test_build_execution_plan_applies_fundamental_constraints_and_keeps_explicit_sell(monkeypatch):
    account_snapshot = {
        "available_cash": 20_000.0,
        "positions": [
            {
                "symbol": "600300.SH",
                "available_volume": 300,
                "volume": 300,
                "last_price": 10.0,
                "market_value": 3_000.0,
            }
        ],
    }
    signal_rows = [
        {"symbol": "600001.SH", "fusion_score": 0.92, "signal_side": "buy", "expected_price": 10.0},
        {"symbol": "600002.SH", "fusion_score": 0.90, "signal_side": "buy", "expected_price": 10.0},
        {"symbol": "600300.SH", "fusion_score": 0.20, "signal_side": "sell"},
    ]

    monkeypatch.setattr(
        "backend.services.live_trading.services.manual_execution_service.fundamental_aligner.filter_instruments",
        lambda _dt, symbols, constraints=None: [s for s in symbols if s == "600001.SH"],
    )

    plan = _build_execution_plan_from_signals(
        signal_rows=signal_rows,
        strategy_params={"strategy_type": "alpha_cross_section", "topk": 2, "f_pe_ttm_max": 25},
        account_snapshot=account_snapshot,
        trade_date=date(2026, 4, 1),
    )

    assert plan["summary"]["raw_signal_count"] == 3
    assert plan["summary"]["fundamental_filtered_count"] == 1
    assert plan["summary"]["signal_count"] == 2
    assert plan["summary"]["sell_order_count"] == 1
    assert plan["sell_orders"][0]["symbol"] == "600300.SH"
    assert plan["summary"]["buy_order_count"] == 1
    assert plan["buy_orders"][0]["symbol"] == "600001.SH"


@pytest.mark.asyncio
async def test_submit_execution_plan_rejects_mismatched_preview_hash():
    service = ManualExecutionService()
    service.build_execution_preview = AsyncMock(return_value={  # type: ignore[method-assign]
        "preview_hash": "expected-hash",
        "summary": {},
        "sell_orders": [],
        "buy_orders": [],
        "skipped_items": [],
    })

    with pytest.raises(HTTPException) as exc_info:
        await service.submit_execution_plan(
            tenant_id="default",
            user_id="79311845",
            model_id="model_qlib",
            run_id="run-1",
            strategy_id="101",
            trading_mode="REAL",
            preview_hash="wrong-hash",
            note=None,
        )

    assert exc_info.value.status_code == 409
    assert "预览结果已失效" in str(exc_info.value.detail)


def test_preview_hash_is_stable_for_same_payload():
    payload = {
        "account_snapshot": {"total_asset": 1},
        "strategy_context": {"run_id": "run-1"},
        "sell_orders": [],
        "buy_orders": [{"symbol": "600000.SH", "quantity": 100}],
        "skipped_items": [],
        "summary": {"buy_order_count": 1},
    }

    assert _build_preview_hash(payload) == _build_preview_hash(dict(payload))


@pytest.mark.asyncio
async def test_create_hosted_task_uses_latest_default_model_run_and_db_signals(monkeypatch):
    service = ManualExecutionService()
    latest_run = {
        "run_id": "run_latest_default",
        "data_trade_date": date(2026, 4, 13),
        "prediction_trade_date": date(2026, 4, 14),
        "fallback_used": False,
        "model_source": "user_default",
    }

    monkeypatch.setattr(
        service,
        "get_default_model_hosted_status",
        AsyncMock(
            return_value={
                "model_id": "mdl_user_default",
                "available": True,
                "latest_default_model_id": "mdl_user_default",
                "latest_run_id": "run_latest_default",
                "prediction_trade_date": "2026-04-14",
                "execution_window_start": "2026-04-14",
                "execution_window_end": "2026-04-19",
                "target_horizon_days": 5,
            }
        ),
    )
    monkeypatch.setattr(
        service,
        "prepare_manual_execution",
        AsyncMock(
            return_value=PreparedManualExecution(
                task_id="",
                tenant_id="default",
                user_id="79311845",
                strategy_id="48",
                strategy_name="测试策略",
                run_id="run_latest_default",
                model_id="mdl_user_default",
                prediction_trade_date=date(2026, 4, 14),
                trading_mode="REAL",
                request_payload={"strategy_id": "48", "run_id": "run_latest_default"},
                run=latest_run,
                strategy={"id": "48", "name": "测试策略", "is_verified": True, "parameters": {"strategy_type": "TopkDropout"}},
            )
        ),
    )
    monkeypatch.setattr(
        service,
        "_load_latest_account_snapshot",
        AsyncMock(return_value={"available_cash": 100000, "positions": []}),
    )
    monkeypatch.setattr(
        service,
        "_load_signal_rows",
        AsyncMock(
            return_value=[
                {
                    "symbol": "600000.SH",
                    "fusion_score": 0.95,
                    "signal_side": "BUY",
                    "expected_price": 10.0,
                }
            ]
        ),
    )
    captured: dict[str, object] = {}

    def _fake_plan(*, signal_rows, strategy_params, account_snapshot, trade_date=None):
        captured["signal_rows"] = signal_rows
        captured["strategy_params"] = strategy_params
        captured["trade_date"] = trade_date
        return {
            "sell_orders": [],
            "buy_orders": [
                {
                    "symbol": "600000.SH",
                    "side": "BUY",
                    "quantity": 100,
                    "price": 10.0,
                    "fusion_score": 0.95,
                }
            ],
            "skipped_items": [],
            "summary": {
                "signal_count": 1,
                "buy_order_count": 1,
                "sell_order_count": 0,
                "skipped_count": 0,
            },
        }

    monkeypatch.setattr(
        "backend.services.live_trading.services.manual_execution_service._build_execution_plan_from_signals",
        _fake_plan,
    )
    monkeypatch.setattr(service, "_persist_task", AsyncMock(return_value={"task_id": "hosted_1", "status": "queued"}))

    result = await service.create_hosted_task(
        tenant_id="default",
        user_id="79311845",
        run_id="ignored-run",
        strategy_id="48",
        trading_mode="REAL",
        execution_config={"trading_mode": "REAL"},
        live_trade_config={"schedule_type": "interval", "rebalance_days": 5},
        trigger_context={"source": "runner"},
        parent_runtime_id="runtime-1",
        note=None,
    )

    assert result["status"] == "queued"
    assert captured["signal_rows"][0]["symbol"] == "600000.SH"
    persist_call = service._persist_task.call_args.kwargs
    assert persist_call["prepared"].run_id == "run_latest_default"
    assert persist_call["prepared"].model_id == "mdl_user_default"
    assert persist_call["request_payload"]["source_run_id"] == "run_latest_default"
    assert persist_call["request_payload"]["target_horizon_days"] == 5


@pytest.mark.asyncio
async def test_create_hosted_task_rejects_expired_default_model_run(monkeypatch):
    service = ManualExecutionService()

    monkeypatch.setattr(
        service,
        "_load_user_default_model_record",
        AsyncMock(
            return_value={
                "model_id": "mdl_user_default",
                "metadata_json": {"target_horizon_days": 5},
                "status": "ready",
            }
        ),
    )
    monkeypatch.setattr(
        service,
        "_load_latest_default_model_inference_run",
        AsyncMock(
            return_value={
                "run_id": "run_expired",
                "data_trade_date": date(2026, 4, 1),
                "prediction_trade_date": date(2026, 4, 2),
                "fallback_used": False,
                "model_source": "user_default",
            }
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        await service.create_hosted_task(
            tenant_id="default",
            user_id="79311845",
            run_id="ignored-run",
            strategy_id="48",
            trading_mode="REAL",
            execution_config={"trading_mode": "REAL"},
            live_trade_config={"schedule_type": "interval", "rebalance_days": 5},
            trigger_context={"source": "runner"},
            parent_runtime_id="runtime-1",
            note=None,
        )

    assert exc_info.value.status_code == 409
    assert "已超过可执行窗口" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_create_hosted_task_returns_existing_task_when_duplicate_task_id(monkeypatch):
    service = ManualExecutionService()

    monkeypatch.setattr(
        manual_execution_persistence,
        "get_task_any",
        AsyncMock(return_value={"task_id": "hosted_dup", "status": "completed", "result_json": {}}),
    )
    monkeypatch.setattr(
        service,
        "_load_user_default_model_record",
        AsyncMock(side_effect=AssertionError("duplicate task should short-circuit before model lookup")),
    )

    result = await service.create_hosted_task(
        tenant_id="default",
        user_id="79311845",
        task_id="hosted_dup",
        strategy_id="48",
        trading_mode="REAL",
        execution_config={"trading_mode": "REAL"},
        live_trade_config={"schedule_type": "interval", "rebalance_days": 5},
        trigger_context={"source": "runner"},
        parent_runtime_id="runtime-1",
        note=None,
    )

    assert result["task_id"] == "hosted_dup"
    assert result["duplicate"] is True
    assert result["noop"] is True


@pytest.mark.asyncio
async def test_get_default_model_hosted_status_distinguishes_latest_run_reasons(monkeypatch):
    service = ManualExecutionService()

    monkeypatch.setattr(
        service,
        "_load_user_default_model_record",
        AsyncMock(
            return_value={
                "model_id": "mdl_user_default",
                "metadata_json": {"target_horizon_days": 5},
                "status": "ready",
            }
        ),
    )
    monkeypatch.setattr(
        service,
        "_load_latest_default_model_inference_run",
        AsyncMock(
            return_value={
                "run_id": "run_latest_default",
                "data_trade_date": date(2026, 4, 10),
                "prediction_trade_date": date(2026, 4, 12),
                "fallback_used": True,
                "model_source": "vectorized_matcher_fallback",
            }
        ),
    )
    monkeypatch.setattr(
        service,
        "_resolve_hosted_execution_window",
        lambda **kwargs: (date(2026, 4, 11), date(2026, 4, 17)),
    )
    monkeypatch.setattr(
        "backend.services.live_trading.services.manual_execution_service.datetime",
        SimpleNamespace(
            now=lambda _tz=None: SimpleNamespace(date=lambda: date(2026, 4, 14))
        ),
    )

    status = await service.get_default_model_hosted_status(
        tenant_id="default",
        user_id="79311845",
    )

    assert status["available"] is False
    assert status["source"] == "fallback"
    assert status["reason_code"] == "fallback_used"
    assert status["latest_run_id"] == "run_latest_default"
    assert "兜底结果" in status["message"]


@pytest.mark.asyncio
async def test_get_default_model_hosted_status_accepts_explicit_system_model(monkeypatch):
    service = ManualExecutionService()

    monkeypatch.setattr(
        service,
        "_load_user_default_model_record",
        AsyncMock(
            return_value={
                "model_id": "mdl_user_default",
                "metadata_json": {"target_horizon_days": 5},
                "status": "ready",
            }
        ),
    )
    monkeypatch.setattr(
        service,
        "_load_latest_default_model_inference_run",
        AsyncMock(
            return_value={
                "run_id": "run_explicit_system",
                "data_trade_date": date(2026, 4, 10),
                "prediction_trade_date": date(2026, 4, 13),
                "fallback_used": False,
                "model_source": "explicit_system_model",
            }
        ),
    )
    monkeypatch.setattr(
        service,
        "_resolve_hosted_execution_window",
        lambda **kwargs: (date(2026, 4, 11), date(2026, 4, 17)),
    )
    monkeypatch.setattr(
        "backend.services.live_trading.services.manual_execution_service.datetime",
        SimpleNamespace(
            now=lambda _tz=None: SimpleNamespace(date=lambda: date(2026, 4, 14))
        ),
    )

    status = await service.get_default_model_hosted_status(
        tenant_id="default",
        user_id="79311845",
    )

    assert status["available"] is True
    assert status["source"] == "explicit_system_model"
    assert status["reason_code"] == "ready"
    assert status["latest_run_id"] == "run_explicit_system"


def test_parse_iso_datetime_supports_z_suffix_and_naive_value():
    parsed_z = _parse_iso_datetime("2026-05-13T10:00:00Z")
    parsed_naive = _parse_iso_datetime("2026-05-13T10:00:00")

    assert parsed_z == datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    assert parsed_naive == datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc)
    assert _parse_iso_datetime("") is None


def test_manual_task_account_poll_config_bounds(monkeypatch):
    monkeypatch.setenv("MANUAL_TASK_WAIT_NEXT_ACCOUNT_TIMEOUT_SECONDS", "0")
    monkeypatch.setenv("MANUAL_TASK_ACCOUNT_POLL_INTERVAL_SECONDS", "999")
    monkeypatch.setenv("MANUAL_TASK_BUY_CANCEL_TIMEOUT_SECONDS", "-1")

    assert _manual_task_wait_next_account_timeout_seconds() == 1
    assert _manual_task_account_poll_interval_seconds() == 10.0
    assert _manual_task_buy_cancel_timeout_seconds() == 1


def test_rebuild_buy_orders_with_budget_uses_snapshot_cash_budget():
    recalculated, skipped, remaining_cash = _rebuild_buy_orders_with_budget(
        buy_orders=[
            {
                "symbol": "600000.SH",
                "quantity": 100,
                "price": 10.0,
                "reference_price": 10.0,
                "reason": "原始买单A",
            },
            {
                "symbol": "600001.SH",
                "quantity": 100,
                "price": 20.0,
                "reference_price": 20.0,
                "reason": "原始买单B",
            },
        ],
        buy_budget=2500.0,
    )

    assert len(recalculated) == 1
    assert recalculated[0]["symbol"] == "600000.SH"
    assert recalculated[0]["quantity"] == 100
    assert len(skipped) == 1
    assert skipped[0]["symbol"] == "600001.SH"
    assert remaining_cash == pytest.approx(1500.0)
    assert "账户快照资金重算" in str(recalculated[0].get("reason") or "")


def test_should_request_cancel_for_buy_status():
    assert _should_request_cancel_for_buy_status("submitted") is True
    assert _should_request_cancel_for_buy_status("partially_filled") is True
    assert _should_request_cancel_for_buy_status("filled") is False
    assert _should_request_cancel_for_buy_status("cancelled") is False


def test_resolve_board_lot_size_matches_risk_rule():
    assert _resolve_board_lot_size("688217.SH") == 200
    assert _resolve_board_lot_size("SH688217") == 200
    assert _resolve_board_lot_size("300001.SZ") == 100
    assert _resolve_board_lot_size("000001.SZ") == 100


def test_build_execution_plan_uses_star_board_lot_size_for_buy():
    account_snapshot = {"available_cash": 1_000_000.0, "positions": []}
    signal_rows = [
        {
            "symbol": "688217.SH",
            "fusion_score": 0.95,
            "signal_side": "buy",
            "expected_price": 25.0,
        }
    ]
    plan = _build_execution_plan_from_signals(
        signal_rows=signal_rows,
        strategy_params={"strategy_type": "alpha_cross_section", "topk": 1},
        account_snapshot=account_snapshot,
    )

    assert plan["buy_orders"]
    assert plan["buy_orders"][0]["quantity"] >= 200
    assert plan["buy_orders"][0]["quantity"] % 200 == 0


def test_shift_trading_sessions_falls_back_when_calendar_exhausted(monkeypatch):
    import pandas as pd

    from backend.services.live_trading.services import (
        manual_execution_service as mes,
    )

    last_session = pd.Timestamp("2026-12-31")

    class _FakeCalendar:
        def date_to_session(self, timestamp, direction="previous"):
            return pd.Timestamp(timestamp)

        def next_session(self, session):
            if session >= last_session:
                raise ValueError(
                    "Requested session would fall after the calendar's last "
                    "session ('2026-12-31 00:00:00')."
                )
            return session + pd.tseries.offsets.BDay(1)

    monkeypatch.setattr(
        mes,
        "xcals",
        SimpleNamespace(get_calendar=lambda *_args, **_kwargs: _FakeCalendar()),
    )

    # 2026-12-25 往后第 5 个交易日跨过 XSHG 日历收录上限（2026-12-31），
    # 不能抛错导致托管窗口解析失败；超出部分按工作日顺延。
    assert _shift_trading_sessions(date(2026, 12, 25), 5) == date(2027, 1, 1)
    assert _shift_trading_sessions(date(2026, 12, 24), 5) == date(2026, 12, 31)
