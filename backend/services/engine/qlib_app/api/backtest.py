"""Qlib 回测 API 路由"""

import asyncio
import logging
import math
import os
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select

from backend.services.engine.qlib_app.api.identity import _identity_from_request
from backend.services.engine.qlib_app.api.ai_fix import router as ai_fix_router
from backend.services.engine.qlib_app.api.export import router as export_router
from backend.services.engine.qlib_app.api.history import router as history_router
from backend.services.engine.qlib_app.api.ops import router as ops_router
from backend.services.engine.qlib_app.api.optimization import (
    router as optimization_router,
)
from backend.services.engine.qlib_app.api.risk import router as risk_router
from backend.services.engine.qlib_app.schemas.backtest import (
    QlibBacktestRequest,
    QlibBacktestResult,
)
from backend.services.engine.qlib_app.backtest_billing import (
    should_use_async_backtest_path,
)
from backend.shared.utils import normalize_user_id
from backend.shared.utc_datetime import utc_now
from backend.shared.database_manager_v2 import get_session
from backend.shared.strategy_runtime.dispatch import (
    StrategyDispatchError,
    http_error_detail,
    resolve_strategy_dispatch,
    resolve_strategy_execution_mode,
)
from backend.shared.strategy_runtime.spec import StrategyRunSpecError, spec_from_source
from backend.shared.strategy_storage import get_strategy_storage_service

try:
    from backend.shared.strategy_storage import (
        STRATEGY_VERIFICATION_PREFIX,
        StrategyDraftError,
    )
except ImportError:
    STRATEGY_VERIFICATION_PREFIX = "verify_"

    class StrategyDraftError(ValueError):
        status: int = 422
from backend.shared.strategy_runtime.pool_preflight import (
    StrategyPoolPreflightError,
    resolve_strategy_pool_snapshot,
)
from backend.services.engine.qlib_app.utils.structured_logger import (
    StructuredTaskLogger,
)

# 前端 backtestService 的 baseUrl 是 /api/v1/qlib
# 因此这里必须显式包含 prefix="/qlib"，以便匹配 /api/v1/qlib/backtest
router = APIRouter(prefix="/qlib", tags=["qlib"])

logger = logging.getLogger(__name__)
task_logger = StructuredTaskLogger(logger, "QlibBacktestAPI")


def _is_inline_strategy_source(value: str | None) -> bool:
    text = str(value or "").strip()
    if not text or text.isdigit() or text.startswith("cos://"):
        return False
    if "user_strategies/" in text and "\n" not in text:
        return False
    return "\n" in text or any(
        marker in text
        for marker in (
            "def ",
            "async def ",
            "class ",
            "STRATEGY_CONFIG",
            "generate_trade_decision",
        )
    )


