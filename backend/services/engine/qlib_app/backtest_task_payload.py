"""Trusted request metadata transport for queued backtest tasks."""

from __future__ import annotations

from typing import Any

from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest


def deserialize_backtest_task_request(
    request_dict: dict[str, Any],
) -> QlibBacktestRequest:
    """Rebuild an API-admitted request and restore trusted private metadata."""

    task_payload = dict(request_dict)
    trusted_replay_signal_data = task_payload.pop(
        "_trusted_replay_signal_data", None
    )
    trusted_pandas_pool_snapshot = task_payload.pop(
        "_trusted_pandas_pool_snapshot", None
    )
    trusted_topk_prediction = task_payload.pop("_trusted_topk_prediction", None)
    verification_user_id = task_payload.pop("_strategy_verification_user_id", None)
    resolved_execution_mode = task_payload.pop("_resolved_execution_mode", None)
    requested_dates = task_payload.pop("_requested_dates", None)
    date_notices = task_payload.pop("_date_notices", None)
    request = QlibBacktestRequest(**task_payload)
    if requested_dates is not None:
        request._requested_dates = tuple(requested_dates)
        request._date_notices = list(date_notices or [])
    request._trusted_replay_signal_data = trusted_replay_signal_data
    request._trusted_pandas_pool_snapshot = trusted_pandas_pool_snapshot
    request._trusted_topk_prediction = trusted_topk_prediction
    request._strategy_verification_user_id = verification_user_id
    request._resolved_execution_mode = resolved_execution_mode
    return request
