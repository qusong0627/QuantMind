from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from backend.services.engine.qlib_app.celery_config import celery_app
from backend.services.engine.services.pipeline_service import PipelineService
from backend.services.engine.services.strategy_loop_persistence import (
    StrategyLoopPersistence,
)
from backend.shared.database_manager_v2 import get_session
from backend.shared.redis_sentinel_client import get_redis_sentinel_client

logger = logging.getLogger(__name__)

# 锁前缀/ TTL 的唯一实现在 backend/shared/inference_lock.py（禁止本地再定义）


def _run_async(coro: Any) -> Any:
    return asyncio.run(coro)


_LOCK_DEGRADED_TOKEN = "degraded-no-redis"


def _try_acquire_strategy_lock(strategy_id: str, trade_date: str, owner: str) -> str | None:
    """尝试获取特定策略当日推理分布式锁。

    T-P1-02：返回值改为**释放 token**（成功）或 None（被占用）——释放必须走
    ``inference_lock.release`` 的 CAS 属主校验（此前裸 delete 会误删他人锁）。
    Redis 不可用时返回 ``degraded-no-redis``（fail-open：宁可重复推理，不可
    无信号——与风险闸门的 fail-closed 语义不同，理由见计划 T-P1-02 细案）。
    ``owner`` 保留形参仅作调用方语义标注（锁值由 token 生成）。
    """
    try:
        from backend.shared.inference_lock import LOCK_KEY_PREFIX, acquire
        from backend.shared.redis_sentinel_client import get_redis_sentinel_client

        redis = get_redis_sentinel_client()
        lock_key = f"{LOCK_KEY_PREFIX}:{strategy_id}:{trade_date}"
        return acquire(redis, lock_key)
    except Exception as e:
        logger.warning("[InferenceLock] Redis 不可用，跳过策略锁检查（fail-open）: %s", e)
        return _LOCK_DEGRADED_TOKEN


from backend.services.engine.services.signal_generator import global_signal_generator


@celery_app.task(
    name="engine.tasks.generate_global_signals",
    max_retries=3,
    default_retry_delay=60,
)
def generate_global_signals(
    universe: str = "all", mock: bool = False
) -> dict[str, Any]:
    """Celery 任务：生成全市场 Alpha 预测信号 (10万并发架构核心)。"""
    # 计算上海时区当日日期作为锁键（与 Admin 手动触发共享同一把锁）
    from zoneinfo import ZoneInfo

    trade_date = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()

    acquired = _try_acquire_strategy_lock("global", trade_date, owner="celery_beat")
    if not acquired:
        logger.warning(
            "[InferenceLock] 当日全局推理锁已被占用（date=%s），Celery Beat 本次跳过。",
            trade_date,
        )
        return {"status": "skipped", "reason": "lock_held", "trade_date": trade_date}

    logger.info(
        "Global signal generation task started: universe=%s trade_date=%s",
        universe,
        trade_date,
    )
    result = _run_async(
        global_signal_generator.generate_and_broadcast(universe, mock=mock)
    )
    return {
        "status": "success" if result else "failed",
        "universe": universe,
        "trade_date": trade_date,
    }


@celery_app.task(
    bind=True,
    name="engine.tasks.run_pipeline_run",
    max_retries=1,
    default_retry_delay=30,
)
def run_pipeline_run(self, run_id: str) -> dict[str, Any]:
    """Celery 任务：执行 pipeline run。"""
    logger.info(
        "Pipeline Celery task started: run_id=%s task_id=%s", run_id, self.request.id
    )
    service = PipelineService()
    result = _run_async(service.execute_run(run_id))
    return result.model_dump()


def _production_inference_available() -> bool:
    """production 模型目录是否配置了推理脚本（全局任务的前置条件）。

    2026-10-30：``/app/models/production`` 为空时，08:00 全局任务每天派发一次
    注定失败的 run（``主模型推理脚本不存在``）。未配置不是执行故障，应跳过。
    """
    prod_dir = Path(os.getenv("MODELS_PRODUCTION", "/app/models/production"))
    return (prod_dir / "inference.py").is_file()


def _already_done_probe_sql(model_name: str | None) -> str:
    """「该模型当日是否已出信号」的探测 SQL。

    「已完成」必须**按模型**判定，不能只按 (trade_date, tenant, user)：落库契约本身
    允许同 tenant/user/trade_date 下多模型并存（按 `feature_version = script_v1_<模型桶>`
    各自覆盖写入，见 `InferenceScriptRunner._persist_and_publish` 的存储策略注释）。
    早先这里没有 model 维度，于是同一天第一个跑成的模型会把同用户其余模型全判成
    ALREADY_DONE —— 实测 `qm_model_inference_dispatch_logs` 里 `settings` 开了两个
    模型的那些天，永远是「一个 success + 紧随其后一个 skipped」。

    模型解析不出来时传 None，退回旧的无模型维度口径（宁可少跑，不要重复跑）。
    """
    sql = (
        "SELECT 1 FROM engine_feature_runs "
        "WHERE trade_date = :d AND status = 'signal_ready' "
        "AND tenant_id = :tid AND user_id = :uid"
    )
    if model_name:
        sql += " AND model_name = :mid"
    return sql + " LIMIT 1"


def _failure_detail(exec_res: Any) -> str:
    """执行失败摘要（写进派发留痕 reason_detail）。

    `ExecutionResult` **没有 message 字段** —— 旧实现读 `exec_res.message`
    恒得空串，失败原因在留痕表里整月为空（2026-09-24 排查时只能靠翻容器
    日志）。真正的出口是 `error` + `failure_stage` + `exit_code`。
    """
    parts: list[str] = []
    stage = str(getattr(exec_res, "failure_stage", "") or "")
    if stage:
        parts.append(f"stage={stage}")
    err = str(getattr(exec_res, "error", "") or "")
    if err:
        parts.append(err)
    code = getattr(exec_res, "exit_code", None)
    if code not in (None, 0):
        parts.append(f"exit={code}")
    return " | ".join(parts) or "unknown failure"