def _preflight_backtest_engine(request: QlibBacktestRequest, *, fixed_pool=None) -> None:
    """Resolve inline code before any lease, billing, or Qlib execution."""

    if request.quantdb_topk is not None:
        from backend.shared.stock_pool.normalize import checksum_symbols

        if request.quantdb_topk.universe:
            from backend.shared.strategy_runtime.universe_resolver import (
                filter_symbols_with_features_daily,
                resolve_index_universe,
            )

            try:
                resolved_symbols = fixed_pool.symbols if fixed_pool is not None else list(
                    resolve_index_universe(
                        request.quantdb_topk.universe,
                        as_of=date.fromisoformat(request.start_date),
                        strict_as_of=True,
                    ).symbols
                )
                if (
                    fixed_pool is None
                    and not request.quantdb_topk.require_full_coverage
                    and not request.quantdb_topk.symbols
                ):
                    resolved_symbols, missing_fd = filter_symbols_with_features_daily(
                        resolved_symbols,
                        start=date.fromisoformat(request.start_date),
                        end=date.fromisoformat(request.end_date),
                    )
                    if missing_fd:
                        sample = ", ".join(missing_fd[:10])
                        request.pool_warnings.append(
                            f"Excluded {len(missing_fd)} symbol(s) missing features_daily in range: {sample}"
                        )
                        if not resolved_symbols:
                            raise ValueError("已解析股票池在回测区间内没有有效的 features_daily 行")
                if request.quantdb_topk.symbols and set(request.quantdb_topk.symbols) != set(resolved_symbols):
                    raise ValueError("请求股票列表与已解析股票池不一致")
                if request.strategy_params.topk > len(resolved_symbols):
                    raise ValueError("TopK 超过已解析股票池容量")
                request.quantdb_topk = type(request.quantdb_topk).model_validate(
                    {**request.quantdb_topk.model_dump(), "symbols": resolved_symbols}
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail={"code": "INVALID_TOPK_UNIVERSE", "message": str(exc)},
                ) from exc
        request.pool_checksum = checksum_symbols(request.quantdb_topk.symbols)
        if request.engine == "auto":
            from backend.services.engine.qlib_app.services.topk_model_input import (
                pandas_model_topk_pilot_enabled,
            )
            from backend.shared.strategy_runtime.dispatch import (
                resolve_topk_auto_engine,
            )

            resolved_engine = resolve_topk_auto_engine(
                requested_engine="auto",
                enable_short_selling=bool(request.strategy_params.enable_short_selling),
                max_leverage=float(request.strategy_params.max_leverage),
                dynamic_position=bool(request.dynamic_position),
                has_quantdb_topk=True,
            )
            if (
                resolved_engine == "pandas"
                and request.quantdb_topk.model_id is not None
                and request.quantdb_topk.prediction_source != "offline"
                and not pandas_model_topk_pilot_enabled()
            ):
                resolved_engine = "qlib"
            if resolved_engine == "qlib" and request.deal_price != "open":
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "INVALID_TOPK_DEAL_PRICE",
                        "message": "QuantDB TopK on Qlib engine requires T+1 open execution",
                    },
                )
            request.engine = resolved_engine
        if request.engine == "pandas":
            from backend.shared.strategy_runtime.dispatch import (
                StrategyDispatch,
                require_strategy_engine_enabled,
            )

            try:
                require_strategy_engine_enabled(StrategyDispatch("pandas", "pandas_event"))
            except StrategyDispatchError as exc:
                raise HTTPException(status_code=exc.status_code, detail=http_error_detail(exc)) from exc
            request._resolved_execution_mode = "event"
        return

    source = request.strategy_content or ""
    has_source = _is_inline_strategy_source(source)
    if request.engine == "pandas" and not has_source:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "PANDAS_ENGINE_REQUIRES_SOURCE",
                "message": "engine=pandas requires strategy source code",
            },
        )
    if request.strategy_type != "CustomStrategy" and request.engine == "pandas":
        raise HTTPException(
            status_code=422,
            detail={
                "code": "STRATEGY_ENGINE_MISMATCH",
                "message": "built-in strategies require the qlib engine",
            },
        )
    if not has_source:
        return
    try:
        dispatch = resolve_strategy_dispatch(
            source, requested_engine=request.engine
        )
    except StrategyDispatchError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=http_error_detail(exc)
        ) from exc
    request.engine = dispatch.engine
    if dispatch.engine == "pandas":
        # Celery serializes the complete schema, losing the original fields_set.
        from backend.shared.strategy_runtime.ashare_defaults import apply_pandas_request_defaults

        apply_pandas_request_defaults(request)
        try:
            from backend.shared.strategy_runtime.dispatch import (
                require_strategy_engine_enabled,
            )

            request._resolved_execution_mode = resolve_strategy_execution_mode(
                source, dispatch, use_vectorized=request.use_vectorized
            )
            require_strategy_engine_enabled(dispatch)
            spec_from_source(
                source,
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                engine=dispatch.engine,
                start=request.start_date,
                end=request.end_date,
                initial_capital=request.initial_capital,
                benchmark=request.benchmark,
                universe=request.universe,
                pool_id=request.pool_id,
                deal_price=request.deal_price,
                signal_lag_days=request.signal_lag_days,
                commission_rate=request.commission,
                min_commission=request.min_commission,
                stamp_duty_rate=request.stamp_duty,
                transfer_fee_rate=request.transfer_fee,
                max_position_per_stock=request.strategy_params.max_weight,
                max_positions=request.strategy_params.topk,
                slippage_bps=(
                    request.execution_slippage_bps
                    if request.execution_slippage_bps
                    else request.impact_cost_coefficient * 10_000
                ),
                max_gross=request.strategy_total_position,
            )
        except StrategyDispatchError as exc:
            raise HTTPException(
                status_code=exc.status_code, detail=http_error_detail(exc)
            ) from exc
        except StrategyRunSpecError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_STRATEGY_RUN_SPEC", "message": str(exc)},
            ) from exc


async def _preflight_pandas_pool(request: QlibBacktestRequest) -> None:
    """Fix and validate the effective stock pool before lease or billing admission."""
    if request.engine != "pandas" or request.quantdb_topk is not None:
        return
    try:
        snapshot = await asyncio.to_thread(
            resolve_strategy_pool_snapshot,
            request.strategy_content or "",
            requested_ref=request.pool_id,
            tenant_id=str(request.tenant_id or ""),
            user_id=str(request.user_id or ""),
        )
    except StrategyPoolPreflightError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_STRATEGY_POOL", "message": str(exc)},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "STRATEGY_POOL_UNAVAILABLE", "message": str(exc)},
        ) from exc
    request._trusted_pandas_pool_snapshot = snapshot
    request.pool_warnings = []
    request.pool_checksum = snapshot.get("checksum") if snapshot else None
    if snapshot:
        request.pool_id = snapshot["ref"]
    try:
        spec_from_source(
            request.strategy_content or "",
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            engine="pandas",
            start=request.start_date,
            end=request.end_date,
            initial_capital=request.initial_capital,
            benchmark=request.benchmark,
            universe=request.universe,
            pool_id=request.pool_id,
            pool_checksum=request.pool_checksum,
            deal_price=request.deal_price,
            signal_lag_days=request.signal_lag_days,
            commission_rate=request.commission,
            min_commission=request.min_commission,
            stamp_duty_rate=request.stamp_duty,
            transfer_fee_rate=request.transfer_fee,
            max_position_per_stock=request.strategy_params.max_weight,
            max_positions=request.strategy_params.topk,
            slippage_bps=(
                request.execution_slippage_bps
                if request.execution_slippage_bps
                else request.impact_cost_coefficient * 10_000
            ),
            max_gross=request.strategy_total_position,
        )
    except StrategyRunSpecError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_STRATEGY_RUN_SPEC", "message": str(exc)},
        ) from exc


