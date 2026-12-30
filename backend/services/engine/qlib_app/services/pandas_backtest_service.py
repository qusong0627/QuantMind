"""QuantDB/Pandas backtest orchestration and result persistence."""

import asyncio
import json
import os
import time
from datetime import datetime, timedelta
from functools import lru_cache
from math import isfinite, sqrt
from typing import Any
from uuid import uuid4

from backend.services.engine.qlib_app.schemas.backtest import (
    QlibBacktestRequest,
    QlibBacktestResult,
)
from backend.services.engine.qlib_app.services.backtest_service_query import (
    QlibBacktestServiceQueryMixin,
)
from backend.services.engine.qlib_app.services.strategy_builder import (
    extract_backtest_dates,
)
from backend.services.engine.qlib_app.utils.benchmark_symbol import (
    normalize_benchmark_symbol,
)
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.utc_datetime import utc_now


def _equity_statistics(
    curve: list[dict[str, Any]],
    *,
    annual_return: float | None = None,
    risk_free_rate: float = 0.02,
) -> dict[str, Any]:
    """Calculate API metrics from the exact daily observations used by the run."""
    if not curve:
        return {}

    import pandas as pd

    dates = [point["date"] for point in curve]
    equity = pd.Series([point["value"] for point in curve], index=dates, dtype=float)
    benchmark = pd.Series(
        [point["benchmark"] for point in curve], index=dates, dtype=float
    )
    benchmark = benchmark.where(benchmark.gt(0) & benchmark.lt(float("inf")))
    annualization = sqrt(252)
    equity_returns = equity.pct_change(fill_method=None).dropna()
    equity_returns = equity_returns[equity_returns.map(isfinite)]
    benchmark_returns = benchmark.pct_change(fill_method=None)
    excess = (equity_returns - benchmark_returns).dropna()
    tracking_error = float(excess.std()) if len(excess) >= 5 else 0.0
    drawdowns = equity / equity.cummax() - 1

    # CAPM Alpha / Beta 与 Qlib 路径口径一致：仅用组合与基准共同的
    # 交易日收益做回归，年化收益取结果中的 headline annual_return。
    beta: float | None = None
    alpha: float | None = None
    paired = pd.concat(
        [equity_returns.rename("portfolio"), benchmark_returns.rename("benchmark")],
        axis=1,
        join="inner",
    ).dropna()
    paired = paired[paired.map(isfinite).all(axis=1)]
    if len(paired) >= 5:
        port_r = paired["portfolio"]
        bm_r = paired["benchmark"]
        bm_var = float(bm_r.var())
        if isfinite(bm_var) and bm_var > 0:
            cov = float(port_r.cov(bm_r))
            if isfinite(cov):
                beta_candidate = cov / bm_var
                if abs(beta_candidate) <= 10.0:
                    beta = beta_candidate
                periods = len(paired)
                port_annual = annual_return
                if port_annual is None:
                    compounded = float((1.0 + port_r).prod())
                    port_annual = (
                        float(compounded ** (252 / periods) - 1)
                        if periods > 0 and compounded > 0
                        else None
                    )
                bm_compounded = float((1.0 + bm_r).prod())
                bm_annual = (
                    float(bm_compounded ** (252 / periods) - 1)
                    if periods > 0 and bm_compounded > 0
                    else None
                )
                if (
                    port_annual is not None
                    and isfinite(port_annual)
                    and bm_annual is not None
                    and isfinite(bm_annual)
                    and beta is not None
                ):
                    alpha_candidate = port_annual - (
                        risk_free_rate + beta * (bm_annual - risk_free_rate)
                    )
                    if isfinite(alpha_candidate) and abs(alpha_candidate) <= 10.0:
                        alpha = alpha_candidate

    return {
        "drawdown_curve": [
            {"date": day, "drawdown": float(value)}
            for day, value in drawdowns.items()
            if isfinite(value)
        ],
        "benchmark_return": (
            float(benchmark.iloc[-1] / benchmark.iloc[0] - 1)
            if len(benchmark) > 1 and benchmark.iloc[[0, -1]].notna().all()
            else None
        ),
        "volatility": (
            float(equity_returns.std() * annualization)
            if len(equity_returns) >= 2
            else None
        ),
        "information_ratio": (
            float(excess.mean() / tracking_error * annualization)
            if tracking_error > 1e-12
            else None
        ),
        "beta": beta,
        "alpha": alpha,
    }