@celery_app.task(
    name="engine.tasks.auto_inference_if_needed",
    max_retries=1,
    default_retry_delay=60,
)
def auto_inference_if_needed() -> dict[str, Any]:
    """
    Celery Beat 定时任务：交易日 00:00 自动扫描并执行所有活跃策略的推理。

    逻辑：
    1. 获取所有处于 'running' 状态且绑定了策略的投资组合。
    2. 针对每个策略：
        a. 检查是否已完成推理。
        b. 尝试获取策略级分布式锁。
        c. 执行推理脚本。
    """
    from zoneinfo import ZoneInfo

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("auto_inference")  # T-P1-06 调度心跳
    from sqlalchemy import create_engine as sa_create_engine
    from sqlalchemy import text as sa_text
    from sqlalchemy.orm import sessionmaker as sa_sessionmaker
    from backend.shared.trading_calendar import calendar_service
    from backend.services.engine.inference.router_service import InferenceRouterService
    from backend.shared.model_registry import model_registry_service

    now_local = datetime.now(ZoneInfo("Asia/Shanghai"))

    # 确定特征日期 (data_trade_date) 和预测日期 (prediction_trade_date)
    # 如果开盘前运行，T 是上一个交易日，T+1 是今日
    # 如果开盘后运行，T 是今日，T+1 是下一个交易日
    if now_local.time() < datetime.strptime("09:30", "%H:%M").time():
        data_trade_date_obj = _run_async(
            calendar_service.prev_trading_day(
                market="SSE", trade_date=now_local.date(), tenant_id="default", user_id="*"
            )
        )
    else:
        data_trade_date_obj = now_local.date()

    data_trade_date = data_trade_date_obj.isoformat()
    prediction_trade_date_obj = _run_async(
        calendar_service.next_trading_day(
            market="SSE", trade_date=data_trade_date_obj, tenant_id="default", user_id="*"
        )
    )
    prediction_trade_date = prediction_trade_date_obj.isoformat()

    # 0. 排除非交易日
    try:
        is_td = _run_async(
            calendar_service.is_trading_day(
                market="SSE", trade_date=data_trade_date_obj, tenant_id="default", user_id="*"
            )
        )
        if not is_td:
            logger.info("[AutoInference] 非交易日，跳过。date=%s", data_trade_date)
            return {"status": "skipped", "reason": "not_a_trading_day"}
    except Exception as e:
        logger.warning("[AutoInference] 日历检查异常: %s", e)

    # 1. 数据库准备
    sync_db_url = str(os.getenv("DATABASE_URL", "")).strip()
    if "+asyncpg" in sync_db_url:
        sync_db_url = sync_db_url.replace("+asyncpg", "+psycopg2")
    if not sync_db_url or "postgresql" not in sync_db_url:
        # 降级
        sync_db_url = "postgresql+psycopg2://postgres:quantmind2026@quantmind-postgresql:5432/quantmind"

    sync_engine = sa_create_engine(sync_db_url, pool_pre_ping=True)
    SessionLimit = sa_sessionmaker(bind=sync_engine)
    db = SessionLimit()

    # 2. 扫描活跃策略 + 用户自动推理设置
    try:
        # 调度留痕表（自动任务可观测性）
        db.execute(
            sa_text(
                """
                CREATE TABLE IF NOT EXISTS qm_model_inference_dispatch_logs (
                  id BIGSERIAL PRIMARY KEY,
                  trigger_source TEXT NOT NULL,
                  tenant_id TEXT NOT NULL,
                  user_id TEXT NOT NULL,
                  strategy_id TEXT,
                  model_id TEXT,
                  data_trade_date DATE,
                  prediction_trade_date DATE,
                  status TEXT NOT NULL,
                  reason_code TEXT,
                  reason_detail TEXT,
                  run_id TEXT,
                  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
        )
        db.execute(
            sa_text(
                """
                CREATE INDEX IF NOT EXISTS idx_qm_inf_dispatch_owner_created
                  ON qm_model_inference_dispatch_logs (tenant_id, user_id, created_at DESC);
                """
            )
        )
        db.execute(
            sa_text(
                """
                CREATE INDEX IF NOT EXISTS idx_qm_inf_dispatch_status_created
                  ON qm_model_inference_dispatch_logs (status, created_at DESC);
                """
            )
        )
        db.commit()

        def _write_dispatch_log(
            *,
            tenant_id: str,
            user_id: str,
            strategy_id: str | None,
            model_id: str | None,
            status: str,
            reason_code: str | None = None,
            reason_detail: str | None = None,
            run_id: str | None = None,
        ) -> None:
            db.execute(
                sa_text(
                    """
                    INSERT INTO qm_model_inference_dispatch_logs (
                      trigger_source, tenant_id, user_id, strategy_id, model_id,
                      data_trade_date, prediction_trade_date,
                      status, reason_code, reason_detail, run_id, created_at
                    ) VALUES (
                      :trigger_source, :tenant_id, :user_id, :strategy_id, :model_id,
                      :data_trade_date, :prediction_trade_date,
                      :status, :reason_code, :reason_detail, :run_id, NOW()
                    )
                    """
                ),
                {
                    "trigger_source": "celery_auto_inference_if_needed",
                    "tenant_id": str(tenant_id or "default"),
                    "user_id": str(user_id or ""),
                    "strategy_id": strategy_id,
                    "model_id": model_id,
                    "data_trade_date": data_trade_date,
                    "prediction_trade_date": prediction_trade_date,
                    "status": status,
                    "reason_code": reason_code,
                    "reason_detail": reason_detail,
                    "run_id": run_id,
                },
            )
            db.commit()

        # 查询所有活跃且绑定了策略的组合
        active_portfolios = db.execute(
            sa_text(
                "SELECT id, tenant_id, user_id, strategy_id FROM portfolios "
                "WHERE run_status = 'running' AND strategy_id IS NOT NULL AND is_deleted = False"
            )
        ).all()

        # 查询用户手动开启的自动推理设置（enabled=True）
        auto_inference_settings = db.execute(
            sa_text(
                "SELECT tenant_id, user_id, model_id, schedule_time "
                "FROM qm_model_inference_settings "
                "WHERE enabled = TRUE"
            )
        ).all()

        # 总是包含一个系统级别的虚拟任务（全局默认模型）
        tasks = [
            {
                "tenant_id": "default",
                "user_id": "system",
                "strategy_id": "global",
                "model_id": None,
            }
        ]
        for p in active_portfolios:
            tasks.append(
                {
                    "tenant_id": p.tenant_id,
                    "user_id": str(p.user_id),
                    "strategy_id": str(p.strategy_id or "default"),
                    "model_id": None,
                }
            )

        # 添加用户自动推理设置任务
        for s in auto_inference_settings:
            tasks.append(
                {
                    "tenant_id": s.tenant_id,
                    "user_id": str(s.user_id),
                    "strategy_id": None,  # 用户级别推理，不绑定特定策略
                    "model_id": str(s.model_id),
                }
            )

        # 去重（同一 tenant_id + user_id 可能同时出现在 portfolios 和 settings 中）
        seen = set()
        unique_tasks = []
        for t in tasks:
            key = (
                t["tenant_id"],
                t["user_id"],
                t.get("strategy_id"),
                t.get("model_id"),
            )
            if key not in seen:
                seen.add(key)
                unique_tasks.append(t)
        tasks = unique_tasks

        logger.info(
            "[AutoInference] 发现需检查的任务总数: %d (活跃策略=%d, 自动推理设置=%d)",
            len(tasks),
            len(active_portfolios),
            len(auto_inference_settings),
        )

        results = []
        redis = None
        try:
            from backend.shared.redis_sentinel_client import get_redis_sentinel_client

            redis = get_redis_sentinel_client()
        except:
            pass

        router_service = InferenceRouterService()

        # 3. 依次执行
        for task in tasks:
            tid = task["tenant_id"]
            uid = task["user_id"]
            sid = task.get("strategy_id")
            mid = task.get("model_id")

            # 解析本次实际要跑的模型：settings 任务自带 model_id，策略/全局任务靠
            # 策略绑定或用户默认模型解析。解析结果既用于下面的「当日已完成」判定，
            # 也原样传给 run_daily_inference_script，避免两处各解析一次跑出两个模型。
            resolved_model = None
            effective_mid = mid
            try:
                resolved_model = model_registry_service.resolve_effective_model_sync(
                    tenant_id=str(tid),
                    user_id=str(uid),
                    strategy_id=None if sid in (None, "global") else str(sid),
                    model_id=mid,
                )
                effective_mid = (
                    str(resolved_model.get("effective_model_id") or "") or mid
                )
            except Exception as exc:  # noqa: BLE001
                # 解析失败不拦路：退回「无模型维度」的旧判定，执行侧自己会再解析一次。
                # 这里静默降级会掩盖配置错误，所以必须留痕。
                logger.warning(
                    "[AutoInference] 模型解析失败，本次按无模型维度判重: tid=%s uid=%s mid=%s err=%s",
                    tid,
                    uid,
                    mid,
                    exc,
                )
                resolved_model = None

            # 全局任务（model_id=None）落到 production 模型目录；生产目录未配置
            # 推理脚本时，每天 08:00 都会派发一次注定失败的 run（实测 2026-10-30
            # `/app/models/production/inference.py` 不存在）。未配置就不派发，
            # 记 skipped 而不是 failed——「没配生产模型」不是执行故障。
            if sid == "global" and not mid and not (
                resolved_model and resolved_model.get("effective_model_id")
            ):
                if not _production_inference_available():
                    prod_dir = os.getenv("MODELS_PRODUCTION", "/app/models/production")
                    _write_dispatch_log(
                        tenant_id=tid,
                        user_id=uid,
                        strategy_id=sid,
                        model_id=None,
                        status="skipped",
                        reason_code="NO_PRODUCTION_MODEL",
                        reason_detail=(
                            f"production 模型目录未配置推理脚本: {prod_dir}"
                        ),
                    )
                    continue

            # 检查当日是否已完成 (DB 记录)，按模型维度 —— 口径见 _already_done_probe_sql
            exists_params: dict[str, Any] = {
                "d": prediction_trade_date,
                "tid": tid,
                "uid": uid,
            }
            if effective_mid:
                exists_params["mid"] = effective_mid
            exists = db.execute(
                sa_text(_already_done_probe_sql(effective_mid)), exists_params
            ).first()

            if exists:
                _write_dispatch_log(
                    tenant_id=tid,
                    user_id=uid,
                    strategy_id=sid,
                    # 解析出来的模型也要落到日志里，否则 settings 任务的 None
                    # 会让「到底哪个模型被跳过」无从查起
                    model_id=mid or effective_mid,
                    status="skipped",
                    reason_code="ALREADY_DONE",
                    reason_detail=(
                        "engine_feature_runs already has signal_ready record "
                        f"for target trade date (model={effective_mid or 'any'})"
                    ),
                )
                continue

            # 尝试获取锁（T-P1-02：token 语义，释放走 CAS 属主校验）
            from backend.shared.inference_lock import LOCK_KEY_PREFIX as _LOCK_PREFIX

            lock_scope = f"{tid}:{uid}:{sid or mid or 'default'}"
            lock_key = f"{_LOCK_PREFIX}:{lock_scope}:{prediction_trade_date}"
            lock_token = _try_acquire_strategy_lock(
                lock_scope, prediction_trade_date, "celery_auto"
            )
            if not lock_token:
                logger.info("[AutoInference] 任务锁冲突，跳过: tid=%s uid=%s", tid, uid)
                _write_dispatch_log(
                    tenant_id=tid,
                    user_id=uid,
                    strategy_id=sid,
                    model_id=mid,
                    status="skipped",
                    reason_code="LOCK_HELD",
                    reason_detail=f"lock scope conflict: {lock_scope}",
                )
                continue

            try:
                logger.info(
                    "[AutoInference] 正在执行任务: tenant=%s user=%s strategy=%s model=%s",
                    tid,
                    uid,
                    sid,
                    mid,
                )
                exec_res = router_service.run_daily_inference_script(
                    date=data_trade_date,
                    tenant_id=tid,
                    user_id=uid,
                    strategy_id=None if sid == "global" else sid,
                    model_id=mid,
                    resolved_model=resolved_model,
                    redis_client=redis,
                )
                results.append(
                    {
                        "tenant_id": tid,
                        "user_id": uid,
                        "success": exec_res.success,
                        "run_id": exec_res.run_id,
                    }
                )
                _write_dispatch_log(
                    tenant_id=tid,
                    user_id=uid,
                    strategy_id=sid,
                    model_id=mid,
                    status="success" if exec_res.success else "failed",
                    reason_code=None if exec_res.success else "EXECUTION_FAILED",
                    reason_detail=(
                        None if exec_res.success else _failure_detail(exec_res)
                    ),
                    run_id=getattr(exec_res, "run_id", None),
                )
            except Exception as task_exc:
                _write_dispatch_log(
                    tenant_id=tid,
                    user_id=uid,
                    strategy_id=sid,
                    model_id=mid,
                    status="failed",
                    reason_code="EXCEPTION",
                    reason_detail=str(task_exc),
                    run_id=None,
                )
                raise
            finally:
                # 释放锁（T-P1-02：CAS 属主校验；Redis 不可用/锁已过期则 no-op）
                if lock_token and lock_token != _LOCK_DEGRADED_TOKEN:
                    try:
                        from backend.shared.inference_lock import release

                        release_redis = redis
                        if release_redis is None:
                            from backend.shared.redis_sentinel_client import (
                                get_redis_sentinel_client,
                            )

                            release_redis = get_redis_sentinel_client()
                        release(release_redis, lock_key, lock_token)
                    except Exception as rel_exc:  # noqa: BLE001
                        logger.warning(
                            "[InferenceLock] 释放锁失败（TTL 兜底）: %s", rel_exc
                        )

        return {
            "status": "completed",
            "date": prediction_trade_date,
            "processed_count": len(results),
            "details": results,
        }
    except Exception as e:
        logger.exception("[AutoInference] 扫描/执行任务异常: %s", e)
        return {"status": "failed", "error": str(e)}
    finally:
        db.close()


@celery_app.task(
    bind=True,
    name="engine.tasks.run_strategy_backtest_loop",
    max_retries=0,
)
def run_strategy_backtest_loop(
    self, task_id: str, request_payload: dict[str, Any]
) -> dict[str, Any]:
    """Celery 任务：执行策略-回测闭环。"""
    logger.info(
        "Strategy-backtest loop Celery task started: task_id=%s celery_id=%s",
        task_id,
        self.request.id,
    )

    async def _run() -> dict[str, Any]:
        from backend.services.engine.ai_strategy.api.routes.strategy_backtest_loop import (
            StrategyBacktestLoopRequest,
        )
        from backend.services.engine.ai_strategy.shared.ai_providers import (
            ComplexityLevel,
            StrategyRequest,
            StrategyType,
        )
        from backend.services.engine.ai_strategy.shared.market_data import (
            MarketDataService,
        )
        from backend.services.engine.ai_strategy.shared.strategy_backtest_loop import (
            LoopConfig,
            StrategyBacktestLoop,
        )

        persistence = StrategyLoopPersistence()
        await persistence.ensure_tables()
        await persistence.update_task(
            task_id=task_id,
            status="running",
            updated_at=datetime.now(),
        )

        request = StrategyBacktestLoopRequest(**request_payload)

        def _progress_callback(
            iteration: int, stage: Any, progress: float, best_score: float
        ) -> None:
            self.update_state(
                state="STARTED",
                meta={
                    "current_iteration": int(iteration),
                    "total_iterations": int(request.max_iterations),
                    "current_stage": getattr(stage, "value", str(stage)),
                    "progress_percentage": float(progress * 100),
                    "best_score": float(best_score),
                    "errors": [],
                },
            )

        loop_config = LoopConfig(
            max_iterations=request.max_iterations,
            backtest_period=request.backtest_period,
            initial_capital=request.initial_capital,
            risk_tolerance=request.risk_tolerance,
        )
        strategy_request = StrategyRequest(
            prompt=request.prompt,
            strategy_type=(
                StrategyType(request.strategy_type) if request.strategy_type else None
            ),
            complexity_level=ComplexityLevel(request.complexity_level),
            target_assets=request.target_assets,
            timeframe=request.timeframe,
            risk_tolerance=request.risk_tolerance,
            backtest_period=request.backtest_period,
            custom_requirements=request.custom_requirements,
        )

        market_data_service = MarketDataService()
        end_date = datetime.now()
        start_date = end_date - timedelta(days=730)
        market_data = await market_data_service.get_market_data(
            symbols=request.target_assets or ["SZ000001"],
            start_date=start_date,
            end_date=end_date,
            timeframe=request.timeframe,
        )

        loop_manager = StrategyBacktestLoop(loop_config)
        result = await loop_manager.run_loop(
            strategy_request, market_data, progress_callback=_progress_callback
        )

        best_strategy = {}
        performance_metrics = {}
        best_score = 0.0
        if result.best_iteration:
            best_score = float(
                getattr(result.best_iteration, "performance_score", 0.0) or 0.0
            )
            if getattr(result.best_iteration, "strategy_response", None):
                best_strategy = result.best_iteration.strategy_response.to_dict()
            if getattr(result.best_iteration, "backtest_result", None):
                performance_metrics = (
                    result.best_iteration.backtest_result.performance_metrics or {}
                )

        all_iterations = []
        for iteration in result.all_iterations:
            all_iterations.append(
                {
                    "iteration": iteration.iteration,
                    "stage": iteration.stage.value,
                    "performance_score": iteration.performance_score,
                    "improvement": iteration.improvement,
                    "execution_time": iteration.execution_time,
                    "errors": iteration.errors,
                }
            )

        # 在进入数据库持久化之前，报告 99% 进度，告知前端正在保存结果
        self.update_state(
            state="STARTED",
            meta={
                "current_iteration": int(result.total_iterations),
                "total_iterations": int(result.total_iterations),
                "current_stage": "persistence",
                "progress_percentage": 99.0,
                "best_score": best_score,
                "errors": [],
            },
        )

        payload = {
            "task_id": task_id,
            "success": bool(result.success),
            "total_iterations": int(result.total_iterations),
            "best_strategy": best_strategy,
            "performance_metrics": performance_metrics,
            "learning_insights": dict(result.learning_insights or {}),
            "execution_time": float(result.total_time),
            "all_iterations": all_iterations,
            "best_score": best_score,
        }
        await persistence.update_task(
            task_id=task_id,
            status="completed",
            updated_at=datetime.now(),
            result_payload=payload,
        )
        return payload

    owner_user_id = request_payload.get("_owner_user_id")
    if not owner_user_id:
        raise RuntimeError("missing owner identity for strategy loop task")
    try:
        return _run_async(_run())
    except Exception as exc:
        persistence = StrategyLoopPersistence()
        _run_async(persistence.ensure_tables())
        _run_async(
            persistence.update_task(
                task_id=task_id,
                status="failed",
                updated_at=datetime.now(),
                error_message=str(exc),
            )
        )
        raise


@celery_app.task(
    name="engine.tasks.sync_stock_daily_latest_task",
    max_retries=0,
)
def sync_stock_daily_latest_task(
    target_date: str | None = None, max_symbols: int = 0, apply: bool = True
) -> dict[str, Any]:
    """
    [已废弃] 数据现由官方服务器统一推送，不再需要本地 Baostock 同步。

    返回 ``status="deprecated"`` 而**不带 ``success``**：此前恒返回
    ``success: True``，任何按 success 判绿的调度/健康检查都会看到「同步成功」，
    实际一行数据都没同步（2026-12-03 复核）。
    """
    logger.warning("[SyncTask] 该任务已废弃，数据由官方服务器统一推送，未执行任何同步")
    return {
        "status": "deprecated",
        "message": "数据同步任务已废弃，数据由官方服务器统一推送",
        "deprecated": True,
    }


@celery_app.task(name="engine.tasks.get_data_status_task")
def get_data_status_task(market: str = "a_share") -> dict[str, Any]:
    """
    Celery 任务：扫描指定市场的 Qlib 数据与 feature snapshot 状态并写入 Redis 缓存。

    与 API 端 `/admin/models/data-status` 共用 `scan_data_status`，
    避免双方扫描逻辑/缓存 key 漂移。

    交易日通过 `resolve_trade_date_sync` 同步解析（exchange_calendars），
    避免在 Celery worker 内通过 asyncio.run() 跑 calendar_service 时与主
    API 的 asyncpg 池绑定到不同事件循环的冲突。
    """
    import asyncio
    import json

    from backend.services.api.routers.admin.data_status_scanner import (
        resolve_trade_date_sync,
        scan_data_status,
    )

    trade_date = resolve_trade_date_sync(market)

    coro = scan_data_status(
        market=market,
        tenant_id="default",
        user_id="admin",
        trade_date=trade_date,
    )
    try:
        result = asyncio.run(coro)
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(coro)
        finally:
            loop.close()

    try:
        redis = get_redis_sentinel_client()
        redis.set(
            f"qm:admin:data_status:{market}",
            json.dumps(result),
            ex=300,
        )
    except Exception as e:
        logger.warning("Failed to cache data status to Redis: %s", e)

    return result


@celery_app.task(name="engine.tasks.warmup_stock_latest_cache")
def warmup_stock_latest_cache_task():
    """Celery 任务：预热 stock_daily_latest 表的 Redis 缓存。"""
    from backend.shared.market_data.stock_daily_latest_cache import stock_latest_cache
    import asyncio

    logger.info("[CacheWarmup] 正在启动 stock_daily_latest 缓存预热...")
    try:
        # 由于当前环境可能在同步的 Celery worker 中运行，使用 asyncio.run 或直接调用
        count = asyncio.run(stock_latest_cache.warmup_cache())
        logger.info(f"[CacheWarmup] 预热完成，共缓存 {count} 只股票行情。")
        return {"status": "success", "count": count}
    except Exception as e:
        logger.error(f"[CacheWarmup] 预热失败: {e}")
        return {"status": "failed", "error": str(e)}


# ============================================================
# 资讯 enrichment：股票/行业/事件标签 + 情感分
# ============================================================

@celery_app.task(name="engine.tasks.news_enrich_recent", bind=True, ignore_result=True)
def news_enrich_recent_task(self, limit: int = 200) -> dict[str, Any]:
    """每分钟扫描 Huntly 最近 N 篇文章，对未 enrich 的写入 news_article_enrichment。

    幂等：huntly_page_id 是主键 + model_version 不变则跳过。
    """
    from backend.services.api.news import run_enrichment_batch

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("news_enrich")  # T-P1-06 调度心跳
    try:
        n = run_enrichment_batch(limit=limit)
        logger.info("[NewsEnrich] 完成: %d 篇新写入", n)
        return {"status": "success", "written": n}
    except Exception as e:
        logger.error("[NewsEnrich] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.news_matcher_reload", ignore_result=True)
def news_matcher_reload_task() -> dict[str, Any]:
    """每 10 分钟重载 stock_aliases / finance_lexicon 自动机，
    让管理员在 SQL 里新增的词条尽快生效。"""
    from backend.services.api.news import get_matcher

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("news_matcher")  # T-P1-06 调度心跳
    try:
        m = get_matcher(force_reload=True)
        return {"status": "success", "aliases": m.alias_count, "lex": m.lex_count}
    except Exception as e:
        logger.error("[NewsMatcherReload] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.news_tag_rollup", ignore_result=True)
def news_tag_rollup_task(days: int = 20) -> dict[str, Any]:
    """近 N 天新闻标签汇总（通道 B）：候选列表的新闻利空/利好标注来源。

    **半小时一跑而不是日频**：产物要服务「推送下单前的风险排除」，隔夜才算一次
    的话，早上刚出的立案调查要等到第二天才会拦住股票。单轮实测约 5s
    （增量只补新 id），代价可忽略；任务自带单实例锁，重叠不会互相删行。
    """
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("news_tag_rollup")
    try:
        from backend.scripts.news_tag_rollup import run as _rollup

        code = asyncio.run(_rollup(int(days), quiet=True))
        return {"status": "success" if code == 0 else "failed", "exit_code": code}
    except Exception as e:
        logger.exception("[NewsTagRollup] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.news_feature_build", ignore_result=True)
def news_feature_build_task(
    markets: str = "CN,HK,US,FUTURES", days: int = 5
) -> dict[str, Any]:
    """新闻 → 个股日频特征（P0 旁路）。

    只写 ``news_stock_daily`` / ``6_ml_datasets/news_factors``，不碰
    ``news_brief`` / ``news_fast_risk`` / 决策轮；空市场（HK/FUTURES 常见）
    允许 0 行，返回 success 而不是 failed。
    """
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("news_feature_build")
    try:
        from backend.scripts.news_feature_build import run_all
        from backend.scripts.news_feature_materialize import materialize

        market_list = [m.strip().upper() for m in str(markets).split(",") if m.strip()]
        code = run_all(market_list, days=int(days), quiet=True)
        # PG 是审计/增量源，模型实际读的是 6_ml_datasets/news_factors；
        # 任务收尾必须物化，否则 parquet 永远停在手工跑过的那天。
        for mk in market_list:
            try:
                materialize(mk, last=int(days))
            except Exception:  # noqa: BLE001 - 单市场物化失败不阻断其他市场
                logger.exception("[NewsFeatureBuild] %s 物化失败", mk)
                code |= 1
        return {
            "status": "success" if code == 0 else "failed",
            "exit_code": code,
            "markets": market_list,
        }
    except Exception as e:  # noqa: BLE001 - 任务边界，记录后返回失败
        logger.exception("[NewsFeatureBuild] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.news_event_build", ignore_result=True)
def news_event_build_task(
    markets: str = "CN", days: int = 7
) -> dict[str, Any]:
    """新闻事件/信号 producer（P1 影子）。

    只写 ``news_event`` / ``news_event_article`` / ``news_event_entity`` /
    ``news_signal``；不写决策日志、不影响 ``news_brief`` / 决策轮。
    """
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("news_event_build")
    try:
        from backend.scripts.news_event_build import run_all

        market_list = [m.strip().upper() for m in str(markets).split(",") if m.strip()]
        code = run_all(market_list, days=int(days), quiet=True)
        return {
            "status": "success" if code == 0 else "failed",
            "exit_code": code,
            "markets": market_list,
        }
    except Exception as e:  # noqa: BLE001
        logger.exception("[NewsEventBuild] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.daily_data_sync", max_retries=0, bind=True)
def daily_data_sync_task(
    self,
    market: str = "A",
    symbols: str = "",
    incremental: bool = True,
    calibrate: bool = True,
    skip_pg: bool = False,
) -> dict[str, Any]:
    """
    Celery Beat 每日 22:30 自动增量同步全市场数据。

    A 股：QuantDB SDK → parquet → Qlib 缓存（单源，PG 填充可跳过）
    HK/US/crypto：investment_data → baostock → akshare → eltdx 多源聚合
    使用 Redis 分布式锁防止并发执行。
    """
    import redis as _redis

    lock_key = "quantmind:daily_sync:lock"
    lock_ttl = 3600  # 1 小时自动过期
    try:
        rds = _redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0"), socket_timeout=2)
        acquired = rds.set(lock_key, self.request.id, nx=True, ex=lock_ttl)
        if not acquired:
            running_id = rds.get(lock_key)
            logger.warning("[DailySync] 已有任务在运行 (task_id=%s)，跳过", running_id)
            return {"status": "skipped", "reason": f"已有同步任务在运行: {running_id}"}
    except Exception as lock_exc:
        logger.warning("[DailySync] Redis 锁获取失败，继续执行: %s", lock_exc)

    logger.info("[DailySync] 开始: market=%s incremental=%s symbols=%s", market, incremental, symbols[:100])
    try:
        sym_list = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None

        if market.upper() == "A":
            from backend.scripts.quantdb_daily_sync import run_daily_sync
            from backend.shared.quantdb_sync_jobs import new_celery_job, celery_progress_cb, upsert_job, _now_iso

            job = new_celery_job(with_pg=not skip_pg)
            job_id = job["job_id"]
            logger.info("[DailySync] 创建 Redis 同步任务 %s", job_id)

            result = run_daily_sync(skip_pg=skip_pg, progress_cb=celery_progress_cb(job_id))
            upsert_job(job_id, status="completed", stage="done", finished_at=_now_iso())
            logger.info(
                "[DailySync] QuantDB 完成: parquet=%s pg_rows=%s qlib=%s",
                (result.get("parquet") or {}).get("total_downloaded"),
                (result.get("pg_fill") or {}).get("rows"),
                (result.get("qlib_cache") or {}).get("status"),
            )
            logger.info(
                "[DailySync] QuantDB 完成: parquet=%s pg_rows=%s qlib=%s",
                (result.get("parquet") or {}).get("total_downloaded"),
                (result.get("pg_fill") or {}).get("rows"),
                (result.get("qlib_cache") or {}).get("status"),
            )
            return result

        from backend.scripts.daily_data_sync import run_sync

        result = run_sync(
            market=market,
            symbols=sym_list,
            incremental=incremental,
            update_qlib=True,
            calibrate=calibrate,
        )
        logger.info(
            "[DailySync] 完成: inv=%d bs=%d ak=%d eltdx=%d errors=%d",
            result.get("investment_data_synced", 0),
            result.get("baostock_synced", 0),
            result.get("akshare_synced", 0),
            result.get("eltdx_synced", 0),
            len(result.get("errors", [])),
        )
        return result
    except Exception as e:
        logger.exception("[DailySync] 失败: %s", e)
        raise
    finally:
        try:
            rds.delete(lock_key)
        except Exception:
            pass


@celery_app.task(name="engine.tasks.update_qlib_cache", max_retries=0, bind=True)
def update_qlib_cache_task(self) -> dict[str, Any]:
    """独立增量更新 Qlib 缓存（不依赖完整每日同步）。

    从 QuantDB parquet 增量生成 Qlib 二进制缓存。即使主同步任务因
    PG 填充等环节超时被杀，此任务也能保证 Qlib 数据跟进最新交易日。
    """
    try:
        from backend.services.engine.qlib_data_builder import ensure_qlib_cache

        provider = ensure_qlib_cache("/data/quantdb")
        logger.info("[QlibCache] 更新完成: %s", provider)
        return {"status": "ok", "provider_uri": provider}
    except Exception as exc:
        logger.exception("[QlibCache] 更新失败: %s", exc)
        return {"status": "error", "reason": str(exc)}


# ---------------------------------------------------------------------------
# Strategy Lab daily scan (Day 16)
# ---------------------------------------------------------------------------
@celery_app.task(name="engine.tasks.feature_snapshot", max_retries=1, default_retry_delay=120, bind=True)
def feature_snapshot_task(self, year: int = 0) -> dict[str, Any]:
    """Legacy compatibility task; new models read raw QuantDB factors directly."""
    from datetime import date as _date

    target_year = year if year > 0 else _date.today().year
    if os.getenv("QM_ENABLE_LEGACY_FEATURE_SNAPSHOT", "").lower() not in {"1", "true", "yes"}:
        return {
            "status": "skipped", "year": target_year,
            "reason": "direct QuantDB factor reader is active; legacy snapshot generation disabled",
        }
    logger.info("[FeatureSnapshot] 开始: year=%d task_id=%s", target_year, self.request.id)

    try:
        from backend.scripts.generate_feature_snapshots import _build_snapshot

        result = _build_snapshot(target_year)
        if result is None:
            logger.warning("[FeatureSnapshot] %d 年无数据，跳过", target_year)
            return {"status": "skipped", "year": target_year, "reason": "no_data"}

        logger.info(
            "[FeatureSnapshot] 完成: year=%d rows=%s symbols=%s",
            target_year,
            result.get("row_count"),
            result.get("symbol_count"),
        )
        return {"status": "success", **result}

    except Exception as e:
        logger.exception("[FeatureSnapshot] 失败: %s", e)
        raise


@celery_app.task(name="engine.tasks.strategy_lab_daily_scan")
def strategy_lab_daily_scan(lookback_days: int = 7) -> dict[str, Any]:
    """Run all watched Strategy Lab scripts and persist today's signals."""
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("strategy_lab_scan")  # T-P1-06 调度心跳
    try:
        from backend.services.engine.strategy_lab.cron.daily_scan import run_daily_scan

        return run_daily_scan(lookback_days=lookback_days)
    except Exception as e:
        logger.exception("[StrategyLabScan] failed")
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.backfill_inference_quality")
def backfill_inference_quality(horizon_days: int = 5, limit: int = 500) -> dict[str, Any]:
    """回填推理质量：为已完成推理但无 quality 记录、且已过收益兑现期的模型算真实 IC。

    滞后 horizon_days 天执行（需等未来收益兑现）。扫描 qm_model_inference_runs 中
    data_trade_date <= 当前- horizon 且未在 qm_model_inference_quality 的日期。
    """
    from datetime import timedelta

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("backfill_quality")  # T-P1-06 调度心跳
    from sqlalchemy import text
    from backend.services.engine.inference.inference_quality_backfill import (
        inference_quality_backfill,
    )

    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=horizon_days)).date()
        async def _scan_and_backfill():
            await inference_quality_backfill.ensure_tables()
            async with get_session(read_only=True) as session:
                rows = (
                    await session.execute(
                        text(
                            """
                            SELECT DISTINCT r.tenant_id, r.user_id, r.model_id,
                                   r.data_trade_date,
                                   COALESCE(m.metadata_json->>'market', 'CN') AS market
                            FROM qm_model_inference_runs r
                            LEFT JOIN qm_user_models m
                              ON m.tenant_id = r.tenant_id
                             AND m.user_id = r.user_id
                             AND m.model_id = r.model_id
                            WHERE r.status = 'completed'
                              AND r.signals_count > 0
                              AND r.data_trade_date <= :cutoff
                              AND NOT EXISTS (
                                  SELECT 1 FROM qm_model_inference_quality q
                                  WHERE q.model_id = r.model_id AND q.trade_date = r.data_trade_date
                              )
                            ORDER BY r.data_trade_date DESC
                            LIMIT :limit
                            """
                        ),
                        {"cutoff": cutoff, "limit": int(limit)},
                    )
                ).mappings().all()
            results = []
            for row in rows:
                # P0-2：按模型注册表的 market 回填（旧实现硬编码 CN，
                # HK/US 模型的快照路径永不生效 → 质量行从未落库）
                res = await inference_quality_backfill.backfill_date(
                    tenant_id=row["tenant_id"], user_id=row["user_id"], model_id=row["model_id"],
                    trade_date=str(row["data_trade_date"])[:10],
                    market=str(row.get("market") or "CN"), horizon=horizon_days,
                )
                results.append(res)
            ok = [r for r in results if r.get("status") == "ok"]
            return {
                "status": "completed",
                "scanned": len(rows),
                "ok": len(ok),
                "samples": results[:5],
            }

        loop = asyncio.new_event_loop()
        try:
            return asyncio.run(_scan_and_backfill())
        finally:
            loop.close()
    except Exception as e:
        logger.exception("[QualityBackfill] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


# ---------------------------------------------------------------------------
# 模型推理成绩单（滚动 1 个月：胜率 / 收益 / 准确性 / 权重，2026-11-18）
# ---------------------------------------------------------------------------
@celery_app.task(name="engine.tasks.model_scorecard_refresh")
def model_scorecard_refresh(as_of: str | None = None, top_k: int = 20) -> dict[str, Any]:
    """重算模型成绩单：已成熟批次（T+1 开盘→T+1+N 收盘）+ 滚动 22 批次 + 同组权重。

    盘后 16:45 与次日 02:40 各跑一次：前者算「昨天到期」的批次，后者等
    QuantDB 当日日线同步完成后补算「今天到期」的批次（任务幂等，重复跑只更新）。
    """
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("model_scorecard")
    try:
        from datetime import date as _date

        from backend.services.engine.inference.model_scorecard import refresh_all

        target = _date.fromisoformat(str(as_of)[:10]) if as_of else None
        return {
            "status": "completed",
            **_run_async(refresh_all(target, top_k=int(top_k))),
        }
    except Exception as e:  # noqa: BLE001 任务失败如实上报，不吞
        logger.exception("[Scorecard] 失败")
        return {"status": "failed", "error": str(e)}


# ---------------------------------------------------------------------------
# 市场状态日更持久化（P3 · 设计 §6.2）
# ---------------------------------------------------------------------------
@celery_app.task(name="engine.tasks.regime_daily_persist")
def regime_daily_persist(markets: list[str] | None = None) -> dict[str, Any]:
    """市场状态日更：指数历史 → ``qm_regime_daily``（生效日口径，历史行冻结）。

    每次重算各市场尾部 ``TAIL_EFFECTIVE_DATES`` 个生效日（吸收迟到数据），
    写入口径与选择逻辑全在 ``backend/services/engine/regime_persist.py``——
    本任务只负责「按日跑一次 + 心跳」。表外市场诚实拒绝（计入摘要），
    拒绝是设计不是故障；单市场取数/写库失败也如实进摘要。
    """
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("regime_persist")
    try:
        from backend.services.engine.regime_persist import DEFAULT_MARKETS, persist_all

        summaries = _run_async(
            persist_all(tuple(markets) if markets else DEFAULT_MARKETS)
        )
        return {"status": "ok", "summaries": summaries}
    except Exception as e:  # noqa: BLE001
        logger.exception("[RegimePersist] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


# ---------------------------------------------------------------------------
# 执行损耗 TCA 日读数（P1.6）
# ---------------------------------------------------------------------------
@celery_app.task(name="engine.tasks.tca_daily_report")
def tca_daily_report(days: int = 30, tenant_id: str = "default") -> dict[str, Any]:
    """执行损耗 TCA 日读数：取数 → 组装 → 落 ``data/reports/tca/{date}_tca.{json,md}``。

    为什么是**日频快照**而不是"每天算当天"：``days`` 是滚动窗口（默认 30 天），
    所以每份文件都能回答"最近一个月执行得怎么样"，而文件名给的是产出日。同一份
    报告连着几天一模一样是正常的（昨天没有新成交），**不要**因此以为任务没跑——
    看心跳（``schedule_ctl.py list`` 的 ``tca_report`` 行）。

    薄样本**不算失败**：样本 < ``MIN_SAMPLE`` 时返回 ``attention=True``（与 CLI 的
    退出码 1 同义）——"还没攒够"和"算错了"是两件事，混成一个失败率会让真正的故障
    被淹没在噪声里。

    取数口径（基准价、路径识别、已知边界）全在 ``backend/scripts/tca_report.py``，
    本任务只负责"按日跑一次并落盘"，不复制任何判读逻辑。
    """
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("tca_report")  # T-P1-06 调度心跳
    try:
        from backend.scripts.tca_report import (
            DEFAULT_DAYS,
            ENV_ACCOUNT_USER,
            MIN_SAMPLE,
            collect,
            reports_dir,
            write_report,
        )
        from backend.shared.simulation_account_keys import resolve_db_account_user

        user_id = resolve_db_account_user(ENV_ACCOUNT_USER)
        window_days = int(days) if days is not None else DEFAULT_DAYS
        rep = asyncio.run(
            collect(days=window_days, tenant_id=tenant_id, user_id=user_id)
        )
        json_path, md_path = write_report(
            rep, reports_dir(), stamp=str(rep["generated"])[:10]
        )
        sample_n = int((rep.get("sample") or {}).get("n") or 0)
        summary = {
            "status": "success",
            "days": window_days,
            "user_id": user_id,
            "window": rep.get("window"),
            "n_orders": rep.get("n_orders"),
            "n_priced": rep.get("n_priced"),
            "n_unpriced": rep.get("n_unpriced"),
            "n_zero_fill": rep.get("n_zero_fill"),
            "slip_bps_w": (rep.get("sample") or {}).get("slip_bps_w"),
            "attention": sample_n < MIN_SAMPLE,
            "json": str(json_path),
            "md": str(md_path),
        }
        logger.info(
            "[TCA] 报告完成: 委托 %s · 可定价 %s · 不可定价 %s%s",
            summary["n_orders"],
            summary["n_priced"],
            summary["n_unpriced"],
            "（样本不足，仅供参考）" if summary["attention"] else "",
        )
        return summary
    except Exception as e:  # noqa: BLE001 —— 读数面故障不许把 celery 打崩
        logger.exception("[TCA] 报告失败: %s", e)
        return {"status": "failed", "error": str(e)}


# ---------------------------------------------------------------------------
# 市场定时同步调度（前端每市场配置 HH:MM，beat 每分钟派发检查）
# ---------------------------------------------------------------------------
def _record_skip_ledger(out: dict[str, Any]) -> None:
    """把一次派发 tick 的 ``skipped``/``dispatched`` 落 P2-5 跳发台账（db0）。

    台账是值班摘要（P2-5）回答「今天哪些市场被跳过、为什么」的唯一持久面——
    beat 任务的返回值进 celery result backend，没有常态读者（见
    ``backend/shared/scheduler_skip_ledger.py`` 模块头）。幂等最新态：重复
    skip 只覆盖原因；已派发市场清残留。失败段（status=failed）跳过——
    「派发检查本身炸了」不是「日历门跳过」，混进台账是两回事。

    本函数只负责写；best-effort 由调用方兜（台账故障不许拖垮派发）。
    """
    import redis as _redis_lib

    from backend.shared.scheduler_skip_ledger import clear_skips, record_skips

    client = _redis_lib.from_url(
        os.getenv("REDIS_URL", "redis://redis:6379/0"),
        socket_timeout=2,
        decode_responses=True,
    )
    day = datetime.now().date()
    try:
        for job, segment in (
            ("market_sync", out),
            ("factor_fill", out.get("factor_fill") or {}),
        ):
            if not isinstance(segment, dict) or segment.get("status") == "failed":
                continue
            record_skips(client, day=day, job=job, skipped=segment.get("skipped") or {})
            clear_skips(
                client, day=day, job=job, dispatched=segment.get("dispatched") or []
            )
    finally:
        client.close()


@celery_app.task(name="engine.tasks.dispatch_market_sync")
def dispatch_market_sync() -> dict[str, Any]:
    """每分钟检查各市场定时同步/因子填充配置，到点派发任务。"""
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("market_sync_dispatch")  # T-P1-06 调度心跳
    out: dict[str, Any] = {}
    try:
        from backend.services.engine.tasks.market_sync_scheduler import dispatch_due_syncs

        out.update(dispatch_due_syncs())
    except Exception as e:
        logger.exception("[SyncSchedule] 派发检查失败: %s", e)
        out.update({"status": "failed", "error": str(e)})
    # 因子填充独立调度：与上游同步各自隔离，一段失败不影响另一段检查
    try:
        from backend.services.engine.tasks.factor_fill_scheduler import (
            dispatch_due_factor_fills,
        )

        out["factor_fill"] = dispatch_due_factor_fills()
    except Exception as e:
        logger.exception("[FactorFill] 派发检查失败: %s", e)
        out["factor_fill"] = {"status": "failed", "error": str(e)}
    # P2-5 跳发台账：返回值没有常态读者，跳发事实必须落持久面（值班摘要取数）
    try:
        _record_skip_ledger(out)
    except Exception as e:  # noqa: BLE001 - 台账故障不影响派发结果本身
        logger.warning("[SyncSchedule] 跳发台账写入失败（不影响派发）: %s", e)
    return out


# ---------------------------------------------------------------------------
# 滚动重训调度（P1：beat 每分钟 tick，读 Redis 配置 → HTTP POST 内部端点；
# 真正的训练提交在 API 进程 —— celery worker 无 docker.sock）
# ---------------------------------------------------------------------------
@celery_app.task(name="engine.tasks.dispatch_retrain")
def dispatch_retrain() -> dict[str, Any]:
    """每分钟检查各市场滚动重训调度，到点派发（mark-after-dispatch，见调度器模块）。

    心跳**每 tick 都写**（不是只在派发成功时）：C07 按心跳新鲜度判活，月度任务
    若只在 2xx 那一刻写一次 1800s 心跳，一个月里有 29 天会被误报 stale。
    """
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("retrain_dispatch")
    try:
        from backend.services.engine.tasks.retrain_scheduler import (
            dispatch_due_retrains,
        )

        return dispatch_due_retrains()
    except Exception as e:
        logger.exception("[RetrainSchedule] 派发检查失败: %s", e)
        return {"status": "failed", "error": str(e)}


# ---------------------------------------------------------------------------
# 融合模型权重周期刷新（P2-4；设计《机构级模型融合》§7）：每日 22:30 扫全部
# 融合模型 → 成员近窗 IC → 权重引擎重算 → 防抖（< 0.02 不落盘）后原子写
# weight_snapshot.json。心跳每 tick 都写（C07 判活）；单模型失败隔离在
# fusion_refresh 模块内（errors 桶），任务层只兜整体异常。
# ---------------------------------------------------------------------------
@celery_app.task(name="engine.tasks.refresh_fusion_weights")
def refresh_fusion_weights_task() -> dict[str, Any]:
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("fusion_refresh")
    try:
        from backend.services.engine.inference.fusion_refresh import (
            refresh_fusion_weights,
        )

        return _run_async(refresh_fusion_weights())
    except Exception as e:
        logger.exception("[FusionRefresh] 刷新失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.duty_deadman_check")
def duty_deadman_check_task() -> dict[str, Any]:
    """P2-5 值班死手：核对当日回执，「该响没响」告警（详见 ``duty_deadman`` 模块头）。

    住 celery 的意义就是跨进程树——trade 整体死亡时本任务照样跑、照样响。
    开关 ``DUTY_DEADMAN_ENABLED``（默认开；beat 条目加载期也判一次）；
    非交易日由 ``run_duty_deadman_check`` 任务体秒退（beat 条目不分交易日）。
    """
    if os.getenv("DUTY_DEADMAN_ENABLED", "true").lower() != "true":
        return {"status": "disabled"}
    try:
        from backend.services.engine.tasks.duty_deadman import run_duty_deadman_check

        return _run_async(run_duty_deadman_check())
    except Exception as e:  # noqa: BLE001
        logger.exception("[DutyDeadman] 检查失败: %s", e)
        return {"status": "failed", "error": str(e)}


def _run_market_sync_task(market: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """定时同步任务体（CN/US/FUTURES 与 HK 共用同一实现，预算各自不同）。"""
    try:
        from backend.services.engine.tasks.market_sync_scheduler import run_market_sync

        return run_market_sync(market, cfg)
    except Exception as e:
        logger.exception("[SyncSchedule] %s 定时同步失败: %s", market, e)
        return {"market": market, "status": "failed", "error": str(e)}


@celery_app.task(
    name="engine.tasks.run_market_scheduled_sync",
    # 上游数据源（yfinance 等）被限流时会把单个 ticker 拖到分钟级；acks_late=False
    # + reject_on_worker_lost=False 保证超时被杀的任务不重新入队，一次调度最多
    # 失败一次（不恢复 acks_late 就没有重复入队的死循环风险）。
    # 预算必须装得下整条市场链：US=指数+K线/元数据+L1+快照。1800/2100（35 分钟）
    # 实测装不下——链尾步骤被超时截断饿停（2026-09-12~10-07 南向/CCASS 因子集与
    # 美股 L1/index 停更的根因）。HK 链更长，走 run_hk_scheduled_sync 单独给预算。
    soft_time_limit=int(os.getenv("MARKET_SYNC_SOFT_TIME_LIMIT", "6900")),
    time_limit=int(os.getenv("MARKET_SYNC_TIME_LIMIT", "7200")),
    acks_late=False,
    reject_on_worker_lost=False,
)
def run_market_scheduled_sync(market: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """执行某市场的定时同步（由 dispatch_market_sync 派发）。"""
    return _run_market_sync_task(market, cfg)


@celery_app.task(
    name="engine.tasks.run_hk_scheduled_sync",
    # HK 单独放宽到 3.5h/4h：它的链是 K线(18–24min) + 指数 + 南向 + L1 + CCASS(71min)
    # + sdl + 因子集 + 雅虎元数据，必做段就 89 分钟，尾巴再要 30+ 分钟——共用
    # 6900s 时尾巴每晚被砍（2026-11-06 实测跑满 115 分钟后被 SoftTimeLimit 杀，
    # ccass_factors 已停 3 周）。配合把调度挪到北京 20:00（L2 22:00 才开始），
    # 空窗里跑满也不挤别人。
    soft_time_limit=int(os.getenv("HK_SYNC_SOFT_TIME_LIMIT", "12600")),
    time_limit=int(os.getenv("HK_SYNC_TIME_LIMIT", "13200")),
    acks_late=False,
    reject_on_worker_lost=False,
)
def run_hk_scheduled_sync(market: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """港股定时同步（与 CN/US 同一实现，仅预算不同）。"""
    return _run_market_sync_task(market, cfg)


@celery_app.task(
    name="engine.tasks.run_custom_dataset_rebuild",
    # 自定义市场数据集重建是纯本地磁盘作业（不请求上游），不受上面的限流预算约束；
    # 全量重建在慢盘上实测可达 40-60 分钟（1624 分区逐个读写），会超过同步任务的
    # 1800s 软超时被中断（留下未完成的半程重写）。因此单独放宽：默认 60/65 分钟。
    soft_time_limit=int(os.getenv("CUSTOM_REBUILD_SOFT_TIME_LIMIT", "3600")),
    time_limit=int(os.getenv("CUSTOM_REBUILD_TIME_LIMIT", "3900")),
    acks_late=False,
    reject_on_worker_lost=False,
)
def run_custom_dataset_rebuild(market: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """执行自定义市场数据集重建（由 dispatch_market_sync 按 CUSTOM 市场派发）。"""
    try:
        from backend.services.engine.tasks.market_sync_scheduler import run_market_sync

        return run_market_sync(market, cfg)
    except Exception as e:
        logger.exception("[SyncSchedule] %s 数据集重建失败: %s", market, e)
        return {"market": market, "status": "failed", "error": str(e)}


@celery_app.task(
    name="engine.tasks.extend_fused_datasets",
    # 纯本地磁盘作业：每个 fused 数据集只补「股票池来源库已有分区」的缺口日，
    # 正常 1~3 分钟；给 30 分钟预算，避免慢盘把任务拖成僵尸。
    soft_time_limit=int(os.getenv("FUSED_EXTEND_SOFT_TIME_LIMIT", "1800")),
    time_limit=int(os.getenv("FUSED_EXTEND_TIME_LIMIT", "2100")),
    acks_late=False,
    reject_on_worker_lost=False,
)
def extend_fused_datasets_task() -> dict[str, Any]:
    """把 fused* 自定义数据集的缺口分区从来源库补齐（03:00 CUSTOM 重建之后）。

    默认模型直读 fused189；快照停在训练日时，模型管理里的补推会全部报
    「QuantDB fused189 最新可用 ... 超出数据范围」。本任务幂等，失败不阻断
    其它定时链。
    """
    try:
        from backend.scripts.extend_fused_dataset import extend_all

        results = extend_all()
        for item in results:
            logger.info(
                "[FusedDataset] %s status=%s written=%s targets=%s missing=%s",
                item.get("dataset"),
                item.get("status"),
                item.get("written"),
                item.get("targets"),
                sorted((item.get("missing_features") or {}).keys()),
            )
        failed = [item for item in results if item.get("status") == "failed"]
        return {
            "status": "partial" if failed else "ok",
            "results": results,
        }
    except Exception as e:  # noqa: BLE001 - 定时任务失败只告警
        logger.exception("[FusedDataset] 缺口补齐失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(
    name="engine.tasks.run_factor_fill_scheduled",
    # 纯本地磁盘作业（不请求上游）：l1/south 增量秒级，ccass 落后时全量重算
    # 分钟级。与市场同步同样的「超时被杀不重入队」纪律（acks_late=False +
    # reject_on_worker_lost=False），预算按 ccass 全量重算最坏情况放宽。
    soft_time_limit=int(os.getenv("FACTOR_FILL_SOFT_TIME_LIMIT", "2700")),
    time_limit=int(os.getenv("FACTOR_FILL_TIME_LIMIT", "3000")),
    acks_late=False,
    reject_on_worker_lost=False,
)
def run_factor_fill_scheduled(market: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """执行某市场的因子数据集定时填充（由 dispatch_market_sync 派发）。"""
    try:
        from backend.services.engine.tasks.factor_fill_scheduler import run_factor_fill

        return run_factor_fill(market, cfg)
    except Exception as e:
        logger.exception("[FactorFill] %s 因子填充失败: %s", market, e)
        return {"market": market, "status": "failed", "error": str(e)}


# 与 compute.py 同口径的轻量新鲜度检查（只读目录与 latest.json，不引重型依赖）。
# 快照分区目录：<data_dir>/1_kline_data/daily_unadjusted/dt=YYYYMMDD
_SNAPSHOT_PARTITION_REL = "1_kline_data/daily_unadjusted"


def _snapshot_source_state(data_dir: str, out_dir: str) -> tuple[str | None, str | None]:
    """返回 (库内最大分区日期, latest.json 的 trade_date)，均为 YYYYMMDD 或 None。"""
    import json as _json
    from pathlib import Path as _P

    max_part: str | None = None
    part_root = _P(data_dir) / _SNAPSHOT_PARTITION_REL
    try:
        if part_root.is_dir():
            dates = [
                e.name.split("=", 1)[1]
                for e in part_root.iterdir()
                if e.is_dir()
                and e.name.startswith("dt=")
                and "=" in e.name
                and e.name.split("=", 1)[1].isdigit()
            ]
            max_part = max(dates) if dates else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("[MarketSnapshot] 扫描分区失败: %s", exc)

    latest_td: str | None = None
    latest_path = _P(out_dir) / "latest.json"
    try:
        if latest_path.is_file():
            td = str(_json.loads(latest_path.read_text(encoding="utf-8")).get("trade_date") or "")
            td = td.strip().replace("-", "")
            if len(td) == 8 and td.isdigit():
                latest_td = td
    except Exception as exc:  # noqa: BLE001
        logger.warning("[MarketSnapshot] 读取 latest.json 失败: %s", exc)
    return max_part, latest_td


#: 估值分位聚合面板与上游分区（相对 QM_QUANTDB_DATA_DIR）。
_VALUATION_PARTITION_REL = "5_technical_derived/valuation"
_VALUATION_PANEL_REL = "5_technical_derived/market_breadth/valuation_daily.parquet"


def _valuation_panel_stale(data_dir: str) -> tuple[bool, str | None]:
    """估值聚合面板是否落后于最新 valuation 分区；返回 (需要重建, 最新分区 tag)。"""
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    root = Path(data_dir)
    val_dir = root / _VALUATION_PARTITION_REL
    tags = sorted(p.name for p in val_dir.glob("dt=*")) if val_dir.is_dir() else []
    latest_tag = tags[-1].split("=")[-1] if tags else None
    panel = root / _VALUATION_PANEL_REL
    if latest_tag is None or not panel.is_file():
        return True, latest_tag
    try:
        col = pq.read_table(panel, columns=["date"]).column("date")
        last = str(pc.max(col).as_py())[:10].replace("-", "")
        return last != latest_tag, latest_tag
    except Exception:
        return True, latest_tag


def _rebuild_valuation_panel_if_stale(
    data_dir: str, project_root: str
) -> dict[str, Any]:
    """重建全市场估值分位聚合面板（valuation_daily.parquet）。

    市场阶段「PB 便宜分位」、估值底部信号、长期 2×2 散点都读它；上游
    ``valuation/dt=*`` 由每日同步更新，但聚合文件此前没有任何调度重建，
    2026-11-13 后停更（11-28 用户报「市场阶段只到 11-13」）。全量重算约
    10~30s，按最新估值分区做新鲜度门控，已最新则 no-op。
    """
    import subprocess
    import sys

    need, latest_tag = _valuation_panel_stale(data_dir)
    if not need:
        return {"status": "skipped", "latest": latest_tag}
    proc = subprocess.run(
        [sys.executable, "-m", "backend.scripts.market_valuation_bottom", "--build"],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=1800,
    )
    if proc.returncode != 0:
        logger.warning(
            "[Valuation] 估值分位面板生成失败 code=%d stderr=%s",
            proc.returncode,
            proc.stderr[-1500:],
        )
        return {
            "status": "failed",
            "returncode": proc.returncode,
            "latest": latest_tag,
        }
    logger.info("[Valuation] 估值分位面板已更新至 %s", latest_tag)
    return {"status": "updated", "latest": latest_tag}


@celery_app.task(name="engine.tasks.market_snapshot")
def run_market_snapshot() -> dict[str, Any]:
    """在服务器容器内计算市场分析快照，写入 QM_MARKET_SNAPSHOT_DIR。

    服务器即生产环境：数据(读取容器 /data/quantdb)与脚本都在容器内。
    交易日盘后由 beat 触发，API 通过 QM_MARKET_SNAPSHOT_DIR=/data/market-analysis 读取。

    新鲜度门控：仅当库内最大分区比线上快照（latest.json 的 trade_date）更新时
    才真正计算并覆盖 latest；否则直接跳过（同步还没跑完或今日无新数据），
    避免用过期数据静默覆盖线上快照。例外：{YYYY-MM-DD}.db 日期库（含 tags，
    仅离线全量产出；流式刷新只写 latest.json/latest.db）缺失时强制全量重建。
    beat 在 04:00–05:50 每 10 分钟触发一次，给用户配置时间的同步留足完成窗口；
    节假日无新分区时全天跳过属正常行为。
    """
    import subprocess
    import sys
    from datetime import datetime
    from pathlib import Path as _Path

    try:
        root = _Path(__file__).resolve().parents[4]  # 仓库根目录（含 backend/）
        script = root / "backend" / "scripts" / "market_snapshot" / "compute.py"
        data_dir = os.getenv("QM_QUANTDB_DATA_DIR", "/data/quantdb")
        out_dir = os.getenv("QM_MARKET_SNAPSHOT_DIR", "/data/market-analysis")
        _Path(out_dir).mkdir(parents=True, exist_ok=True)

        max_part, latest_td = _snapshot_source_state(str(data_dir), str(out_dir))
        if max_part is None:
            logger.error("[MarketSnapshot] 跳过：未找到任何日线分区")
            return {"status": "skipped", "reason": "no_partitions"}
        # 日期命名 SQLite（{YYYY-MM-DD}.db）由离线全量构建产出，内含 tags 标签库；
        # 流式刷新只写 latest.json + latest.db 的 sector_mv/meta。因此即使 latest.json
        # 已是最新交易日，只要对应日期库缺失，就必须补跑一次全量，否则「标签双向查询」断档。
        iso_part = f"{max_part[:4]}-{max_part[4:6]}-{max_part[6:8]}"

        # 分市场广度面板：情绪快照的分指数压力分、合成全A K 线全部来自
        # by_universe.parquet（breadth_universe.py）。不先重算它，情绪快照会永远
        # 卡在旧交易日（trade_date 取自该面板），而且不报错 —— 必须同频刷新。
        # 全量重建约 60~120s；新鲜度门控与情绪快照同款。
        try:
            import pyarrow.compute as _pc
            import pyarrow.parquet as _pq

            uni_path = (
                _Path(data_dir)
                / "5_technical_derived"
                / "market_breadth"
                / "by_universe.parquet"
            )
            need_uni = True
            if uni_path.is_file():
                try:
                    col = _pq.read_table(uni_path, columns=["date"]).column("date")
                    last_uni = str(_pc.max(col).as_py())[:10].replace("-", "")
                    need_uni = last_uni != iso_part
                except Exception:
                    need_uni = True
            if need_uni:
                u_proc = subprocess.run(
                    [sys.executable, "-m", "backend.scripts.breadth_universe"],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=1800,
                )
                if u_proc.returncode != 0:
                    logger.warning(
                        "[MarketSnapshot][Breadth] 分市场面板生成失败 code=%d stderr=%s",
                        u_proc.returncode,
                        u_proc.stderr[-1500:],
                    )
                else:
                    logger.info("[MarketSnapshot][Breadth] 分市场面板已更新至 %s", iso_part)
        except Exception as bexc:  # noqa: BLE001
            logger.warning(
                "[MarketSnapshot][Breadth] 异常（情绪快照将退回旧面板/全市场口径）: %s", bexc
            )

        # TRIN / 市场广度日频面板（trin_daily.parquet）：情绪历史回看、breadth_regime、
        # 盘中广度探针、市场阶段仪表盘都读它。此前**没有任何调度接管**（beat 与
        # scheduler_registry 均无该任务），2026-10-28 后停更 → 情绪接口带 date 回看
        # 永远吸附到旧交易日（11-20 事故根因之一）。
        # 用追加式刷新（trin_breadth_append）：只补新交易日，历史数值不随上游复权
        # 回灌整体位移；脚本自带新鲜度门控，无新分区时 no-op 退码 0。
        try:
            trin_proc = subprocess.run(
                [sys.executable, "-m", "backend.scripts.trin_breadth_append"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=1800,
            )
            if trin_proc.returncode != 0:
                logger.warning(
                    "[MarketSnapshot][Trin] 广度面板刷新失败 code=%d stderr=%s",
                    trin_proc.returncode,
                    trin_proc.stderr[-1500:],
                )
            else:
                logger.info(
                    "[MarketSnapshot][Trin] 广度面板刷新完成: %s",
                    (trin_proc.stdout or "").strip()[-300:],
                )
        except Exception as texc:  # noqa: BLE001
            logger.warning("[MarketSnapshot][Trin] 异常（情绪回看将卡在旧交易日）: %s", texc)

        # 全市场估值分位面板（valuation_daily.parquet）：市场阶段「PB 便宜分位」、
        # 估值底部信号、长期 2×2 散点都读它。上游 valuation/dt=* 每日更新，但这个
        # 聚合文件此前**没有任何调度重建**——2026-11-14 之后一直停在 11-13
        # （11-28 用户报市场阶段 PB 只到 11-13）。
        try:
            _rebuild_valuation_panel_if_stale(str(data_dir), str(root))
        except Exception as ve:  # noqa: BLE001
            logger.warning(
                "[MarketSnapshot][Valuation] 异常（市场阶段 PB 分位将停在旧日期）: %s",
                ve,
            )

        # 大盘情绪快照：与市场快照同源（同一份后复权日线）、同频（T 日盘后一次）。
        # 独立 try/except —— 情绪快照失败只告警，绝不影响市场分析主链路。
        # 新鲜度自门控：已是最新交易日则不重跑，避免 04:00–05:50 每 10 分钟白算。
        try:
            import json as _json

            sentiment_path = (
                _Path(data_dir) / "5_technical_derived" / "market_breadth" / "sentiment.json"
            )
            need_sentiment = True
            if sentiment_path.is_file():
                try:
                    old = _json.loads(sentiment_path.read_text(encoding="utf-8"))
                    need_sentiment = old.get("trade_date") != iso_part
                except Exception:
                    need_sentiment = True
            if need_sentiment:
                s_proc = subprocess.run(
                    [sys.executable, "-m", "backend.scripts.market_sentiment_snapshot"],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
                if s_proc.returncode != 0:
                    logger.warning(
                        "[MarketSnapshot][Sentiment] 生成失败 code=%d stderr=%s",
                        s_proc.returncode,
                        s_proc.stderr[-1500:],
                    )
                else:
                    logger.info("[MarketSnapshot][Sentiment] 已更新至 %s", iso_part)
        except Exception as sexc:  # noqa: BLE001
            logger.warning("[MarketSnapshot][Sentiment] 异常（不影响主链路）: %s", sexc)

        dated_db = _Path(out_dir) / f"{iso_part}.db"
        if latest_td is not None and max_part <= latest_td:
            if dated_db.is_file():
                logger.info(
                    "[MarketSnapshot] 跳过：已是最新交易日 %s 且 %s.db 存在",
                    latest_td,
                    iso_part,
                )
                return {
                    "status": "skipped",
                    "reason": "stale",
                    "max_partition": max_part,
                    "latest_trade_date": latest_td,
                }
            logger.warning(
                "[MarketSnapshot] latest.json 已为 %s 但缺少离线日期库 %s.db（含 tags），强制全量重建",
                latest_td,
                iso_part,
            )

        cmd = [
            sys.executable, str(script),
            "--data-dir", data_dir,
            "--out", out_dir,
            "--periods", "1d", "5d", "20d",
        ]
        started = datetime.now()
        logger.info("[MarketSnapshot] 开始: %s", " ".join(str(c) for c in cmd))

        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0:
            logger.error("[MarketSnapshot] 失败 code=%d stderr=%s",
                         proc.returncode, proc.stderr[-4000:])
            return {"status": "failed", "returncode": proc.returncode,
                    "stderr_tail": proc.stderr[-4000:]}

        elapsed = (datetime.now() - started).total_seconds()
        logger.info("[MarketSnapshot] 完成 用时%.0fs\n%s", elapsed, proc.stdout[-2000:])
        return {
            "status": "success",
            "elapsed_s": round(elapsed, 1),
            "out_dir": out_dir,
            "stdout_tail": proc.stdout[-1200:],
        }
    except Exception as e:
        logger.exception("[MarketSnapshot] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.market_regime_snapshot")
def run_market_regime_snapshot(date: str | None = None) -> dict[str, Any]:
    """收盘市场阶段快照（六块/事件/情绪/Q1-Q5）→ /data/market-analysis/regime。

    研究总控事实包与次日交易 agent 盘前参考块共用；与会话端点同一实现。
    **不冒充日期**：若当日日线分区还没落（同步未完成），``build_snapshot``
    会按实际最新日期返回，落盘文件名也用实际日期。
    """
    from backend.shared.market_stage_snapshot import build_snapshot, write_snapshot
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("market_regime_snapshot")

    # 市场阶段快照直接读 PB 便宜分位聚合面板；先按需重建，避免 23:30 / 06:30
    # 用到上一交易日甚至更早的估值（上游 valuation 分区每晚才更新）。
    try:
        _rebuild_valuation_panel_if_stale(
            os.getenv("QM_QUANTDB_DATA_DIR", "/data/quantdb"),
            str(Path(__file__).resolve().parents[4]),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[MarketRegimeSnapshot] 估值面板刷新异常: %s", exc)

    snap = build_snapshot(date)
    path = write_snapshot(snap)
    logger.info(
        "[MarketRegimeSnapshot] date=%s score=%s path=%s",
        snap.get("date"),
        snap.get("score"),
        path,
    )
    return {
        "status": "ok",
        "date": snap.get("date"),
        "score": snap.get("score"),
        "path": str(path),
    }


@celery_app.task(name="engine.tasks.close_sentiment_alert")
def run_close_sentiment_alert() -> dict[str, Any]:
    """收盘情绪 QQ 提示（15:10 交易日一次；同日去重）。"""
    from backend.services.live_trading.services.close_sentiment_alert import (
        send_close_sentiment,
    )
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("close_sentiment_alert")

    result = send_close_sentiment()
    logger.info("[CloseSentimentAlert] %s", result)
    return result


@celery_app.task(name="engine.tasks.decision_ledger_scorecard")
def run_decision_ledger_scorecard(days: int = 40) -> dict[str, Any]:
    """决策账定价回填：入场价 + t1/t5/t20/t60 收益 + 形态标签（每日兜底）。

    决策轮每轮都往 ``qm_decision_ledger`` 写审计行，但**定价是另一条作业**
    （``backend/scripts/decision_ledger.py scorecard``）：没人跑，账上就永远没有
    ``entry_px``/``fwd``，按槽位/agent 的前向胜率也就永远算不出来（2026-11-14
    实测 1682 行只有 162 行带价，10-05 之后一行都没有）。此前只能手工跑，还撞上
    asyncpg 单语句 32767 参数上限（950 行回填直接 InterfaceError，已在
    ``decision_ledger_store._upsert`` 切块修掉）。

    纪律照搬脚本：窗口固定 40 天，**已定价的行也重算**（t20/t60 晚到才补得上），
    写入走 ``price_row_monotone`` 只升不降，重跑安全；退码 1 = 有人要看的降级
    （读盘与已存结果冲突，保留已存的），不是失败。
    """
    from argparse import Namespace

    from backend.scripts.decision_ledger import cmd_scorecard
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("decision_ledger_scorecard")
    ns = Namespace(
        days=int(days), end=None, tenant=None, agent=None, limit=5000, apply=True
    )
    code = cmd_scorecard(ns)
    status = "ok" if code == 0 else ("attention" if code == 1 else "error")
    if code != 0:
        logger.warning("[DecisionLedgerScorecard] exit=%s status=%s", code, status)
    else:
        logger.info("[DecisionLedgerScorecard] 完成 exit=0")
    return {"status": status, "exit": code, "days": int(days)}


@celery_app.task(name="engine.tasks.factor_board_build")
def run_factor_board_build() -> dict[str, Any]:
    """因子概率板每日产物（市场分析 · 细案 §六，2026-10-11）。

    T 日批量模型信号（PG ``engine_signal_scores``：前一晚链首更 + T 日 08:00
    auto-inference 盘前刷新，本任务 08:40 读到的即当日最新批）× 因子 T-1 截面
    → 精选因子合成分位板 + 三层共振/四象限 → ``{decision_date}.json`` + ``latest.json``
    （``QM_FACTOR_BOARD_DIR``，原子写，同日重跑覆盖）。

    与 market_snapshot 同为子进程模式：构建口径全在
    ``backend/scripts/market_analysis/build_factor_board.py``（硬门/警告分级也在那儿），
    本任务只负责「按日跑一次 + 心跳 + 留痕」。CLI 退码 1 = 硬门不过（清单缺失/
    入选过少/当日覆盖不足/schema 不过）**不落盘**——如实转 failed，绝不静默产出
    坏板；退码 2 = 参数错误（配置问题，同样 failed）。
    """
    import subprocess
    import sys
    from datetime import datetime
    from pathlib import Path as _Path

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("factor_board")
    try:
        root = _Path(__file__).resolve().parents[4]  # 仓库根目录（含 backend/）
        script = (
            root / "backend" / "scripts" / "market_analysis" / "build_factor_board.py"
        )
        data_dir = os.getenv("QM_QUANTDB_DATA_DIR", "/data/quantdb")
        out_dir = os.getenv("QM_FACTOR_BOARD_DIR", "/data/market-analysis/factor_board")
        _Path(out_dir).mkdir(parents=True, exist_ok=True)

        cmd = [
            sys.executable,
            str(script),
            "--data-dir",
            data_dir,
            "--out-dir",
            out_dir,
        ]
        started = datetime.now()
        logger.info("[FactorBoard] 开始: %s", " ".join(str(c) for c in cmd))

        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0:
            logger.error(
                "[FactorBoard] 失败 code=%d stderr=%s",
                proc.returncode,
                proc.stderr[-4000:],
            )
            return {
                "status": "failed",
                "returncode": proc.returncode,
                "stderr_tail": proc.stderr[-4000:],
            }

        elapsed = (datetime.now() - started).total_seconds()
        logger.info("[FactorBoard] 完成 用时%.0fs\n%s", elapsed, proc.stdout[-2000:])
        return {
            "status": "success",
            "elapsed_s": round(elapsed, 1),
            "out_dir": out_dir,
            "stdout_tail": proc.stdout[-1200:],
        }
    except Exception as e:  # noqa: BLE001
        logger.exception("[FactorBoard] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.smart_money_build")
def run_smart_money_build() -> dict[str, Any]:
    """聪明钱产物（市场分析 · 聪明钱追踪与选股 细案 §7，2026-10-15）。

    子进程跑 ``backend/scripts/market_analysis/build_smart_money.py``：事件采集
    （akshare；**sync 失败但已有原始数据时仍构建**并置 ``meta.partial=true``
    由页面横幅披露）→ 逐日事件池评分分区 → latest/trends/meta.json
    （``datasets.product_dir()``，原子写，同日重跑覆盖）。beat 排 19:10 与
    21:10 两档（东财晚间发布节奏不定，第二档 catch-up，脚本幂等）。

    CLI 退码 0 成功 / 1 构建失败（不落盘）/ 2 入柱未裁定（拒绝出分）；退码≠0
    如实转 failed，绝不静默产出坏产物。
    """
    import subprocess
    import sys
    from datetime import datetime
    from pathlib import Path as _Path

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("smart_money")
    try:
        root = _Path(__file__).resolve().parents[4]  # 仓库根目录（含 backend/）
        script = (
            root / "backend" / "scripts" / "market_analysis" / "build_smart_money.py"
        )
        cmd = [sys.executable, str(script)]  # 含采集；默认重算最近 40 个交易日
        started = datetime.now()
        logger.info("[SmartMoney] 开始: %s", " ".join(str(c) for c in cmd))

        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=3600)
        if proc.returncode != 0:
            logger.error(
                "[SmartMoney] 失败 code=%d stderr=%s",
                proc.returncode,
                proc.stderr[-4000:],
            )
            return {
                "status": "failed",
                "returncode": proc.returncode,
                "stderr_tail": proc.stderr[-4000:],
            }

        elapsed = (datetime.now() - started).total_seconds()
        logger.info("[SmartMoney] 完成 用时%.0fs\n%s", elapsed, proc.stdout[-2000:])
        return {
            "status": "success",
            "elapsed_s": round(elapsed, 1),
            "stdout_tail": proc.stdout[-1200:],
        }
    except Exception as e:  # noqa: BLE001
        logger.exception("[SmartMoney] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.hk_smart_money_build")
def run_hk_smart_money_build() -> dict[str, Any]:
    """港股聪明钱产物（市场分析 · 港股聪明钱深度分析 细案 §7，2026-10-16）。

    子进程跑 ``backend/scripts/market_analysis/build_hk_smart_money.py``：增量
    事件仓（CCASS 5 类型差分，南向直读 hsgt_south）→ 逐日复合分 → latest/
    consensus/trends（``datasets.product_dir()``，原子写，同日重跑覆盖）。本特性
    无独立采集脚本——ccass_top50/hsgt_south 由港股市场同步链维护，构建只读。
    beat 排 19:40 与 21:40 两档（与 A 股聪明钱错峰 30 分钟；第二档 catch-up，
    脚本幂等）。

    CLI 退码 0 成功 / 1 构建失败（不落盘）/ 2 evidence 未裁定（拒绝出分——首建
    须先手动跑 hk_smart_money_validate.py）；退码≠0 如实转 failed，绝不静默
    产出坏产物。
    """
    import subprocess
    import sys
    from datetime import datetime
    from pathlib import Path as _Path

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("hk_smart_money")
    try:
        root = _Path(__file__).resolve().parents[4]  # 仓库根目录（含 backend/）
        script = (
            root / "backend" / "scripts" / "market_analysis" / "build_hk_smart_money.py"
        )
        cmd = [sys.executable, str(script)]  # 只读构建；默认重算最近 40 个交易日
        started = datetime.now()
        logger.info("[HkSmartMoney] 开始: %s", " ".join(str(c) for c in cmd))

        proc = subprocess.run(
            cmd, cwd=str(root), capture_output=True, text=True, timeout=3600
        )
        if proc.returncode != 0:
            logger.error(
                "[HkSmartMoney] 失败 code=%d stderr=%s",
                proc.returncode,
                proc.stderr[-4000:],
            )
            return {
                "status": "failed",
                "returncode": proc.returncode,
                "stderr_tail": proc.stderr[-4000:],
            }

        elapsed = (datetime.now() - started).total_seconds()
        logger.info("[HkSmartMoney] 完成 用时%.0fs\n%s", elapsed, proc.stdout[-2000:])
        return {
            "status": "success",
            "elapsed_s": round(elapsed, 1),
            "stdout_tail": proc.stdout[-1200:],
        }
    except Exception as e:  # noqa: BLE001
        logger.exception("[HkSmartMoney] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.flow_evidence_build")
def run_flow_evidence_build() -> dict[str, Any]:
    """资金流延续证据产物（市场分析 · 资金流全景 v2 §3/§8，2026-10-11）。

    子进程跑 ``backend/scripts/market_analysis/build_flow_evidence.py``：全史 L2
    资金流（6_ml_datasets/l2_factors × daily_forward qfq）→ 板块「连N」条件统计
    （探针对照 + 可执行 T+1 收盘建仓双口径、闸门五项、动量分层）+ 当日命中榜 →
    ``latest.json`` / ``evidence.json`` / ``panel_sector.parquet``
    （``QM_FLOW_EVIDENCE_DIR``，原子写，同日重跑覆盖）。

    新鲜度门控：产物交易日已跟进库内最新 L2 分区时直接跳过——beat 在数据同步
    窗口内轮询（同步时刻以用户「同步调度」配置为准，不假设固定时刻），无事可做
    时静默跳过属正常行为。CLI 退码 0 成功 / 1 构建失败（校验不过**不落盘**）/
    2 参数错误；退码≠0 如实转 failed，绝不静默产出坏产物。
    """
    import subprocess
    import sys
    from datetime import datetime
    from pathlib import Path as _Path

    from backend.shared import flow_evidence
    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("flow_evidence")
    try:
        root = _Path(__file__).resolve().parents[4]  # 仓库根目录（含 backend/）
        script = (
            root / "backend" / "scripts" / "market_analysis" / "build_flow_evidence.py"
        )
        data_dir = os.getenv("QM_QUANTDB_DATA_DIR", "/data/quantdb")
        out_dir = _Path(flow_evidence.resolve_evidence_dir())

        # 资金流预测力研究产物（周更）：分钟级统计很稳，不必每天重算；
        # 当日质量分/形态匹配由 API 实时算，不依赖这份产物。失败只告警，不影响证据链。
        pred_dir = _Path(data_dir).parent / "market-analysis" / "flow_predictive"
        pred_path = pred_dir / "flow_predictive.json"
        try:
            fresh = (
                pred_path.is_file()
                and (datetime.now().timestamp() - pred_path.stat().st_mtime) < 7 * 86400
            )
        except OSError:
            fresh = False
        if not fresh:
            pred_cmd = [
                sys.executable,
                "-m",
                "backend.scripts.market_analysis.build_flow_predictive",
                "--data-dir",
                data_dir,
                "--out-dir",
                str(pred_dir),
            ]
            logger.info("[FlowPredictive] 开始: %s", " ".join(str(c) for c in pred_cmd))
            try:
                pred = subprocess.run(
                    pred_cmd, cwd=str(root), capture_output=True, text=True, timeout=1800
                )
                if pred.returncode != 0:
                    logger.warning(
                        "[FlowPredictive] 失败 code=%d stderr=%s",
                        pred.returncode,
                        pred.stderr[-1500:],
                    )
                else:
                    logger.info("[FlowPredictive] 完成\n%s", pred.stdout[-1200:])
            except Exception as pexc:  # noqa: BLE001
                logger.warning("[FlowPredictive] 异常（不影响证据链）: %s", pexc)

        # 资金流概率模型（周更）：LightGBM 训练较重，且概率排序变化慢；
        # 当日概率由产物直接读取，不依赖在线推理。失败只告警，不影响证据链。
        prob_dir = _Path(data_dir).parent / "market-analysis" / "flow_probability"
        prob_path = prob_dir / "flow_probability.json"
        try:
            prob_fresh = (
                prob_path.is_file()
                and (datetime.now().timestamp() - prob_path.stat().st_mtime) < 7 * 86400
            )
        except OSError:
            prob_fresh = False
        if not prob_fresh:
            prob_cmd = [
                sys.executable,
                "-m",
                "backend.scripts.market_analysis.build_flow_probability",
                "--data-dir",
                data_dir,
                "--out-dir",
                str(prob_dir),
            ]
            logger.info("[FlowProbability] 开始: %s", " ".join(str(c) for c in prob_cmd))
            try:
                prob = subprocess.run(
                    prob_cmd, cwd=str(root), capture_output=True, text=True, timeout=2400
                )
                if prob.returncode != 0:
                    logger.warning(
                        "[FlowProbability] 失败 code=%d stderr=%s",
                        prob.returncode,
                        prob.stderr[-1500:],
                    )
                else:
                    logger.info("[FlowProbability] 完成\n%s", prob.stdout[-1200:])
            except Exception as pexc:  # noqa: BLE001
                logger.warning("[FlowProbability] 异常（不影响证据链）: %s", pexc)

        # 板块方向概率状态表（周更）：依赖 panel_sector（证据产物）；压力区 × 3 日
        # 净额比加速五分 × 5 日涨幅五分 → 历史同状态跑赢概率。失败只告警。
        def _maybe_build_sector_direction() -> None:
            direction_dir = (
                _Path(data_dir).parent / "market-analysis" / "sector_direction"
            )
            direction_path = direction_dir / "sector_direction.json"
            try:
                direction_fresh = (
                    direction_path.is_file()
                    and (datetime.now().timestamp() - direction_path.stat().st_mtime)
                    < 7 * 86400
                )
            except OSError:
                direction_fresh = False
            if direction_fresh:
                return
            direction_cmd = [
                sys.executable,
                "-m",
                "backend.scripts.market_analysis.build_sector_direction",
                "--data-dir",
                data_dir,
                "--out-dir",
                str(direction_dir),
            ]
            logger.info("[SectorDirection] 开始: %s", " ".join(str(c) for c in direction_cmd))
            try:
                direction = subprocess.run(
                    direction_cmd, cwd=str(root), capture_output=True, text=True, timeout=900
                )
                if direction.returncode != 0:
                    logger.warning(
                        "[SectorDirection] 失败 code=%d stderr=%s",
                        direction.returncode,
                        direction.stderr[-1500:],
                    )
                else:
                    logger.info("[SectorDirection] 完成\n%s", direction.stdout[-1200:])
            except Exception as dexc:  # noqa: BLE001
                logger.warning("[SectorDirection] 异常（不影响证据链）: %s", dexc)

        # 新鲜度门控：库内最新 L2 分区未超前产物交易日 → 无事可做
        l2_dir = _Path(data_dir) / "6_ml_datasets" / "l2_factors"
        partitions = sorted(p.name[3:] for p in l2_dir.glob("dt=*") if p.is_dir())
        latest_partition = partitions[-1] if partitions else ""
        latest = flow_evidence.load_latest(out_dir)
        built = flow_evidence.norm_trade_date((latest or {}).get("trade_date"))
        if latest_partition and built and built >= latest_partition:
            logger.info("[FlowEvidence] 跳过：产物已跟进最新分区 %s", latest_partition)
            _maybe_build_sector_direction()
            return {"status": "skipped", "reason": "up_to_date", "trade_date": built}

        cmd = [
            sys.executable,
            str(script),
            "--data-dir",
            data_dir,
            "--out-dir",
            str(out_dir),
        ]
        started = datetime.now()
        logger.info("[FlowEvidence] 开始: %s", " ".join(str(c) for c in cmd))

        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0:
            logger.error(
                "[FlowEvidence] 失败 code=%d stderr=%s",
                proc.returncode,
                proc.stderr[-4000:],
            )
            return {
                "status": "failed",
                "returncode": proc.returncode,
                "stderr_tail": proc.stderr[-4000:],
            }

        elapsed = (datetime.now() - started).total_seconds()
        logger.info("[FlowEvidence] 完成 用时%.0fs\n%s", elapsed, proc.stdout[-2000:])
        _maybe_build_sector_direction()
        return {
            "status": "success",
            "elapsed_s": round(elapsed, 1),
            "out_dir": str(out_dir),
            "stdout_tail": proc.stdout[-1200:],
        }
    except Exception as e:  # noqa: BLE001
        logger.exception("[FlowEvidence] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.trade_mask_refresh")
def run_trade_mask_refresh() -> dict[str, Any]:
    """可交易性掩码增量刷新（P2-d，2026-10-11）。

    子进程跑 ``backend/scripts/build_trade_mask.py --start <今日-14天>``：重扫最近
    约两周盘面（涨跌停/停牌；ST 整票不入），与旧产物做**区间替换合并**（段外
    历史原样保留——此前增量模式会静默抹掉段外全史）。产物
    ``5_technical_derived/trade_mask/trade_mask.parquet`` 供因子概率板名单层
    过滤与因子报告可交易轨消费。

    退码语义：0 = 成功或 no-op（区间内无交易日）；1 = 失败（逐日行情取不到/
    空产物拒绝写）。区间晚于数据链当日落盘时，今日缺失由次日重扫自然补齐。
    """
    import subprocess
    import sys
    from datetime import datetime, timedelta
    from pathlib import Path as _Path

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("trade_mask_refresh")
    try:
        root = _Path(__file__).resolve().parents[4]  # 仓库根目录（含 backend/）
        script = root / "backend" / "scripts" / "build_trade_mask.py"
        start = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d")
        cmd = [sys.executable, str(script), "--start", start]
        started = datetime.now()
        logger.info("[TradeMask] 开始: %s", " ".join(str(c) for c in cmd))

        proc = subprocess.run(
            cmd, cwd=str(root), capture_output=True, text=True, timeout=1800
        )
        if proc.returncode != 0:
            logger.error(
                "[TradeMask] 失败 code=%d stderr=%s",
                proc.returncode,
                proc.stderr[-4000:],
            )
            return {
                "status": "failed",
                "returncode": proc.returncode,
                "stderr_tail": proc.stderr[-4000:],
            }

        elapsed = (datetime.now() - started).total_seconds()
        logger.info("[TradeMask] 完成 用时%.0fs\n%s", elapsed, proc.stdout[-2000:])
        return {
            "status": "success",
            "elapsed_s": round(elapsed, 1),
            "stdout_tail": proc.stdout[-1200:],
        }
    except Exception as e:  # noqa: BLE001
        logger.exception("[TradeMask] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.factor_board_reselect")
def run_factor_board_reselect() -> dict[str, Any]:
    """因子概率板滚动重选 + OOS 回填（P2-f，细案 §七）。

    子进程跑 ``backend/scripts/market_analysis/rolling_reselect.py``：月初首个
    交易日以最近分区为 as_of 重跑选择管线 → 应用月台本 ``rolling/{YYYY-MM}.json``
    + 回填上月 OOS。CLI 自带月初判据（最近分区在上一自然月），**非月首退码 0
    静默跳过**——beat 排 1–12 日工作日，落在窗口外的日子只是心跳+跳过。

    本任务**不做**月初预判（判据唯一实现在 CLI，避免两处漂移）；心跳每触发
    日都刷（体检 TTL 32 天，覆盖月频节奏 + 假日窗）。
    """
    import subprocess
    import sys
    from datetime import datetime
    from pathlib import Path as _Path

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("factor_board_reselect")
    try:
        root = _Path(__file__).resolve().parents[4]  # 仓库根目录（含 backend/）
        script = (
            root / "backend" / "scripts" / "market_analysis" / "rolling_reselect.py"
        )
        data_dir = os.getenv("QM_QUANTDB_DATA_DIR", "/data/quantdb")
        out_dir = os.getenv("QM_FACTOR_BOARD_DIR", "/data/market-analysis/factor_board")
        _Path(out_dir).mkdir(parents=True, exist_ok=True)

        cmd = [
            sys.executable,
            str(script),
            "--data-dir",
            data_dir,
            "--board-dir",
            out_dir,
        ]
        started = datetime.now()
        logger.info("[FactorBoardReselect] 开始: %s", " ".join(str(c) for c in cmd))

        proc = subprocess.run(
            cmd, cwd=str(root), capture_output=True, text=True, timeout=1800
        )
        if proc.returncode != 0:
            logger.error(
                "[FactorBoardReselect] 失败 code=%d stderr=%s",
                proc.returncode,
                proc.stderr[-4000:],
            )
            return {
                "status": "failed",
                "returncode": proc.returncode,
                "stderr_tail": proc.stderr[-4000:],
            }

        elapsed = (datetime.now() - started).total_seconds()
        logger.info(
            "[FactorBoardReselect] 完成 用时%.0fs\n%s", elapsed, proc.stdout[-2000:]
        )
        return {
            "status": "success",
            "elapsed_s": round(elapsed, 1),
            "stdout_tail": proc.stdout[-1200:],
        }
    except Exception as e:  # noqa: BLE001
        logger.exception("[FactorBoardReselect] 失败: %s", e)
        return {"status": "failed", "error": str(e)}


@celery_app.task(name="engine.tasks.tianfeng_daily_materialize")
def tianfeng_daily_materialize() -> dict[str, Any]:
    """天风 50 因子日频物化：重算最近 400 个交易日并覆盖对应分区。

    引擎与公式不在 git 里，放在 ``/data/quantcustom/factor_engines/tianfeng/``；
    本任务只负责按日触发与心跳，不复制任何因子口径。
    """
    import subprocess

    from backend.shared.scheduler_registry import heartbeat as _sched_heartbeat

    _sched_heartbeat("tianfeng_daily")
    script = Path("/data/quantcustom/factor_engines/tianfeng/update_daily.py")
    if not script.is_file():
        return {"status": "failed", "error": f"engine not found: {script}"}
    try:
        proc = subprocess.run(
            ["python3", str(script)],
            capture_output=True,
            text=True,
            timeout=3600,
        )
        if proc.returncode != 0:
            logger.error(
                "[TianfengDaily] 失败 code=%d stderr=%s",
                proc.returncode,
                proc.stderr[-4000:],
            )
            return {
                "status": "failed",
                "returncode": proc.returncode,
                "stderr_tail": proc.stderr[-4000:],
            }
        logger.info("[TianfengDaily] 完成\n%s", proc.stdout[-2000:])
        return {"status": "success", "stdout_tail": proc.stdout[-2000:]}
    except Exception as e:  # noqa: BLE001
        logger.exception("[TianfengDaily] 失败: %s", e)
        return {"status": "failed", "error": str(e)}