async def _preflight_qlib_pool(request: QlibBacktestRequest) -> None:
    """Admission-time validation for Qlib stock pool references.

    Pandas 路径由 `_preflight_pandas_pool` 处理；Qlib 路径此前到异步 worker
    才解析池，裸 `sys_` 主键或空池会先受理成功再异步失败。这里在租约、计费
    和派发之前做同样的严格解析，保持两条引擎的入参契约一致。
    """
    if request.engine == "pandas":
        return
    from backend.shared.stock_pool.resolver import (
        ResolveContext,
        is_local_pool_file_ref,
        resolver as pool_resolver,
    )

    pool_ref = str(request.pool_id or "").strip()
    if not pool_ref and is_local_pool_file_ref(getattr(request, "universe", None)):
        pool_ref = str(request.universe or "").strip()
    if not pool_ref:
        return
    try:
        snapshot = await pool_resolver.resolve(
            pool_ref,
            ResolveContext(
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                # 预检只读：不写回池 TXT、不更新用量，真正落盘由 worker 负责。
                persist=False,
            ),
            strict=True,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "STRATEGY_POOL_UNAVAILABLE", "message": str(exc)},
        ) from exc
    if snapshot.is_empty and not snapshot.unfiltered:
        detail = "；".join(snapshot.warnings) or "股票池为空或无法解析"
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_STOCK_POOL",
                "message": (
                    f"股票池 {pool_ref} 不可用，不会忽略该池并退回全市场：{detail}"
                ),
            },
        )
    request.pool_checksum = snapshot.checksum


async def _resolve_strategy_source_for_dispatch(
    request: QlibBacktestRequest,
) -> None:
    """Resolve saved strategy code under the authenticated owner before admission."""
    reference = str(request.strategy_content or request.strategy_id or "").strip()
    if not reference or _is_inline_strategy_source(reference):
        return
    user_id = str(request.user_id or "").strip()
    tenant_id = str(request.tenant_id or "").strip()
    if not user_id or not tenant_id:
        raise HTTPException(status_code=401, detail="Strategy owner is required")

    code = None
    cos_key = None
    if reference.isdigit() or reference.startswith("sys_"):
        from backend.shared.strategy_storage import get_strategy_storage_service

        strategy = await get_strategy_storage_service().get(
            reference,
            user_id=user_id,
            tenant_id=tenant_id,
            resolve_code=True,
        )
        if strategy is None:
            raise HTTPException(status_code=404, detail="策略不存在或不属于当前用户")
        code = strategy.get("code")
        cos_key = strategy.get("cos_key")
        if not (request.strategy_name or "").strip() and strategy.get("name"):
            request.strategy_name = str(strategy["name"]).strip()
    elif reference.startswith("cos://") or "user_strategies/" in reference:
        cos_key = reference

    if not code and cos_key:
        try:
            from backend.shared.storage_resolver import get_storage_resolver

            local_path = await get_storage_resolver().resolve_to_local_path(
                cos_key, user_id=user_id, tenant_id=tenant_id
            )
            code = local_path.read_text(encoding="utf-8")
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail="策略源码解析失败，拒绝未分类执行"
            ) from exc

    if code:
        request.strategy_content = str(code)
    elif request.engine == "pandas":
        raise HTTPException(
            status_code=422,
            detail={
                "code": "PANDAS_ENGINE_REQUIRES_SOURCE",
                "message": "engine=pandas requires resolved strategy source code",
            },
        )
    elif request.strategy_type == "CustomStrategy" or request.strategy_id:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "STRATEGY_SOURCE_UNAVAILABLE_FOR_DISPATCH",
                "message": "saved strategy source could not be resolved for engine dispatch",
            },
        )