BacktestPersistence: Any = None


def _should_dispatch_pandas_to_engine() -> bool:
    from backend.shared.pandas_backtest_dispatch import (
        should_dispatch_pandas_to_engine,
    )

    return should_dispatch_pandas_to_engine()


class PandasBacktestService(QlibBacktestServiceQueryMixin):
    def __init__(self, *, offline: bool = False):
        self._offline = offline
        self._runs: dict[str, dict[str, Any]] = {}
        if offline:
            # Offline execution runs inside the isolated sandbox without config/DB/Redis.
            self._persistence = None
            self._cache = None
        else:
            from backend.services.engine.qlib_app.cache_manager import (
                get_cache_manager,
            )

            persistence_cls = BacktestPersistence
            if persistence_cls is None:
                from backend.services.engine.qlib_app.services.backtest_persistence import (
                    BacktestPersistence as persistence_cls,
                )

            self._persistence = persistence_cls()
            self._cache = get_cache_manager()

    async def run_backtest(
        self,
        request: QlibBacktestRequest,
        *,
        execution_lease=None,
        execution_budget=None,
        backtest_lease=None,
        backtest_budget=None,
        execution_task_id: str | None = None,
        cancel_event=None,
        require_lease: bool = True,
    ) -> QlibBacktestResult:
        if request.engine != "pandas":
            from backend.services.engine.qlib_app import get_qlib_service

            return await get_qlib_service().run_backtest(
                request,
                execution_lease=execution_lease,
                execution_budget=execution_budget,
                execution_task_id=execution_task_id,
            )
        request = request.model_copy()
        request._date_notices = list(request._date_notices)
        return await self._run_pandas_backtest(
            request,
            execution_lease=execution_lease,
            execution_budget=execution_budget,
            backtest_lease=backtest_lease,
            backtest_budget=backtest_budget,
            execution_task_id=execution_task_id,
            cancel_event=cancel_event,
            require_lease=require_lease,
        )

    async def _run_pandas_backtest(
        self,
        request: QlibBacktestRequest,
        *,
        execution_lease=None,
        execution_budget=None,
        backtest_lease=None,
        backtest_budget=None,
        execution_task_id: str | None = None,
        cancel_event=None,
        require_lease: bool = True,
    ) -> QlibBacktestResult:
        from dataclasses import asdict

        from backend.services.engine.strategy_lab.runner.result_collector import (
            RunResult,
            compute_script_sha,
        )

        if (
            not self._offline
            and require_lease
            and (not execution_lease or not execution_budget)
        ):
            raise RuntimeError("PandasEngine requires an active backtest lease")
        task_id = execution_task_id or (
            execution_lease.task_id if execution_lease is not None else None
        )
        topk = request.quantdb_topk
        source = request.strategy_content or ""
        if topk is not None:
            from backend.shared.strategy_runtime.quantdb_topk import TOPK_EVENT_SOURCE

            source = TOPK_EVENT_SOURCE
        if not source.strip():
            raise ValueError("PandasEngine requires resolved strategy source")
        backtest_id = str(getattr(request, "backtest_id", None) or uuid4().hex)
        created_at = utc_now()
        from backend.shared.strategy_runtime.dispatch import (
            require_strategy_engine_enabled,
            resolve_strategy_dispatch,
            resolve_strategy_execution_mode,
        )

        dispatch = resolve_strategy_dispatch(source, requested_engine=request.engine)
        if dispatch.engine != "pandas" or dispatch.protocol not in {
            "pandas_signal",
            "pandas_event",
            "sandbox_sdk",
        }:
            raise ValueError("PandasEngine received an unsupported strategy protocol")
        execution_mode = resolve_strategy_execution_mode(
            source, dispatch, use_vectorized=request.use_vectorized
        )
        preflight_mode = getattr(request, "_resolved_execution_mode", None)
        if preflight_mode is not None and preflight_mode != execution_mode:
            raise ValueError("Pandas execution mode changed after preflight")
        request._resolved_execution_mode = execution_mode
        require_strategy_engine_enabled(dispatch)
        from backend.shared.strategy_runtime.ashare_defaults import (
            apply_pandas_request_defaults,
        )

        apply_pandas_request_defaults(request)
        if self._offline and os.getenv("AI_IDE_BACKTEST_LEASED") != "true":
            raise RuntimeError("AI-IDE PandasEngine requires an active backtest lease")
        if request.signal_lag_days != 1:
            raise ValueError("PandasEngine currently requires signal_lag_days=1")

        code_dates = extract_backtest_dates(source)
        if code_dates:
            request._set_effective_dates(
                code_dates["start_date"],
                code_dates["end_date"],
                reason="strategy_source",
            )
        if not request.start_date or not request.end_date:
            default_end = datetime.now().strftime("%Y-%m-%d")
            default_start = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
            request._set_effective_dates(
                request.start_date or default_start,
                request.end_date or default_end,
                reason="default_window",
            )

        from backend.shared.strategy_runtime.spec import spec_from_source

        max_positions = request._trusted_pandas_max_positions
        if max_positions is None:
            max_positions = request.strategy_params.topk
        strategy_run_spec = spec_from_source(
            source,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            engine="pandas",
            start=request.start_date,
            end=request.end_date,
            initial_capital=request.initial_capital,
            benchmark=request.benchmark,
            universe=topk.symbols if topk is not None else request.universe,
            pool_id=request.pool_id,
            pool_checksum=request.pool_checksum,
            deal_price=request.deal_price,
            signal_lag_days=request.signal_lag_days,
            commission_rate=request.commission,
            min_commission=request.min_commission,
            stamp_duty_rate=request.stamp_duty,
            transfer_fee_rate=request.transfer_fee,
            max_position_per_stock=request.strategy_params.max_weight,
            max_positions=max_positions,
            slippage_bps=(
                request.execution_slippage_bps
                if request.execution_slippage_bps
                else request.impact_cost_coefficient * 10_000
            ),
            max_gross=request.strategy_total_position,
        )
        run_spec_config = {
            key: (
                value.isoformat()
                if hasattr(value, "isoformat")
                else list(value)
                if isinstance(value, tuple)
                else value
            )
            for key, value in asdict(strategy_run_spec).items()
        }

        runtime_config = {
            "start": request.start_date,
            "end": request.end_date,
            "cash": request.initial_capital,
            "universe": topk.symbols if topk is not None else request.universe,
            "benchmark": StockCodeUtil.to_suffix(
                normalize_benchmark_symbol(request.benchmark)
            ),
            "commission": request.commission,
            "min_commission": request.min_commission,
            "slippage": (
                request.execution_slippage_bps / 10_000
                if request.execution_slippage_bps
                else request.impact_cost_coefficient
            ),
            "tax_sell": request.stamp_duty,
            "transfer_fee": request.transfer_fee,
            "max_position_per_stock": request.strategy_params.max_weight,
            "max_positions": strategy_run_spec.max_positions,
            "max_gross": min(1.0, request.strategy_total_position),
            "signal_lag_days": request.signal_lag_days,
            "deal_price": request.deal_price,
            "use_vectorized": request.use_vectorized,
            "execution_mode": execution_mode,
            "expected_data_digest": request.expected_data_digest,
            "require_historical_status": True,
        }
        trusted_prediction = request._trusted_topk_prediction
        if topk is not None:
            runtime_config["quantdb_topk"] = topk.model_dump(mode="json")
            runtime_config["topk_n_drop"] = request.strategy_params.n_drop
            runtime_config["topk_rebalance_days"] = request.strategy_params.rebalance_days
            st_name = str(request.strategy_type or "").strip().lower()
            if st_name not in {"topkdropout", "standard_topk"}:
                policy: dict[str, Any] = {
                    "template": st_name,
                    "min_score": request.strategy_params.min_score,
                    "max_weight": request.strategy_params.max_weight,
                    "momentum_period": request.strategy_params.momentum_period,
                    "stop_loss": request.strategy_params.stop_loss,
                    "take_profit": request.strategy_params.take_profit,
                    "short_topk": request.strategy_params.short_topk,
                    "max_leverage": request.strategy_params.max_leverage,
                    "max_short_exposure": request.strategy_params.max_short_exposure,
                    "n_drop_ratio": request.strategy_params.n_drop_ratio,
                    "long_exposure": request.strategy_params.long_exposure,
                    "short_exposure": request.strategy_params.short_exposure,
                    "borrow_rate": request.strategy_params.borrow_rate,
                    "financing_rate": request.strategy_params.financing_rate,
                }
                if isinstance(request.template_params, dict):
                    policy.update(request.template_params)
                runtime_config["topk_policy"] = policy
            if topk.model_id is not None:
                if self._offline or not trusted_prediction or not topk.expected_signal_digest:
                    raise ValueError("真实模型 TopK 需要在回测接口提交并验证预测快照")
        params = request.strategy_params.model_dump()
        params.pop("signal", None)
        result_config = {
            **request.model_dump(mode="json"),
            **request._date_result_fields(),
            "engine": "pandas",
            "protocol": dispatch.protocol,
            "price_basis": "unadjusted",
            "execution_mode": execution_mode,
            "requested_execution_mode": (
                "auto"
                if request.use_vectorized is None
                else "vectorized"
                if request.use_vectorized
                else "daily_generate"
            ),
            "runtime_config": runtime_config,
            "script_sha": __import__("hashlib")
            .sha256(source.encode("utf-8"))
            .hexdigest(),
            "pool_checksum": request.pool_checksum,
            "strategy_run_spec": run_spec_config,
        }
        if topk is not None:
            result_config["universe"] = ",".join(topk.symbols)
            result_config["symbol"] = result_config["universe"]
            if topk.model_id:
                result_config["model_id"] = topk.model_id
        strategy_verification = None
        if not self._offline:
            await self._persistence.save_run(
                backtest_id=backtest_id,
                user_id=request.user_id,
                tenant_id=request.tenant_id,
                status="running",
                created_at=created_at,
                config=result_config,
                result=None,
                task_id=task_id or backtest_id,
            )

        run_id = uuid4().hex
        trusted_pool_snapshot = getattr(request, "_trusted_pandas_pool_snapshot", None)
        payload = {
            "_sandbox_mode": "lab",
            "run_id": run_id,
            "engine": "pandas",
            "tenant_id": request.tenant_id,
            "user_id": request.user_id,
            "code": source,
            "params": params,
            "stock_pool": (
                trusted_pool_snapshot.get("ref")
                if trusted_pool_snapshot
                else request.pool_id
            ),
            "pool_snapshot": trusted_pool_snapshot,
            "runtime_config": runtime_config,
        }
        started = time.monotonic()
        try:
            if trusted_prediction is not None:
                payload["_quantdb_topk_prediction"] = trusted_prediction["parquet"]
            elif request.uses_event_predictions():
                event_model_id = request.model_id
                prediction_file = request._trusted_model_prediction_file
                if not prediction_file:
                    if self._offline:
                        raise ValueError("Offline event strategy requires a mounted prediction file")
                    from backend.shared.sandbox_model_input import resolve_prediction

                    prediction = await resolve_prediction(
                        tenant_id=request.tenant_id,
                        user_id=request.user_id,
                        model_id=request.model_id,
                        strategy_id=request.strategy_id,
                    )
                    prediction_file = prediction["prediction_source"]
                    event_model_id = prediction["model_id"]
                runtime_config["model_id"] = event_model_id
                if self._offline:
                    runtime_config["model_pred_path"] = prediction_file
                else:
                    payload["_model_prediction_file"] = prediction_file
            timeout = max(1, int(os.getenv("PANDAS_BACKTEST_TIMEOUT_SECONDS", "900")))
            if self._offline:
                from pathlib import Path
                from backend.services.engine.strategy_lab.runner.worker import (
                    run_request,
                )

                output_dir = Path("/output")
                output_dir.mkdir(parents=True, exist_ok=True)
                previous_output_dir = os.environ.get("USER_CODE_OUTPUT_DIR")
                os.environ["USER_CODE_OUTPUT_DIR"] = str(output_dir)
                try:
                    exit_code = await asyncio.to_thread(run_request, payload)
                finally:
                    if previous_output_dir is None:
                        os.environ.pop("USER_CODE_OUTPUT_DIR", None)
                    else:
                        os.environ["USER_CODE_OUTPUT_DIR"] = previous_output_dir
                raw = (
                    (output_dir / "result.json").read_bytes()
                    if (output_dir / "result.json").is_file()
                    else None
                )
                logs = ""
            elif _should_dispatch_pandas_to_engine():
                from backend.shared.pandas_backtest_dispatch import (
                    dispatch_pandas_container_via_engine,
                )

                exit_code, outputs, logs = await dispatch_pandas_container_via_engine(
                    payload,
                    timeout,
                    lease=execution_lease,
                    budget=execution_budget,
                )
                raw = outputs.get("result.json")
            else:
                from backend.services.engine.strategy_lab.runner.container_runner import (
                    run_container,
                )

                exit_code, outputs, logs = await asyncio.to_thread(
                    run_container,
                    payload,
                    timeout,
                    lease=execution_lease,
                    budget=execution_budget,
                    backtest_lease=backtest_lease,
                    backtest_budget=backtest_budget,
                    cancel_event=cancel_event,
                )
                raw = outputs.get("result.json")
            if not raw:
                raise RuntimeError(
                    "PandasEngine sandbox did not return a result: "
                    + str(logs or "")[-1000:]
                )
            run_result = RunResult.from_dict(json.loads(raw))
            if run_result.run_id != run_id:
                raise RuntimeError("PandasEngine result run ID mismatch")
            if exit_code != 0 or run_result.status != "success":
                raise RuntimeError(
                    run_result.error or str(logs or "PandasEngine failed")[-1000:]
                )

            if request.uses_event_predictions():
                evidence = run_result.config.get("signal_meta") or {}
                if evidence.get("model_id") != runtime_config["model_id"] or not evidence.get("rows_in_range"):
                    raise RuntimeError("Missing event model prediction evidence in sandbox result")
            if request._strategy_verification_user_id is not None:
                trading_days = len(
                    {point.date for point in run_result.equity if point.date}
                )
                if trading_days == 0:
                    raise ValueError("回测验证需要至少一个有效交易日")
                effective_spec = run_result.config.get("strategy_run_spec")
                if (
                    not isinstance(effective_spec, dict)
                    or effective_spec.get("source_sha256")
                    != strategy_run_spec.source_sha256
                    or run_result.script_sha != compute_script_sha(source, params)
                ):
                    raise ValueError("回测结果与已保存的策略源码或参数不匹配")
                strategy_verification = {
                    "user_id": request._strategy_verification_user_id,
                    "strategy_id": int(request.strategy_id),
                    "source_sha256": strategy_run_spec.source_sha256,
                    "effective_config": {
                        **{
                            key: effective_spec[key]
                            for key in run_spec_config
                            if key not in {"tenant_id", "user_id", "source_sha256"}
                            and key in effective_spec
                        },
                        "execution_mode": execution_mode,
                        "trading_days": trading_days,
                    },
                }

            metrics = run_result.metrics
            match_config = {
                "price_mode": request.deal_price,
                "slippage_bps": runtime_config["slippage"] * 10_000,
                "commission_rate": request.commission,
                "commission_min": request.min_commission,
                "stamp_duty_rate": request.stamp_duty,
                "transfer_fee_rate": request.transfer_fee,
            }
            result_config.update(
                {
                    "script_sha": run_result.script_sha,
                    "pool_checksum": run_result.config.get(
                        "pool_checksum", request.pool_checksum
                    ),
                    "resolved_symbols": run_result.config.get("resolved_symbols", []),
                    "strategy_run_spec": run_result.config.get(
                        "strategy_run_spec", run_spec_config
                    ),
                    "match_config": match_config,
                    "execution_rejections": run_result.rejections,
                    "engine_revision": run_result.config.get("engine_revision"),
                    "data_version": run_result.config.get("data_version"),
                    "approximation": (
                        "daily_on_tick" if dispatch.protocol == "sandbox_sdk" else None
                    ),
                }
            )
            if topk is not None:
                result_config["signal_meta"] = run_result.config["signal_meta"]
                if trusted_prediction is not None:
                    prov_meta = trusted_prediction["meta"]
                    result_config["signal_meta"]["prediction_provenance"] = prov_meta
                    if prov_meta.get("prediction_source") == "offline_model_pred":
                        result_config["signal_meta"]["source"] = "offline_model_pred"
                        result_config["signal_meta"]["pit_verified"] = False
                result_config["topk_decisions"] = run_result.config["topk_decisions"]
                if "margin_audit" in run_result.config:
                    result_config["margin_audit"] = run_result.config["margin_audit"]
                    result_config["long_short_is_theoretical"] = False
            elif "signal_meta" in run_result.config:
                result_config["signal_meta"] = run_result.config["signal_meta"]
                if run_result.config.get("model_id"):
                    result_config["model_id"] = run_result.config["model_id"]
            equity_curve = [asdict(point) for point in run_result.equity]
            result = QlibBacktestResult(
                backtest_id=backtest_id,
                user_id=request.user_id,
                tenant_id=request.tenant_id,
                status="completed",
                engine="pandas",
                price_basis="unadjusted",
                created_at=created_at,
                completed_at=utc_now(),
                config=result_config,
                **request._date_result_fields(),
                annual_return=metrics.annual_return,
                sharpe_ratio=metrics.sharpe,
                max_drawdown=metrics.max_drawdown,
                total_return=metrics.cum_return,
                total_trades=metrics.n_trades,
                win_rate=metrics.win_rate,
                benchmark_symbol=runtime_config["benchmark"],
                signal_lag_days=request.signal_lag_days,
                deal_price=request.deal_price,
                equity_curve=equity_curve,
                long_short_is_theoretical=False,
                **_equity_statistics(
                    equity_curve,
                    annual_return=metrics.annual_return,
                    risk_free_rate=float(request.risk_free_rate),
                ),
                nav_unadjusted=[asdict(point) for point in run_result.nav_unadjusted],
                nav_hfq=(
                    [asdict(point) for point in run_result.nav_hfq]
                    if run_result.nav_hfq is not None
                    else None
                ),
                corporate_actions=run_result.corporate_actions,
                trades=[asdict(trade) for trade in run_result.trades],
                positions=[asdict(position) for position in run_result.positions],
                execution_rejections=run_result.rejections,
                order_results=run_result.order_results,
                account_curve=run_result.account_curve,
                execution_time=time.monotonic() - started,
            )
        except Exception as exc:
            result = QlibBacktestResult(
                backtest_id=backtest_id,
                user_id=request.user_id,
                tenant_id=request.tenant_id,
                status="failed",
                engine="pandas",
                price_basis="unadjusted",
                created_at=created_at,
                completed_at=utc_now(),
                config=result_config,
                **request._date_result_fields(),
                signal_lag_days=request.signal_lag_days,
                deal_price=request.deal_price,
                error_message=str(exc),
                execution_time=time.monotonic() - started,
            )

        self._runs[backtest_id] = {
            "status": result.status,
            "created_at": created_at,
            "completed_at": result.completed_at,
            "user_id": request.user_id,
            "tenant_id": request.tenant_id,
            "result": result,
        }
        if not self._offline:
            await self._persistence.save_run(
                backtest_id=backtest_id,
                user_id=request.user_id,
                tenant_id=request.tenant_id,
                status=result.status,
                created_at=created_at,
                completed_at=result.completed_at,
                config=result_config,
                result=result,
                task_id=task_id or backtest_id,
                strategy_verification=(
                    strategy_verification if result.status == "completed" else None
                ),
            )
        await self._notify_progress(
            backtest_id,
            request.user_id,
            status=result.status,
            progress=1.0,
            strategy_name=request.strategy_type,
            benchmark_symbol=runtime_config["benchmark"],
            initial_capital=request.initial_capital,
            error_message=result.error_message,
        )
        return result


@lru_cache(maxsize=1)
def get_backtest_service() -> PandasBacktestService:
    return PandasBacktestService()