async def _load_trusted_replay_signal_data(
    *, session_id: str, tenant_id: str, user_id: str, strategy_content: str
) -> dict[str, Any]:
    """Load a completed CompoundPlan replay snapshot within the authenticated owner scope."""
    from backend.services.simulation.models.replay import (
        ReplaySession,
        ReplayStatus,
        ReplayStrategyDecision,
    )
    from backend.services.simulation.services.ashare_matcher import MatchConfig
    from backend.shared.strategy_runtime.compound_plan import (
        COMPOUND_PLAN_COMPATIBILITY_KEYS,
        COMPOUND_PLAN_CONFIG_KEYS,
        compound_plan_config_from_kwargs,
    )
    from backend.services.engine.qlib_app.services.strategy_builder import (
        CustomStrategyBuilder,
    )

    try:
        parsed_session_id = UUID(str(session_id))
        owner_user_id = int(user_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="回放会话不存在") from None

    async with get_session(read_only=True) as db:
        result = await db.execute(
            select(ReplaySession).where(
                ReplaySession.session_id == parsed_session_id,
                ReplaySession.tenant_id == str(tenant_id),
                ReplaySession.user_id == owner_user_id,
            )
        )
        replay = result.scalars().first()
        if replay is None:
            raise HTTPException(status_code=404, detail="回放会话不存在")
        if (
            replay.status != ReplayStatus.FINISHED
            or str((replay.strategy_params or {}).get("_simulation_runtime") or "")
            != "compound_plan"
        ):
            raise HTTPException(
                status_code=409,
                detail="信号快照要求已完成的 CompoundPlan 回放",
            )
        if not replay.model_id:
            raise HTTPException(status_code=409, detail="回放会话未固定模型")

        decisions_result = await db.execute(
            select(ReplayStrategyDecision)
            .where(
                ReplayStrategyDecision.session_id == parsed_session_id,
                ReplayStrategyDecision.tenant_id == str(tenant_id),
                ReplayStrategyDecision.user_id == owner_user_id,
            )
            .order_by(ReplayStrategyDecision.trade_date.asc())
        )
        decisions = decisions_result.scalars().all()

    if len(decisions) != int(replay.sessions_total or 0) or not decisions:
        raise HTTPException(status_code=409, detail="回放决策快照不完整")
    if (
        decisions[0].trade_date != replay.start_date
        or decisions[-1].trade_date != replay.end_date
    ):
        raise HTTPException(status_code=409, detail="回放决策日期与会话区间不一致")

    # Only the platform-owned Qlib adapter may consume replay snapshots. Parse
    # the literal config with the existing non-executing allowlist parser and
    # require exact effective CompoundPlan config parity with the replay.
    parsed_strategy, _ = CustomStrategyBuilder()._build_strategy_from_content(
        strategy_content
    )
    if parsed_strategy.get("class") != "CompoundPlanStrategy":
        raise HTTPException(
            status_code=400,
            detail="回放信号快照只允许用于 CompoundPlanStrategy",
        )
    replay_params = replay.strategy_params or {}
    match_defaults = MatchConfig(price_mode="open")
    match_config = MatchConfig(
        price_mode=str(replay_params.get("price_mode", match_defaults.price_mode)),
        slippage_bps=float(
            replay_params.get("slippage_bps", match_defaults.slippage_bps)
        ),
        commission_rate=float(
            replay_params.get("commission_rate", match_defaults.commission_rate)
        ),
        commission_min=float(
            replay_params.get("commission_min", match_defaults.commission_min)
        ),
        stamp_duty_rate=float(
            replay_params.get("stamp_duty_rate", match_defaults.stamp_duty_rate)
        ),
        transfer_fee_rate=float(
            replay_params.get("transfer_fee_rate", match_defaults.transfer_fee_rate)
        ),
        lot_size=int(replay_params.get("lot_size", match_defaults.lot_size)),
    )
    replay_config = compound_plan_config_from_kwargs(
        {
            key: value
            for key, value in replay_params.items()
            if key in COMPOUND_PLAN_CONFIG_KEYS | COMPOUND_PLAN_COMPATIBILITY_KEYS
        }
    )
    qlib_params = parsed_strategy.get("kwargs") or {}
    qlib_config = compound_plan_config_from_kwargs(
        {
            key: value
            for key, value in qlib_params.items()
            if key in COMPOUND_PLAN_CONFIG_KEYS | COMPOUND_PLAN_COMPATIBILITY_KEYS
        }
    )
    if qlib_config != replay_config:
        raise HTTPException(
            status_code=409,
            detail="Qlib CompoundPlan 参数与固定回放参数不一致",
        )

    rows: list[dict[str, Any]] = []
    for decision in decisions:
        snapshot = decision.signal_snapshot or {}
        signal_date = str(snapshot.get("signal_date") or "").strip()
        scores = snapshot.get("scores")
        if not signal_date or not isinstance(scores, list) or not scores:
            raise HTTPException(status_code=409, detail="回放信号快照格式不完整")
        try:
            signal_date = date.fromisoformat(signal_date).isoformat()
        except ValueError:
            raise HTTPException(
                status_code=409, detail="回放信号日期格式错误"
            ) from None
        if any(row.get("datetime") == signal_date for row in rows):
            raise HTTPException(status_code=409, detail="回放信号日期重复")
        source = snapshot.get("source") or {}
        if not isinstance(source, dict):
            raise HTTPException(status_code=409, detail="回放信号来源元数据无效")
        source_model_id = str(source.get("model_id") or "").strip()
        if source_model_id and source_model_id != str(replay.model_id):
            raise HTTPException(status_code=409, detail="回放信号混用了不同模型")
        for item in scores:
            if not isinstance(item, dict):
                raise HTTPException(status_code=409, detail="回放信号快照格式错误")
            rows.append(
                {
                    "datetime": signal_date,
                    "instrument": str(item.get("symbol") or ""),
                    "score": item.get("score"),
                }
            )
            if len(rows) > 250_000:
                raise HTTPException(status_code=413, detail="回放信号快照超过回测上限")

    return {
        "session_id": str(parsed_session_id),
        "model_id": str(replay.model_id),
        "start_date": replay.start_date.isoformat(),
        "end_date": replay.end_date.isoformat(),
        "expected_date_count": len(decisions),
        "execution_costs": {
            "slippage_bps": match_config.slippage_bps,
            "commission_rate": match_config.commission_rate,
            "commission_min": match_config.commission_min,
            "stamp_duty_rate": match_config.stamp_duty_rate,
            "transfer_fee_rate": match_config.transfer_fee_rate,
            "lot_size": match_config.lot_size,
        },
        "rows": rows,
    }


# 子路由直接挂载，路径将自动变为 /api/v1/qlib/results, /api/v1/qlib/history 等
router.include_router(ops_router)
router.include_router(history_router)
router.include_router(export_router)
router.include_router(risk_router)
router.include_router(optimization_router)
router.include_router(ai_fix_router)


def get_qlib_service() -> Any:
    """Resolve the common backtest entry point without initializing Qlib."""
    from backend.services.engine.qlib_app.services.pandas_backtest_service import get_backtest_service

    return get_backtest_service()


_qlib_service_cache = None


def get_qlib_service_cached():
    global _qlib_service_cache
    if _qlib_service_cache is None:
        from backend.services.engine.qlib_app.services.backtest_service import (
            QlibBacktestService,
        )

        _qlib_service_cache = QlibBacktestService()
    return _qlib_service_cache


async def _resolve_topk_fixed_pool(request: QlibBacktestRequest):
    spec = request.quantdb_topk
    if spec is None or not spec.universe or not spec.universe.startswith(("pool_id:", "pool:")):
        return None
    from backend.shared.stock_pool.builtins import get_builtin
    from backend.shared.stock_pool.resolver import resolve_pool
    from backend.shared.strategy_runtime.universe_resolver import normalize_index_universe

    try:
        normalize_index_universe(spec.universe)
    except ValueError:
        pass
    else:
        return None
    pool = await resolve_pool(
        spec.universe,
        tenant_id=request.tenant_id,
        user_id=request.user_id,
        market="CN",
        persist=False,
    )
    builtin = get_builtin(pool.code)
    # OSS 自定义池直接从 TXT 读取固定成员。
    if (
        not pool.symbols
        or pool.market != "CN"
        or pool.source != "pool"
        or (builtin is not None and builtin.pool_id == pool.pool_id)
    ):
        raise HTTPException(status_code=422, detail="股票池不可用，或缺少固定的自定义沪深成员名单")
    return pool


@router.post("/backtest", response_model=QlibBacktestResult)
async def run_backtest(
    request_ctx: Request,
    request: QlibBacktestRequest,
    service: Any = Depends(get_qlib_service),
    async_mode: bool = False,
) -> QlibBacktestResult:
    """
    运行 Qlib 回测。

    async_mode=False: 同步执行并直接返回结果。
    async_mode=True: 提交 Celery 任务并返回任务信息。
    """
    try:
        auth_user_id, auth_tenant_id = _identity_from_request(
            request_ctx,
            provided_user_id=request.user_id,
            provided_tenant_id=request.tenant_id,
        )
        if (request.backtest_id or "").startswith(STRATEGY_VERIFICATION_PREFIX) and (
            not async_mode or request._strategy_verification_user_id != auth_user_id
        ):
            raise HTTPException(status_code=422, detail="验证回测编号由服务端生成")
        request.user_id = normalize_user_id(auth_user_id)
        request.tenant_id = auth_tenant_id
        if request.portfolio is not None:
            from backend.services.engine.inference.portfolio_signals import (
                PortfolioBatchNotFound,
                completed_batch,
            )

            if not async_mode:
                raise HTTPException(status_code=422, detail="组合回测必须异步执行")
            try:
                batch = await completed_batch(
                    request.portfolio.run_id, request.tenant_id, request.user_id
                )
            except PortfolioBatchNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if request.model_id and request.model_id != batch["model_id"]:
                raise HTTPException(status_code=422, detail="组合回测模型应与推理批次一致")
            request.model_id = batch["model_id"]
            request.engine = "qlib"
        await _resolve_strategy_source_for_dispatch(request)
        model_topk = request.quantdb_topk is not None and request.quantdb_topk.model_id is not None
        if model_topk:
            from backend.services.engine.qlib_app.services.topk_model_input import (
                admit_topk_prediction,
                pandas_model_topk_pilot_enabled,
            )

            is_offline_model_topk = request.quantdb_topk.prediction_source == "offline"
            if (
                request.engine == "pandas"
                and not is_offline_model_topk
                and not pandas_model_topk_pilot_enabled()
            ):
                raise HTTPException(status_code=503, detail={
                    "code": "PANDAS_MODEL_TOPK_PILOT_DISABLED",
                    "message": "Pandas 真实模型试跑已关闭，快速回测可使用 Qlib",
                })
        fixed_pool = await _resolve_topk_fixed_pool(request)
        if fixed_pool is None and request.quantdb_topk is not None and request.quantdb_topk.universe:
            await run_in_threadpool(_preflight_backtest_engine, request)
        elif fixed_pool is not None:
            _preflight_backtest_engine(request, fixed_pool=fixed_pool)
        else:
            _preflight_backtest_engine(request)
        if model_topk:
            try:
                await admit_topk_prediction(request, pool_id=fixed_pool.pool_id if fixed_pool else "")
            except ValueError as exc:
                raise HTTPException(status_code=422, detail={
                    "code": "TOPK_MODEL_PREDICTION_UNAVAILABLE", "message": str(exc),
                }) from exc
        if request.expected_data_digest is not None and request.engine != "pandas":
            raise HTTPException(
                status_code=422, detail="expected_data_digest requires engine=pandas"
            )
        if request.engine == "pandas" and request.replay_session_id:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "PANDAS_REPLAY_NOT_SUPPORTED",
                    "message": "replay signal snapshots require the Qlib CompoundPlan engine",
                },
            )
        await _preflight_pandas_pool(request)
        await _preflight_qlib_pool(request)

        trusted_replay_signal_data = None
        if request.replay_session_id:
            if request.strategy_type != "CustomStrategy":
                raise HTTPException(
                    status_code=400,
                    detail="回放信号快照要求 CustomStrategy 类型",
                )
            if request.use_vectorized:
                raise HTTPException(
                    status_code=400,
                    detail="CompoundPlan 回放信号必须使用事件驱动 Qlib 引擎",
                )
            try:
                trusted_replay_signal_data = await _load_trusted_replay_signal_data(
                    session_id=request.replay_session_id,
                    tenant_id=request.tenant_id,
                    user_id=request.user_id,
                    strategy_content=request.strategy_content or "",
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            if (
                request.model_id
                and request.model_id != trusted_replay_signal_data["model_id"]
            ):
                raise HTTPException(
                    status_code=409,
                    detail="回测模型必须与固定回放模型一致",
                )
            request.model_id = trusted_replay_signal_data["model_id"]
            if (
                request.start_date
                and request.start_date != trusted_replay_signal_data["start_date"]
            ):
                raise HTTPException(
                    status_code=409, detail="回测起始日必须与回放区间一致"
                )
            if (
                request.end_date
                and request.end_date != trusted_replay_signal_data["end_date"]
            ):
                raise HTTPException(
                    status_code=409, detail="回测结束日必须与回放区间一致"
                )
            request._set_effective_dates(
                trusted_replay_signal_data["start_date"],
                trusted_replay_signal_data["end_date"],
                reason="replay_window",
            )
            request._trusted_replay_signal_data = trusted_replay_signal_data
            execution_costs = trusted_replay_signal_data["execution_costs"]
            request.execution_slippage_bps = execution_costs["slippage_bps"]
            request.commission = execution_costs["commission_rate"]
            request.min_commission = execution_costs["commission_min"]
            request.stamp_duty = execution_costs["stamp_duty_rate"]
            request.transfer_fee = execution_costs["transfer_fee_rate"]
            request.min_transfer_fee = 0.0
            request.buy_cost = None
            request.sell_cost = None
            # Replay models fixed slippage as execution-price movement; disable
            # Qlib's separate volume-based impact fee for apples-to-apples costs.
            request.impact_cost_coefficient = 0.0
            request.transfer_fee_all_markets = True

        explicit_model_id = str(getattr(request, "model_id", "") or "").strip()
        if request.uses_event_predictions():
            from backend.shared.sandbox_model_input import resolve_prediction

            # Only the model id crosses the queue. Recheck ownership at execution.
            try:
                await resolve_prediction(
                    tenant_id=request.tenant_id,
                    user_id=request.user_id,
                    model_id=request.model_id,
                    strategy_id=request.strategy_id,
                )
            except (ValueError, OSError) as exc:
                raise HTTPException(status_code=422, detail={
                    "code": "PANDAS_PREDICTION_UNAVAILABLE",
                    "message": "所选模型没有当前用户可读取的预测文件",
                }) from exc
        elif explicit_model_id:
            from backend.shared.model_registry import model_registry_service

            resolved_model = await model_registry_service.resolve_effective_model(
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                model_id=explicit_model_id,
            )
            if (
                resolved_model.effective_model_id != explicit_model_id
                and resolved_model.model_source != "explicit_system_model"
            ) or not resolved_model.storage_path:
                raise HTTPException(
                    status_code=404, detail="模型不存在或不属于当前用户"
                )

        backtest_id = getattr(request, "backtest_id", None) or uuid4().hex
        portal_store = None
        # OSS 版无门户指派与计费模块
        billing_enabled = False
        wait_for_sync = not async_mode and request.engine == "pandas"
        if should_use_async_backtest_path(
            engine=request.engine,
            async_mode=async_mode,
            billing_enabled=billing_enabled,
        ):
            from backend.services.engine.qlib_app.resource_budget import (
                publish_owned_task,
            )
            from backend.services.engine.qlib_app.services.backtest_persistence import (
                BacktestPersistence,
            )
            from backend.services.engine.qlib_app.tasks import run_backtest_async

            request_config = request.dict()
            request_config["backtest_id"] = backtest_id
            request_dict = dict(request_config)
            if request._requested_dates is not None:
                request_dict["_requested_dates"] = request._requested_dates
                request_dict["_date_notices"] = request._date_notices
            request_config.update(request._date_result_fields())
            if request._resolved_execution_mode is not None:
                request_dict["_resolved_execution_mode"] = (
                    request._resolved_execution_mode
                )
            if request._trusted_pandas_pool_snapshot is not None:
                request_dict["_trusted_pandas_pool_snapshot"] = (
                    request._trusted_pandas_pool_snapshot
                )
            if request._trusted_topk_prediction is not None:
                request_dict["_trusted_topk_prediction"] = request._trusted_topk_prediction
            if trusted_replay_signal_data is not None:
                request_dict["_trusted_replay_signal_data"] = trusted_replay_signal_data
            if request._strategy_verification_user_id is not None:
                request_dict["_strategy_verification_user_id"] = (
                    request._strategy_verification_user_id
                )
            persistence = BacktestPersistence()

            def begin_backtest_billing(_billing_task_id: str) -> None:
                return None

            def release_unpublished_backtest(_billing_task_id: str) -> None:
                return None

            async def persist(task_id, status):
                await persistence.save_run(
                    backtest_id=backtest_id,
                    user_id=request.user_id,
                    tenant_id=request.tenant_id,
                    status=status,
                    created_at=utc_now(),
                    config=request_config,
                    result=None,
                    task_id=task_id,
                )

            try:
                task_id = await publish_owned_task(
                    run_backtest_async,
                    request_dict,
                    request.tenant_id,
                    request.user_id,
                    persist,
                    task_id=str(backtest_id),
                    before_publish=begin_backtest_billing,
                    on_publish_failure=release_unpublished_backtest,
                )
            except HTTPException as exc:
                if portal_store is not None and 400 <= exc.status_code < 500:
                    await asyncio.to_thread(
                        portal_store.reject_engine_admission,
                        tenant_id=request.tenant_id,
                        user_id=request.user_id,
                        backtest_id=backtest_id,
                    )
                raise
            pending_result = QlibBacktestResult(
                backtest_id=backtest_id,
                status="pending",
                config=request_config,
                **request._date_result_fields(),
                task_id=task_id,
                annual_return=0.0,
                sharpe_ratio=0.0,
                max_drawdown=0.0,
                alpha=0.0,
            )
            if not wait_for_sync:
                return pending_result

            try:
                sync_wait_setting = os.getenv(
                    "BACKTEST_SYNC_WAIT_SECONDS",
                    os.getenv("PANDAS_BACKTEST_SYNC_WAIT_SECONDS", "30"),
                )
                sync_wait_seconds = max(0, min(300, int(sync_wait_setting)))
            except ValueError:
                sync_wait_seconds = 30
            if sync_wait_seconds <= 0:
                return pending_result
            try:
                completed_payload = await asyncio.to_thread(
                    run_backtest_async.AsyncResult(task_id).get,
                    timeout=sync_wait_seconds,
                    propagate=True,
                )
            except TimeoutError:
                return pending_result
            except Exception as exc:
                from celery.exceptions import TimeoutError as CeleryTimeoutError

                if isinstance(exc, CeleryTimeoutError):
                    return pending_result
                raise
            return QlibBacktestResult.model_validate(completed_payload)

        from backend.services.engine.qlib_app.backtest_admission import (
            run_http_execution,
        )

        if request.engine == "pandas":
            async def compute_pandas(lease, budget):
                return await service.run_backtest(
                    request,
                    execution_lease=lease,
                    execution_budget=budget,
                )

            compute_pandas._accepts_execution = True
            return await run_http_execution(
                request.tenant_id, request.user_id, compute_pandas
            )
        async def compute_qlib(_lease, _budget):
            return await service.run_backtest(request)

        compute_qlib._accepts_execution = True
        return await run_http_execution(
            request.tenant_id, request.user_id, compute_qlib
        )
    except HTTPException:
        raise
    except Exception as e:
        task_logger.exception("backtest_failed", "回测执行失败", error=str(e))
        raise HTTPException(status_code=500, detail=f"回测执行失败: {str(e)}") from e


class StrategyVerificationRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, allow_inf_nan=False
    )

    strategy_id: str = Field(pattern=r"^[1-9][0-9]{0,17}$")
    expected_version: int = Field(ge=1, strict=True)
    start_date: date
    end_date: date
    universe: str | None = Field(default=None, min_length=1, max_length=200)
    pool_id: str | None = Field(default=None, min_length=1, max_length=200)
    benchmark: str | None = Field(default=None, min_length=1, max_length=50)
    model_id: str | None = Field(default=None, min_length=1, max_length=256)
    initial_capital: float | None = Field(default=None, gt=0)
    idempotency_key: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def check_dates(self):
        if self.start_date > self.end_date:
            raise ValueError("start_date 不能晚于 end_date")
        return self


def _strategy_verification_owner(request_ctx: Request) -> tuple[str, str]:
    user_id, tenant_id = _identity_from_request(request_ctx)
    user = request_ctx.state.user
    if "scopes" in user and not {"quant.read", "task.run"}.issubset(
        user["scopes"] or []
    ):
        raise HTTPException(status_code=403, detail="需要 quant.read 和 task.run 权限")
    return user_id, tenant_id


@router.get("/strategy-verifications/status")
async def get_strategy_verification_submission(
    request_ctx: Request,
    idempotency_key: str = Query(min_length=1, max_length=100),
):
    user_id, tenant_id = _strategy_verification_owner(request_ctx)
    storage = get_strategy_storage_service()
    finder = getattr(storage, "find_verification_submission", None)
    if finder is None:
        raise HTTPException(
            status_code=501, detail="当前 OSS 版策略存储未启用草稿验证记录查询"
        )
    submitted = await run_in_threadpool(
        finder,
        user_id,
        tenant_id,
        idempotency_key,
    )
    if submitted is None:
        raise HTTPException(status_code=404, detail="未找到已提交的策略验证回测")
    return submitted


@router.post("/strategy-verifications", status_code=202)
async def submit_strategy_verification(
    request_ctx: Request,
    body: StrategyVerificationRequest,
    service: Any = Depends(get_qlib_service),
):
    user_id, tenant_id = _strategy_verification_owner(request_ctx)

    from backend.services.engine.strategy_lab.runner.ast_checker import (
        ASTCheckError,
        assert_safe,
    )
    from backend.shared.user_code_sandbox import validate_user_code_source

    storage = get_strategy_storage_service()
    reserver = getattr(storage, "reserve_verification", None)
    if reserver is None:
        raise HTTPException(
            status_code=501, detail="当前 OSS 版策略存储未启用草稿验证提交流程"
        )
    params = body.model_dump(mode="json", exclude_none=True)
    try:
        verification = await run_in_threadpool(
            reserver, user_id, tenant_id, params
        )
        if verification.get("task_id"):
            return verification
        code = validate_user_code_source(verification["code"])
        dispatch = resolve_strategy_dispatch(code, requested_engine="pandas")
        if dispatch.protocol not in {"pandas_signal", "pandas_event"}:
            raise ValueError("验证仅支持 generate 或 setup/on_bar、on_universe 策略")
        assert_safe(code, require_hooks=False)
        request = QlibBacktestRequest(
            user_id=user_id,
            tenant_id=tenant_id,
            strategy_type="CustomStrategy",
            strategy_id=body.strategy_id,
            strategy_content=code,
            strategy_params=verification["parameters"],
            engine="pandas",
            use_vectorized=False,
            backtest_id=verification["backtest_id"],
            **{
                key: params[key]
                for key in (
                    "start_date",
                    "end_date",
                    "universe",
                    "pool_id",
                    "benchmark",
                    "model_id",
                    "initial_capital",
                )
                if key in params
            },
        )
    except StrategyDraftError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except StrategyDispatchError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=http_error_detail(exc)
        ) from exc
    except ValidationError as exc:
        raise HTTPException(
            status_code=422, detail="草稿中的策略参数不符合回测要求"
        ) from exc
    except (ASTCheckError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    request._strategy_verification_user_id = user_id
    try:
        result = await run_backtest(request_ctx, request, service, async_mode=True)
    except HTTPException as exc:
        if exc.status_code == 409:
            previous = await run_in_threadpool(
                storage.find_verification_submission,
                user_id,
                tenant_id,
                body.idempotency_key,
            )
            if previous:
                return previous
        raise
    return {
        "backtest_id": result.backtest_id,
        "task_id": result.task_id,
        "status": result.status,
    }
