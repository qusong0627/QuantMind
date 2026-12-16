"""AlphaAgent / RD-Agent 因子挖掘 REST API

支持多市场因子挖掘: A股、加密货币、港股、美股
"""

import asyncio
import logging
import os
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse

from backend.services.engine.alpha_agent.api_models import MiningSubmitRequest
from backend.services.engine.alpha_agent.hw_lock import HardwareLockError
from backend.services.engine.alpha_agent.launcher import get_launcher
from backend.services.engine.auth_context import (
    assert_identity_not_spoofed,
    get_authenticated_identity,
)
from backend.services.engine.qlib_app.services.rd_agent_persistence import (
    RDAgentFactorPersistence,
)
from backend.shared.stock_pool.builtins import BUILTIN_POOLS

if TYPE_CHECKING:
    import pandas as pd

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/alpha-agent", tags=["AlphaAgent"])

# 因子挖掘扩展子路由（企业版下放）：任务/因子作业/因子池/文档/研究/方向批次/恢复/论文/清理/管线。
from backend.services.engine.alpha_agent.factor_job_api import router as factor_job_router
from backend.services.engine.alpha_agent.pool_research_api import router as pool_research_router
from backend.services.engine.alpha_agent.direction_batch_api import router as direction_batch_router
from backend.services.engine.alpha_agent.factor_pool_api import router as factor_pool_router
from backend.services.engine.alpha_agent.doc_api import router as doc_router
from backend.services.engine.alpha_agent.research_api import router as research_router
from backend.services.engine.alpha_agent.factor_recovery_api import router as recovery_router
from backend.services.engine.alpha_agent.paper_vault_api import router as paper_vault_router
from backend.services.engine.alpha_agent.purge_api import router as purge_router
from backend.services.engine.alpha_agent.research_pipeline import router as pipeline_router
from backend.services.engine.alpha_agent.statistical.variant_api import router as variant_router

router.include_router(factor_job_router)
router.include_router(pool_research_router)
router.include_router(direction_batch_router)
router.include_router(factor_pool_router)
router.include_router(doc_router)
router.include_router(research_router)
router.include_router(recovery_router)
router.include_router(paper_vault_router)
router.include_router(purge_router)
router.include_router(variant_router)
router.include_router(pipeline_router)

persistence = RDAgentFactorPersistence()

# P2：CN 可选股票池由 shared.stock_pool.builtins 派生（唯一事实源），
# 与 quantdb_hub.UNIVERSE_MAP / Strategy Lab 白名单同源，不再各写一份。
# 这里取「全部 CN 内置池」（含 etf_all 等 optional 池）：内置池一律走 Qlib
# instruments 文件，不要落到下面按成分逐个查 Qlib 的慢路径。
_VALID_CN_UNIVERSES: list[str] = sorted(
    pool.code for pool in BUILTIN_POOLS if pool.market == "CN"
)


def _normalize_pool_ref(universe: str) -> str:
    u = (universe or "").strip()
    if not u:
        return "pool:csi300"
    if u.startswith(("pool:", "pool_id:", "list:", "file:")):
        return u
    return f"pool:{u}"


def _universe_is_valid(
    universe: str,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> bool:
    if universe in _VALID_CN_UNIVERSES:
        return True
    try:
        from backend.shared.stock_pool.resolver import resolve_pool_sync

        snap = resolve_pool_sync(
            _normalize_pool_ref(universe),
            tenant_id=tenant_id,
            user_id=user_id,
        )
        return bool(snap.unfiltered or snap.symbols)
    except Exception:
        return False


def _resolve_custom_pool_instruments(
    universe: str,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> list[str] | None:
    """非内置 code 时尝试全局/租户股票池解析；内置池返回 None 走原逻辑。"""
    if universe in _VALID_CN_UNIVERSES:
        return None
    try:
        from backend.shared.stock_pool.resolver import resolve_pool_sync
        from backend.shared.stock_utils import StockCodeUtil

        snap = resolve_pool_sync(
            _normalize_pool_ref(universe),
            tenant_id=tenant_id,
            user_id=user_id,
        )
        if snap.unfiltered:
            return None
        if not snap.symbols:
            return []
        return sorted({StockCodeUtil.normalize(s) for s in snap.symbols})
    except Exception as e:
        logger.warning("custom pool %s resolve failed: %s", universe, e)
        return None


_running_backtests: set[str] = set()
# 回测子进程句柄 + 取消标记：cancel 接口据此真正 kill 子进程
_backtest_processes: dict[str, subprocess.Popen] = {}
_backtest_cancelled: set[str] = set()


async def _fetch_profile_llm_config(user_id: str, tenant_id: str = "default"):
    """读取用户个人中心「AI 服务配置」（委托给统一解析器）。"""
    from backend.services.engine.alpha_agent.llm_client import fetch_profile_llm_config

    return await fetch_profile_llm_config(user_id, tenant_id)


async def _resolve_effective_llm_config(
    user_id: str | None = None, tenant_id: str = "default"
):
    """以用户设置为准：优先当前用户 Profile 的「AI 服务配置」，环境变量仅作兜底。"""
    from backend.services.engine.alpha_agent.llm_client import (
        resolve_effective_llm_config,
    )

    return await resolve_effective_llm_config(user_id, tenant_id)


class FactorBacktestCancelled(RuntimeError):
    """用户主动取消因子回测（子进程被 kill）。"""


async def _run_subprocess_tracked(
    factor_id: str,
    args: list[str],
    timeout: float = 600,
) -> tuple[int, str, str]:
    """运行回测子进程并登记句柄，供 cancel 接口 kill。

    Returns: (returncode, stdout, stderr)。用户取消时抛 FactorBacktestCancelled。
    """
    import subprocess

    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    _backtest_processes[factor_id] = proc
    try:
        try:
            stdout, stderr = await asyncio.to_thread(proc.communicate, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = await asyncio.to_thread(proc.communicate)
            raise RuntimeError(f"因子计算超时（>{int(timeout)}s），子进程已终止") from None
        if factor_id in _backtest_cancelled:
            raise FactorBacktestCancelled("回测已被用户取消")
        return proc.returncode, stdout or "", stderr or ""
    finally:
        _backtest_processes.pop(factor_id, None)


async def _require_owned_task(task_id: str, request: Request) -> dict:
    """返回任务状态，若不属于当前认证用户则 404（不泄露任务是否存在）。"""
    auth_user_id, _ = get_authenticated_identity(request)
    launcher = get_launcher()
    status = await launcher.get_task_status(task_id)
    if not status or status.get("user_id") != auth_user_id:
        raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
    return status


async def _require_owned_factor(
    factor_id: str, request: Request, *, for_write: bool = False
) -> dict:
    """返回因子，若不属于当前认证用户则 404。

    历史因子的 user_id 可能为空（该列加入前写入），此类记录允许只读访问，
    但禁止写操作（回测/解释会回填 metrics），避免跨用户篡改。
    """
    auth_user_id, _ = get_authenticated_identity(request)
    factor = await persistence.get_factor(factor_id)
    if not factor:
        raise HTTPException(status_code=404, detail=f"Factor {factor_id} not found")
    owner = factor.get("user_id")
    if owner != auth_user_id and (owner or for_write):
        raise HTTPException(status_code=404, detail=f"Factor {factor_id} not found")
    return factor


@router.get("/markets")
async def list_markets():
    """列出所有可用的市场"""
    from backend.services.engine.rd_agent.market_adapters import list_markets as _list_markets
    markets = _list_markets()
    # Check data readiness for each market
    for m in markets:
        try:
            from backend.services.engine.rd_agent.market_adapters import get_adapter
            adapter = get_adapter(m["market_id"])
            m["data_ready"] = adapter.is_data_ready()
        except Exception:
            m["data_ready"] = False
    return {"code": 200, "data": {"markets": markets, "total": len(markets)}}


@router.post("/evolve")
async def start_evolution(
    request: Request,
    user_id: str | None = Query(None, description="已废弃：身份取自 JWT，仅用于防伪校验"),
    market: str = Query("a_share", description="市场: a_share, crypto, hong_kong, us_stock"),
    universe: str = Query("csi300", description="股票池: csi300, csi500, csi1000, sse50, gem, star, csi800, all_a"),
    loop_n: int = Query(5, ge=1, le=20, description="演化轮数"),
    direction: str = Query("", description="因子挖掘方向/假设"),
    directions: list[str] = Query(default=[], description="L1 因子类别方向列表（多选）"),
    direction_mode: str = Query("selected", description="类别选择模式: selected=取第一条, random=随机一条"),
    data_source: str = Query("", description="数据源: qlib_bin, parquet, pg (留空使用默认)"),
    payload: MiningSubmitRequest | None = None,
):
    """启动因子演化任务"""
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    assert_identity_not_spoofed(
        auth_user_id=auth_user_id,
        auth_tenant_id=auth_tenant_id,
        provided_user_id=user_id,
    )

    # Web 客户端使用 JSON，MCP 和旧客户端继续使用查询参数。
    options = {}
    if payload is not None:
        if payload.algorithm == "statistical":
            raise HTTPException(422, "当前演化入口仅支持 RD-Agent，未启动大模型任务")
        values = payload.model_dump(exclude_none=True)
        market = values.get("market", market)
        universe = values.get("universe", universe)
        loop_n = values.get("loop_n", loop_n)
        direction = values.get("direction", direction)
        directions = values.get("directions", directions)
        direction_mode = values.get("direction_mode", direction_mode)
        data_source = values.get("data_source", data_source)
        options = {
            key: values[key]
            for key in ("mining_start", "mining_end", "valid_start", "valid_end", "datasets")
            if key in values
        }

    # Validate market
    try:
        from backend.services.engine.rd_agent.market_adapters import get_adapter, list_markets
        adapter = get_adapter(market)
    except ValueError as e:
        available = [m["market_id"] for m in list_markets()]
        raise HTTPException(
            status_code=400,
            detail=f"Unknown market: {market}. Available: {available}",
        ) from e

    # Validate universe（内置指数 + 全局自定义股票池）
    if market == "a_share" and not _universe_is_valid(
        universe, tenant_id=auth_tenant_id, user_id=auth_user_id
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown universe: {universe}. "
                f"Available builtins: {_VALID_CN_UNIVERSES}, "
                "or any active global/custom pool code from /stock-pools/options"
            ),
        )

    llm_config, llm_source = await _resolve_effective_llm_config(auth_user_id, auth_tenant_id)
    if llm_config is None:
        raise HTTPException(
            status_code=412,
            detail="未配置 LLM API Key：可在个人中心「其他设置 → AI 服务配置」填写（与 AI-IDE 共用），"
            "或在服务器 .env 配置 DEEPSEEK_API_KEY / AI_IDE_LLM_API_KEY / OPENAI_API_KEY。",
        )
    logger.info("[alpha-agent] evolve llm source=%s model=%s", llm_source, llm_config.model)

    # 类别方向下发：前端传多选类别 + 模式，服务端解析成单条 direction
    clean_dirs = [d.strip() for d in directions if isinstance(d, str) and d.strip()]
    if clean_dirs:
        import random as _random

        direction = (
            _random.choice(clean_dirs) if direction_mode == "random" else clean_dirs[0]
        )
        logger.info(
            "[alpha-agent] evolve directions=%d mode=%s -> %s",
            len(clean_dirs), direction_mode, direction,
        )

    launcher = get_launcher()
    # 并发上限：每个任务是 RD-Agent 子进程（烧 LLM token + Qlib 回测），
    # 必须限流防止 fork 风暴。可用环境变量调整。
    counts = launcher.count_running()
    max_per_user = int(os.getenv("ALPHA_AGENT_MAX_RUNNING_PER_USER", "2"))
    max_global = int(os.getenv("ALPHA_AGENT_MAX_RUNNING_GLOBAL", "4"))
    user_running = counts["by_user"].get(auth_user_id, 0)
    if user_running >= max_per_user:
        raise HTTPException(
            status_code=429,
            detail=f"您已有 {user_running} 个挖掘任务在运行（上限 {max_per_user}），请等待完成或先取消任务。",
        )
    if counts["global"] >= max_global:
        raise HTTPException(
            status_code=429,
            detail=f"当前全平台挖掘任务数已达上限（{max_global}），请稍后再试。",
        )
    try:
        task_id = await launcher.start_evolution(
            auth_user_id,
            tenant_id=auth_tenant_id,
            market=market,
            universe=universe,
            loop_n=loop_n,
            direction=direction or None,
            data_source=data_source or None,
            llm_overrides=llm_config.llm_env_overrides(),
            **options,
        )
    except HardwareLockError as exc:
        raise HTTPException(status_code=412, detail=str(exc)) from exc
    return {
        "code": 200,
        "data": {
            "task_id": task_id,
            "market": market,
            "universe": universe,
            "market_name": adapter.market_name,
            "status": "pending",
            "message": f"{adapter.market_name} 因子挖掘任务已启动",
        },
    }


@router.get("/tasks/history")
async def mining_task_history(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=1000000),
    status: str | None = None,
    include_archived: bool = False,
):
    from backend.services.engine.qlib_app.services.rd_agent_persistence import (
        AlphaMiningTaskPersistence,
    )
    from backend.shared.secret_redaction import redact_data

    user_id, tenant_id = get_authenticated_identity(request)
    try:
        page = await AlphaMiningTaskPersistence().history_page(
            tenant_id=tenant_id,
            user_id=user_id,
            limit=limit,
            offset=offset,
            status=status,
            include_archived=include_archived,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(
        content=jsonable_encoder({"code": 200, "data": redact_data(page)}),
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/tasks/{task_id}")
async def get_task_status(task_id: str, request: Request):
    """查询演化任务状态（附带该任务已落库的结构化因子，供前端实时展示）"""
    status = await _require_owned_task(task_id, request)
    auth_user_id, _ = get_authenticated_identity(request)
    try:
        status["factors"] = await persistence.list_factors(
            user_id=auth_user_id, task_id=task_id, limit=20,
        )
    except Exception:
        logger.exception("[alpha-agent] list factors for task %s failed", task_id)
        status["factors"] = []
    return {"code": 200, "data": status}


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, request: Request):
    """取消演化任务"""
    await _require_owned_task(task_id, request)
    launcher = get_launcher()
    ok = await launcher.cancel_task(task_id)
    if not ok:
        raise HTTPException(status_code=400, detail="无法取消任务（可能已完成或不存在）")
    return {"code": 200, "data": {"task_id": task_id, "status": "cancelled"}}


@router.get("/tasks/{task_id}/log")
async def get_task_log(
    task_id: str,
    request: Request,
    tail: int = Query(500, ge=1, le=5000, description="返回行数"),
    offset: int = Query(0, ge=0, description="从第N行开始返回（0-based）"),
):
    """获取任务的详细子进程日志（分页读取）"""
    await _require_owned_task(task_id, request)
    launcher = get_launcher()
    log_content = await launcher.get_task_log(task_id, tail=0)
    if log_content is None:
        raise HTTPException(status_code=404, detail=f"Task {task_id} log not found")
    all_lines = log_content.splitlines()
    total = len(all_lines)
    # offset-based slicing: return lines[offset:offset+tail]
    end = min(offset + tail, total)
    lines = all_lines[offset:end]
    return {
        "code": 200,
        "data": {
            "task_id": task_id,
            "lines": lines,
            "total": total,
        },
    }


@router.get("/tasks")
async def list_tasks(
    request: Request,
    user_id: str | None = Query(None, description="已废弃：身份取自 JWT，仅用于防伪校验"),
    market: str | None = Query(None, description="按市场过滤"),
):
    """列出当前用户的演化任务"""
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    assert_identity_not_spoofed(
        auth_user_id=auth_user_id,
        auth_tenant_id=auth_tenant_id,
        provided_user_id=user_id,
    )
    launcher = get_launcher()
    tasks = await launcher.list_tasks(user_id=auth_user_id)
    if market:
        tasks = [t for t in tasks if t.get("market") == market]
    return {"code": 200, "data": {"tasks": tasks, "total": len(tasks)}}


@router.get("/factors")
async def list_factors(
    request: Request,
    user_id: str | None = Query(
        None, description="已废弃：身份取自 JWT，仅用于防伪校验"
    ),
    market: str | None = Query(None, description="按市场过滤"),
    universe: str | None = Query(None, description="按股票池过滤"),
    status: str | None = Query(
        None, description="按状态过滤: pending/backtesting/completed/failed"
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    search: str | None = Query(None, max_length=200),
    quality: str | None = Query(None, pattern="^(high|medium|low)$"),
    archived: bool = Query(False, description="仅查看本人已归档因子"),
):
    """列出当前用户已生成的因子（支持服务端分页、搜索、质量筛选与归档视图）"""
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    assert_identity_not_spoofed(
        auth_user_id=auth_user_id,
        auth_tenant_id=auth_tenant_id,
        provided_user_id=user_id,
    )
    page = await persistence.factor_page(
        user_id=auth_user_id,
        tenant_id=auth_tenant_id,
        status=status,
        market=market,
        universe=universe,
        limit=limit,
        offset=offset,
        search=search,
        quality=quality,
        archived=archived,
    )
    factors = await _decorate_factor_rows(
        page["factors"], tenant_id=auth_tenant_id, user_id=auth_user_id
    )
    return {"code": 200, "data": {**page, "factors": factors}}


async def _decorate_factor_rows(
    rows: list[dict], *, tenant_id: str, user_id: str
) -> list[dict]:
    """Add maturity and six-dimensional tags from current owner's evidence."""
    from backend.services.engine.alpha_agent.factor_jobs import (
        AlphaFactorJobPersistence,
    )
    from backend.shared.factor_lifecycle import (
        MATURITY_UNKNOWN,
        STATE_OBSERVING,
        lifecycle_view,
        redact_blind_readings,
    )
    from backend.shared.factor_tags import derive_tags
    from backend.shared.utc_datetime import to_utc_iso, utc_now

    factor_ids = [str(row.get("factor_id") or "") for row in rows]
    factor_ids = [factor_id for factor_id in factor_ids if factor_id]
    jobs = AlphaFactorJobPersistence()
    first_completed: dict[str, datetime] = {}
    ledger_degraded = False
    try:
        first_completed = await jobs.first_completed_backtest_at(
            factor_ids, tenant_id=tenant_id, user_id=user_id
        )
    except Exception:
        ledger_degraded = True
        logger.warning("因子成熟度 run 证据查询失败，按盲窗口径隐藏读数", exc_info=True)
    active_validations: set[str] = set()
    try:
        active_validations = await jobs.active_validation_factor_ids(
            factor_ids, tenant_id=tenant_id, user_id=user_id
        )
    except Exception:
        logger.warning("活跃验证状态查询失败", exc_info=True)

    now = utc_now()
    decorated: list[dict] = []
    for row in rows:
        item = dict(row)
        factor_id = str(item.get("factor_id") or "")
        lifecycle = lifecycle_view(
            item,
            first_completed_run_at=first_completed.get(factor_id),
            now=now,
            has_active_validation=factor_id in active_validations,
        )
        if ledger_degraded or lifecycle["state"] == STATE_OBSERVING:
            metadata = item.get("metadata")
            item["metadata"] = redact_blind_readings(metadata)
            lifecycle["last_eval"] = None
        item.pop("tenant_id", None)
        item.pop("user_id", None)
        item["lifecycle"] = lifecycle
        item["tags"] = derive_tags(
            item, maturity=(lifecycle.get("maturity") or MATURITY_UNKNOWN)
        )
        for field in ("created_at", "updated_at", "archived_at"):
            if isinstance(item.get(field), datetime):
                item[field] = to_utc_iso(item[field])
        decorated.append(item)
    return decorated


@router.get("/factors/{factor_id}")
async def get_factor(factor_id: str, request: Request):
    """获取单个因子详情"""
    factor = await _require_owned_factor(factor_id, request)
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    decorated = await _decorate_factor_rows(
        [factor], tenant_id=auth_tenant_id, user_id=auth_user_id
    )
    return {"code": 200, "data": decorated[0]}


def _resolve_factory_manifest() -> Path:
    """因子工厂 MANIFEST.csv 路径（quantcustom 用户自定义数据集）。"""
    root = os.getenv("QM_QUANTCUSTOM_DATA_DIR") or "/data/quantcustom"
    return Path(root) / "6_ml_datasets" / "l1_factors" / "MANIFEST.csv"


def _to_float(value: object) -> float | None:
    try:
        f = float(value)  # type: ignore[arg-type]
        return f if f == f else None  # 过滤 NaN
    except (TypeError, ValueError):
        return None


@router.get("/factory-factors")
async def list_factory_factors(request: Request):
    """列出因子工厂产出的表达式因子（只读，来自 quantcustom MANIFEST.csv）。

    工厂因子是共享的批量产出（不属某个用户），只展示、不提供回测/训练操作。
    """
    import csv

    get_authenticated_identity(request)  # 复用统一鉴权（与 /factors 一致）

    manifest = _resolve_factory_manifest()
    if not manifest.is_file():
        return {"code": 200, "data": {"factors": [], "total": 0, "generated_at": None}}

    factors: list[dict] = []
    with manifest.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            name = (row.get("factor_name") or "").strip()
            if not name:
                continue
            expr = (row.get("expression") or "").strip()
            factors.append({
                "factor_id": f"factory:{name}",
                "factor_name": name,
                "factor_expression": expr,
                "factor_formulation": expr,
                "factor_code": "",
                "ic_value": _to_float(row.get("ic")),
                "icir": _to_float(row.get("icir")),
                "coverage": _to_float(row.get("coverage")),
                "rank_ic": None,
                "status": "completed",
                "market": "a_share",
                "universe": "all_a",
                "source": "factor_factory",
                "read_only": True,
                "metadata": {
                    "source": "factor_factory",
                    "read_only": True,
                    "field": row.get("field") or "",
                    "icir": _to_float(row.get("icir")),
                    "coverage": _to_float(row.get("coverage")),
                },
            })
    factors.sort(key=lambda x: abs(x.get("ic_value") or 0.0), reverse=True)
    return {
        "code": 200,
        "data": {
            "factors": factors,
            "total": len(factors),
            "generated_at": datetime.fromtimestamp(manifest.stat().st_mtime).isoformat(),
        },
    }


@router.post("/factors/{factor_id}/explain")
async def explain_factor(factor_id: str, request: Request):
    """用 LLM 中文解释因子含义"""
    factor = await _require_owned_factor(factor_id, request, for_write=True)

    # Check if explanation already exists
    metadata = factor.get("metadata") or {}
    if metadata.get("explanation"):
        return {"code": 200, "data": {"explanation": metadata["explanation"], "cached": True}}

    factor_name = factor.get("factor_name", "unknown")
    factor_code = factor.get("factor_code", "")
    factor_formulation = metadata.get("factor_formulation", "")

    from backend.services.engine.alpha_agent.llm_client import chat as llm_chat

    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    llm_config, _ = await _resolve_effective_llm_config(auth_user_id, auth_tenant_id)
    if llm_config is None:
        raise HTTPException(
            status_code=412,
            detail="未配置 LLM API Key：可在个人中心「其他设置 → AI 服务配置」填写，或在服务器 .env 配置。",
        )

    prompt = f"""请用中文简洁地解释以下量化因子。输出格式：
1. **含义**：一句话概括
2. **金融直觉**：为什么这个因子可能有效
3. **适用场景**：在什么市场环境下表现较好
4. **预期方向**：因子值高/低时预示什么

因子名称：{factor_name}
因子公式：{factor_formulation or factor_code[:500]}

请直接输出解释，不要重复因子公式。"""

    try:
        explanation = await llm_chat(
            [{"role": "user", "content": prompt}],
            max_tokens=500,
            temperature=0.3,
            timeout=30,
            config=llm_config,
        )
    except httpx.HTTPStatusError as e:
        logger.error("LLM explain failed: status=%s body=%s", e.response.status_code, e.response.text[:300])
        raise HTTPException(status_code=502, detail=f"LLM 服务返回错误 ({e.response.status_code})，请检查 API Key 配置") from e
    except Exception as e:
        logger.error("LLM explain failed: %s", e)
        raise HTTPException(status_code=500, detail="LLM 解释失败，请稍后重试") from e

    # Store explanation in metadata
    metadata["explanation"] = explanation
    await persistence.update_factor_metrics(factor_id, metadata=metadata)

    return {"code": 200, "data": {"explanation": explanation, "cached": False}}


@router.post("/factors/{factor_id}/backtest")
async def backtest_factor(
    factor_id: str,
    request: Request,
    start_date: str | None = None,
    end_date: str | None = None,
    universe: str | None = Query("csi300", description="回测股票池: csi300, csi500, csi1000, sse50, gem, star, csi800, all_a"),
    data_source: Literal["qlib_bin", "parquet"] = "qlib_bin",
):
    """使用 Qlib 或挖掘同源的 Parquet 面板验证因子。"""
    factor = await _require_owned_factor(factor_id, request, for_write=True)

    if not factor.get("factor_code"):
        raise HTTPException(status_code=400, detail="因子代码为空，无法回测")

    if factor_id in _running_backtests:
        return {
            "code": 200,
            "data": {
                "factor_id": factor_id,
                "status": "backtesting",
                "message": "回测已在进行中",
            },
        }

    market = factor.get("market") or "a_share"
    await persistence.update_factor_metrics(factor_id, status="backtesting")
    _running_backtests.add(factor_id)

    asyncio.create_task(
        _run_factor_backtest(
            factor_id,
            factor.get("factor_code") or "",
            market=market,
            data_source=data_source,
            owner=get_authenticated_identity(request),
            start_date=start_date,
            end_date=end_date,
            universe=universe or "csi300",
        )
    )

    return {
        "code": 200,
        "data": {
            "factor_id": factor_id,
            "status": "backtesting",
            "message": f"快速验证已触发: {factor.get('factor_name')} (market={market}, data_source={data_source})",
        },
    }


@router.post("/factors/{factor_id}/cancel")
async def cancel_backtest(factor_id: str, request: Request):
    """取消一个正在进行的回测：kill 子进程（不再等 600s 超时）并标记 cancelled"""
    factor = await _require_owned_factor(factor_id, request)
    if factor_id not in _running_backtests:
        return {"code": 200, "data": {"factor_id": factor_id, "status": factor.get("status"), "message": "回测未在运行"}}
    _backtest_cancelled.add(factor_id)
    proc = _backtest_processes.get(factor_id)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            for _ in range(10):
                if proc.poll() is not None:
                    break
                await asyncio.sleep(0.2)
            if proc.poll() is None:
                proc.kill()
                logger.warning("[alpha-backtest] force-killed subprocess for %s", factor_id)
        except ProcessLookupError:
            pass
        except Exception as e:
            logger.warning("[alpha-backtest] cancel kill %s failed: %s", factor_id, e)
    _running_backtests.discard(factor_id)
    try:
        await persistence.update_factor_metrics(
            factor_id,
            status="cancelled",
            metadata={"backtest_error": "cancelled_by_user"},
        )
    except Exception:
        pass
    return {"code": 200, "data": {"factor_id": factor_id, "status": "cancelled"}}


@router.post("/factors/{factor_id}/export")
async def export_factor_to_ide(
    factor_id: str,
    request: Request,
):
    """将因子代码导出到 AI-IDE 工作空间"""
    factor = await _require_owned_factor(factor_id, request)
    user_id, _ = get_authenticated_identity(request)

    factor_code = factor.get("factor_code") or ""
    if not factor_code.strip():
        raise HTTPException(status_code=400, detail="因子代码为空，无法导出")

    factor_name = factor.get("factor_name", "unnamed_factor")
    meta = factor.get("metadata") or {}

    # 生成带头部注释的完整 Python 文件
    header_lines = [
        '"""',
        f'Factor: {factor_name}',
        'Source: RD-Agent Alpha Research',
        f'IC: {factor.get("ic_value", "N/A")}',
        f'RankIC: {meta.get("rank_ic", "N/A")}',
        f'Sharpe: {factor.get("sharpe_ratio", "N/A")}',
        f'Market: {meta.get("market", "a_share")}',
        f'Description: {meta.get("description", "")[:200]}',
        '"""',
        '',
    ]
    full_code = "\n".join(header_lines) + factor_code

    # 保存到策略库
    from backend.shared.strategy_storage import get_strategy_storage_service
    svc = get_strategy_storage_service()
    file_name = f"factor_{factor_name}"
    res = await svc.save(
        user_id=user_id,
        name=file_name,
        code=full_code,
        metadata={
            "status": "DRAFT",
            "source": "alpha_research",
            "factor_id": factor_id,
            "description": f"Alpha Factor: {factor_name}",
            "tags": ["alpha", meta.get("market", "a_share")],
        },
    )

    return {
        "code": 200,
        "data": {
            "strategy_id": res["id"],
            "name": file_name,
            "message": f"因子 {factor_name} 已导出到 AI-IDE 工作空间",
        },
    }


@router.get("/stats")
async def get_stats(
    request: Request,
    market: str | None = Query(None, description="按市场过滤统计"),
):
    """当前用户的因子统计信息"""
    from sqlalchemy import text

    from backend.shared.database_manager_v2 import get_session

    auth_user_id, _ = get_authenticated_identity(request)

    conditions = ["user_id = :user_id"]
    params: dict = {"user_id": auth_user_id}
    if market:
        conditions.append("market = :market")
        params["market"] = market
    where_clause = "WHERE " + " AND ".join(conditions)

    async with get_session(read_only=True) as session:
        rows = await session.execute(text(f"""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status = 'completed') AS completed,
                COUNT(*) FILTER (WHERE status = 'pending') AS pending,
                COUNT(*) FILTER (WHERE status = 'backtesting') AS backtesting,
                COUNT(*) FILTER (WHERE status = 'failed') AS failed,
                AVG(ic_value) FILTER (WHERE ic_value IS NOT NULL) AS avg_ic,
                AVG(sharpe_ratio) FILTER (WHERE sharpe_ratio IS NOT NULL) AS avg_sharpe,
                MAX(ic_value) AS best_ic,
                MAX(sharpe_ratio) AS best_sharpe
            FROM rd_agent_factors
            {where_clause}
        """), params)
        row = rows.mappings().first()

    if not row:
        return {"code": 200, "data": {}}

    data = dict(row)
    for key in ("avg_ic", "best_ic", "avg_sharpe", "best_sharpe"):
        if data.get(key) is not None:
            data[key] = round(float(data[key]), 4)
    return {"code": 200, "data": data}


@router.get("/data-summary")
async def get_data_summary():
    """返回 QuantDB 数据可用性摘要（日期范围、股票池、数据集）"""
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
        hub = QuantDBDataHub.get_instance()
        summary = hub.get_data_summary()
        return {"code": 200, "data": summary}
    except Exception as e:
        logger.warning("Failed to get data summary: %s", e)
        return {"code": 200, "data": {"available": False, "error": str(e)[:200]}}


@router.get("/factor-categories")
async def get_factor_categories():
    """返回 L1 因子类别（从 feature catalog 加载）"""
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
        hub = QuantDBDataHub.get_instance()
        categories = hub.fetch_l1_factor_categories()
        return {"code": 200, "data": categories}
    except Exception as e:
        logger.warning("Failed to get factor categories: %s", e)
        return {"code": 200, "data": {"categories": []}}


@router.get("/universes")
async def get_universes(request: Request):
    """返回可用股票池及股票数（内置指数 + 用户可见的全局自定义池）"""
    universes: dict[str, dict] = {}
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        hub = QuantDBDataHub.get_instance()
        summary = hub.get_data_summary()
        for code, meta in (summary.get("universes") or {}).items():
            universes[code] = {
                "count": meta.get("count", 0) if isinstance(meta, dict) else 0,
                "indexSymbol": meta.get("indexSymbol") if isinstance(meta, dict) else None,
                "is_system": True,
            }
    except Exception as e:
        logger.warning("Failed to get builtin universes: %s", e)

    try:
        from sqlalchemy import text

        from backend.shared.database_manager_v2 import get_session
        from backend.shared.stock_pool import repository as pool_repo

        user_id, tenant_id = get_authenticated_identity(request)
        async with get_session() as session:
            await pool_repo.ensure_tables(session)
            rows = (
                (
                    await session.execute(
                        text(
                            """
                    SELECT code, name, symbol_count, is_system
                      FROM qm_stock_pool
                     WHERE status <> 'archived'
                       AND market = 'CN'
                       AND (
                            scope = 'global'
                            OR (scope = 'tenant' AND tenant_id = :tenant_id)
                            OR (scope = 'user' AND owner_user_id = :user_id)
                       )
                     ORDER BY is_system DESC, code ASC
                    """
                        ),
                        {"tenant_id": tenant_id, "user_id": user_id},
                    )
                )
                .mappings()
                .all()
            )
        for row in rows:
            code = str(row["code"])
            if code in universes and row["is_system"]:
                continue
            universes[code] = {
                "count": int(row["symbol_count"] or 0),
                "indexSymbol": None,
                "is_system": bool(row["is_system"]),
                "name": str(row["name"] or code),
            }
    except Exception as e:
        logger.warning("Failed to merge custom stock pools: %s", e)

    return {"code": 200, "data": {"universes": universes}}


@router.get("/llm-config")
async def get_llm_config(request: Request):
    """返回当前生效的 LLM 配置状态（不回显完整 key）。

    优先级：当前用户个人中心「AI 服务配置」 > 服务器环境变量。
    """
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    cfg, source = await _resolve_effective_llm_config(auth_user_id, auth_tenant_id)
    if cfg is None:
        return {
            "code": 200,
            "data": {
                "configured": False,
                "reason": "未配置可用的 API Key：可在个人中心「其他设置 → AI 服务配置」填写，或在服务器 .env 配置",
            },
        }
    # 仅回显 key 末 4 位，避免泄露
    key = cfg.api_key
    masked = f"****{key[-4:]}" if len(key) >= 4 else "****"
    return {
        "code": 200,
        "data": {
            "configured": True,
            "source": source,
            "provider": cfg.protocol,
            "model": cfg.model,
            "base_url": cfg.base_url,
            "api_key_masked": masked,
        },
    }


# ---- 企业版下放：算法/数据集/研究经验 ----


@router.get("/algorithms")
async def list_mining_algorithms():
    """List validated algorithm capabilities without exposing runner paths."""
    from backend.services.engine.alpha_agent.algorithm_registry import list_algorithms

    public_fields = (
        "key",
        "name",
        "version",
        "desc",
        "vendor",
        "enabled",
        "tags",
        "markets",
        "freqs",
        "uses_datasets",
        "uses_llm",
        "requires_gpu",
        "progress_kind",
        "stages",
    )
    from backend.services.engine.alpha_agent.statistical.configuration import (
        statistical_config_payload,
    )

    algorithms = []
    for item in list_algorithms():
        if item.get("valid") is True:
            statistical_options = {}
            if item.get("key") == "statistical" and item.get("enabled"):
                try:
                    statistical_options[
                        "statistical_defaults"
                    ] = await asyncio.to_thread(statistical_config_payload)
                except Exception:
                    logger.exception("Statistical mining configuration is unavailable")
                    algorithms.append(
                        {
                            "key": "statistical",
                            "valid": False,
                            "error": "统计挖掘配置暂不可用，请联系平台维护人员",
                        }
                    )
                    continue
            algorithms.append(
                {
                    **{field: item[field] for field in public_fields},
                    "valid": True,
                    "supports_direction_batches": item.get("key") == "rdagent",
                    "supports_sampled_direction_batches": item.get("key") == "rdagent",
                    "supports_direction_quota": item.get("key") == "rdagent",
                    "supports_experience_memory": True,
                    "supports_variant_ledger": item.get("key") == "statistical",
                    **statistical_options,
                }
            )
        else:
            algorithms.append(
                {
                    "key": str(item.get("key") or "")[:64],
                    "valid": False,
                    "error": "算法配置无效，请联系平台维护人员",
                }
            )
    return {
        "code": 200,
        "data": {"algorithms": algorithms, "total": len(algorithms)},
    }


@router.get("/datasets")
async def list_mining_datasets(request: Request = None):
    """List the public datasets available through the sandbox's QuantDB SDK."""
    # OSS-ADAPT：开源版无远端挖掘节点，固定走本地 mining_catalog。
    from backend.services.engine.alpha_agent.mining_catalog import dataset_catalog
    from backend.services.engine.rd_agent.rd_loop_wrapper import RDLoopWrapper

    root_value = RDLoopWrapper._resolve_quantdb_dir()
    return await asyncio.to_thread(
        dataset_catalog, Path(root_value) if root_value else None,
    )


@router.get("/research/experience")
async def get_research_experience(    request: Request,
    universe: str | None = Query(default=None, min_length=1, max_length=128),
):
    """Read bounded, derived experience from this authenticated owner's records."""
    user_id, tenant_id = get_authenticated_identity(request)
    if universe is not None and not _universe_is_valid(universe):
        raise HTTPException(status_code=404, detail="股票池不可用")
    from backend.services.engine.alpha_agent.experience_memory import load_memory

    try:
        memory = await load_memory(
            tenant_id=tenant_id, user_id=user_id, universe=universe
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Private research experience could not be loaded")
        raise HTTPException(status_code=503, detail="本人研究经验暂不可用") from exc
    return {"code": 200, "data": memory}


@router.post("/preview")
async def preview_mining(request: Request, payload: dict):
    """Validate and summarize a mining request without admission or execution."""
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    from backend.services.engine.alpha_agent.algorithm_registry import (
        AlgorithmError,
        resolve_algorithm,
    )
    from backend.services.engine.alpha_agent.mining_windows import (
        build_mining_window_env,
    )

    try:
        parsed = MiningSubmitRequest.model_validate(payload)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    values = parsed.model_dump(exclude_none=True)
    algorithm_key = values.get("algorithm", "rdagent")
    from backend.services.engine.alpha_agent.direction_sampling import clean_directions

    try:
        preview_directions = clean_directions(values.get("directions", []))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    market = values.get("market", "a_share")
    freq = values.get("freq", "day")
    datasets = values.get("datasets")
    try:
        algorithm = resolve_algorithm(
            algorithm_key, market=market, freq=freq, datasets=datasets
        )
        # OSS-ADAPT：无远端挖掘节点，datasets 直接取请求值，不做远端解析。
        canonical_datasets: tuple[str, ...] = tuple(datasets or ())
        try:
            from backend.services.engine.rd_agent.market_adapters import get_adapter

            get_adapter(market)
        except ValueError as exc:
            raise ValueError(f"Unknown market: {market}") from exc
        universe = values.get("universe", "all_a")
        if market == "a_share" and not _universe_is_valid(universe):
            raise ValueError("所选股票池不可用或不属于当前用户")
        statistical_config = None
        if algorithm.key == "statistical":
            from backend.services.engine.alpha_agent.statistical.configuration import (
                STATISTICAL_PARAMETER_KEYS,
                statistical_config_payload,
            )

            if values.get("data_source") not in {None, "", "qlib_bin"}:
                raise ValueError("统计挖掘仅支持公共 Qlib 日线数据")
            statistical_config = await asyncio.to_thread(
                statistical_config_payload,
                {
                    key: values[key]
                    for key in STATISTICAL_PARAMETER_KEYS
                    if key in values
                },
            )
        window_env = build_mining_window_env(
            values.get("mining_start"),
            values.get("mining_end"),
            values.get("valid_start"),
            values.get("valid_end"),
        )
        # OSS-ADAPT：远端 admission 快照/窗口校验（mining_remote）跳过，单容器本地执行。
    except (AlgorithmError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if algorithm.key == "statistical" and not values.get("mining_start"):
        raise HTTPException(status_code=422, detail="统计挖掘必须提供挖掘日期范围")

    datasets_by_key = {}
    if canonical_datasets:
        from backend.services.engine.rd_agent.mining_datasets import DATASET_LABELS

        datasets_by_key = {key: DATASET_LABELS[key] for key in canonical_datasets}

    if window_env:
        window_preview = {
            "mode": "custom",
            "mining": [
                window_env["QM_MINING_WINDOW_START"],
                window_env["QM_MINING_WINDOW_END"],
            ],
            "train": [
                window_env["QM_QLIB_TRAIN_START"],
                window_env["QM_QLIB_TRAIN_END"],
            ],
            "valid": [
                window_env["QM_QLIB_VALID_START"],
                window_env["QM_QLIB_VALID_END"],
            ],
            "test": [
                window_env["QM_QLIB_TEST_START"],
                window_env["QM_QLIB_TEST_END"],
            ],
            "oos": (
                [
                    window_env["QM_VALIDATION_WINDOW_START"],
                    window_env["QM_VALIDATION_WINDOW_END"],
                ]
                if "QM_VALIDATION_WINDOW_START" in window_env
                else None
            ),
        }
    else:
        window_preview = {"mode": "server_default"}

    direction_weighting = (
        "blankness"
        if algorithm.key == "rdagent"
        and values.get("direction_mode") == "random"
        and preview_directions
        else None
    )
    direction_quota_preview = None
    if (
        algorithm.key == "rdagent"
        and values.get("direction_mode") == "quota"
        and preview_directions
    ):
        from backend.services.engine.alpha_agent import direction_quota
        from backend.shared.owner_scope import OwnerScope

        try:
            quota_owner = OwnerScope(auth_tenant_id, auth_user_id)
        except ValueError:
            quota_owner = None
        if quota_owner is not None:
            direction_quota_preview = await direction_quota.preview(
                owner=quota_owner,
                market=market,
                universe=universe,
                directions=preview_directions,
                n=1,
            )

    return {
        "code": 200,
        "data": {
            "algorithm": {
                "key": algorithm.key,
                "name": algorithm.name,
                "version": algorithm.version,
                "uses_llm": algorithm.uses_llm,
                "uses_datasets": algorithm.uses_datasets,
            },
            "market": market,
            "freq": freq,
            "universe": universe,
            "data_source": values.get("data_source") or "qlib_bin",
            "loop_n": values.get("loop_n", 3),
            "direction": values.get("direction", ""),
            "directions": preview_directions,
            "direction_mode": values.get("direction_mode", "selected"),
            "direction_weighting": direction_weighting,
            "direction_quota": direction_quota_preview,
            "datasets": datasets_by_key,
            "window": window_preview,
            "requires_llm": algorithm.uses_llm,
            "statistical_config": statistical_config,
        },
    }


# ---- 企业版下放：方向分解与批量派发 ----


@router.post("/directions/decompose")
async def decompose_mining_direction(payload: dict, request: Request):
    from backend.services.engine.alpha_agent.api_models import DirectionDecomposeRequest
    from backend.services.engine.alpha_agent.research_api import handle_decompose

    try:
        parsed = DirectionDecomposeRequest.model_validate(payload)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await handle_decompose(parsed, request)


@router.post("/directions/dispatch")
async def dispatch_mining_directions(payload: dict, request: Request) -> dict:
    from backend.services.engine.alpha_agent.api_models import DirectionBatchDispatchRequest

    try:
        parsed = DirectionBatchDispatchRequest.model_validate(payload)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _dispatch_mining_directions(parsed, request)


async def _queue_position(task_id: str, tenant_id: str, user_id: str) -> int | None:
    from backend.services.engine.qlib_app.services.rd_agent_persistence import (
        AlphaMiningTaskPersistence,
    )

    return await AlphaMiningTaskPersistence().queue_position(
        task_id, tenant_id=tenant_id, user_id=user_id
    )


async def _dispatch_mining_directions(payload, request: Request, *, selection_batch=None) -> dict:
    """Enqueue reviewed hypotheses in the owner's shared durable mining queue."""
    user_id, tenant_id = get_authenticated_identity(request)
    if not tenant_id or not user_id:
        raise HTTPException(status_code=401, detail="Authenticated owner is required")
    if payload.market == "a_share" and not _universe_is_valid(payload.universe):
        raise HTTPException(status_code=400, detail="本人股票池不存在或不可用")

    from backend.services.engine.alpha_agent.algorithm_registry import (
        AlgorithmError,
        resolve_algorithm,
    )
    from backend.services.engine.rd_agent.mining_datasets import resolve_datasets

    try:
        resolve_algorithm(
            "rdagent",
            market=payload.market,
            freq=payload.freq,
            datasets=payload.datasets,
        )
        datasets = list(resolve_datasets(payload.datasets))
    except (AlgorithmError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if payload.doc_id is not None:
        from backend.services.engine.alpha_agent.doc_store import DocStore

        source_doc = await DocStore().get_doc(
            payload.doc_id, tenant_id=tenant_id, user_id=user_id
        )
        if (
            source_doc is None
            or source_doc.get("status") != "organized"
            or source_doc.get("organize_state") != "completed"
            or not isinstance(source_doc.get("organized_payload"), dict)
        ):
            raise HTTPException(
                status_code=409,
                detail="本人文档尚无已确认的整理结果，无法批量派发挖掘",
            )

    seed_factor_ids = payload.seed_factor_ids or [None] * len(payload.directions)
    seed_factors_by_id: dict[str, dict] = {}
    unique_seed_ids = list(dict.fromkeys(value for value in seed_factor_ids if value))
    if unique_seed_ids:
        from backend.services.engine.alpha_agent.factor_pool import (
            FactorPoolPersistence,
        )

        try:
            seed_rows = await FactorPoolPersistence().get_seed_factors(
                unique_seed_ids,
                tenant_id=tenant_id,
                user_id=user_id,
                market=payload.market,
                universe=payload.universe,
            )
        except LookupError as exc:
            raise HTTPException(
                status_code=404, detail="Parent factor not found"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        seed_factors_by_id = {str(row["factor_id"]): row for row in seed_rows}

    llm_config, _llm_source = await _resolve_effective_llm_config(user_id, tenant_id)
    if llm_config is None:
        raise HTTPException(
            status_code=412,
            detail="未配置 LLM API Key：可在个人中心「其他设置 → AI 服务配置」填写（与 AI-IDE 共用），"
            "或在服务器 .env 配置 DEEPSEEK_API_KEY / AI_IDE_LLM_API_KEY / OPENAI_API_KEY。",
        )
    try:
        from backend.shared.storage_quota import check_user_quota
    except ImportError:
        check_user_quota = None
    if check_user_quota is not None:
        from backend.shared.storage_quota import StorageQuotaExceeded

        launcher = get_launcher()
        try:
            check_user_quota(
                launcher._log_dir,
                tenant_id,
                user_id,
                quota_gb=float(os.getenv("FACTOR_QUOTA_GB", "30")),
            )
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, StorageQuotaExceeded):
                raise HTTPException(
                    status_code=507,
                    detail={"code": "QUOTA_EXCEEDED", "retryable": False},
                ) from exc
            raise HTTPException(status_code=503, detail="存储配额暂时无法核验") from exc

    from backend.services.engine.alpha_agent.task_spec import (
        IdempotencyConflict,
        MiningTaskSpec,
    )

    batch_id = str(payload.batch_id)
    items: list[dict] = []
    started = queued = failed = 0
    for index, direction in enumerate(payload.directions):
        namespace = "doc-batch" if payload.doc_id is not None else "direction-batch"
        if selection_batch is not None:
            namespace = "sample-batch"
        request_key = f"{namespace}:{batch_id}:{index}"
        seed_factor_id = seed_factor_ids[index]
        item_seed_factors = (
            [seed_factors_by_id[seed_factor_id]] if seed_factor_id else []
        )
        item_seed_ids = [seed_factor_id] if seed_factor_id else []
        request_parameters = {
            "algorithm": "rdagent",
            "market": payload.market,
            "universe": payload.universe,
            "loop_n": payload.loop_n,
            "direction": direction,
            "batch_id": batch_id,
            "batch_size": len(payload.directions),
            "batch_index": index,
            "seed_factor_ids": item_seed_ids,
        }
        if payload.doc_id is not None:
            request_parameters["doc_id"] = payload.doc_id
        if selection_batch is not None:
            request_parameters["selection_batch_id"] = batch_id
        execution_options = {
            "data_source": payload.data_source,
            "freq": payload.freq,
            "datasets": datasets,
            "mining_start": payload.mining_start,
            "mining_end": payload.mining_end,
            "valid_start": payload.valid_start,
            "valid_end": payload.valid_end,
        }
        request_parameters.update(
            (key, value)
            for key, value in execution_options.items()
            if key in payload.model_fields_set
        )
        # OSS-ADAPT：单容器无 mining_remote admission 快照，data_snapshot 置空；
        # 落库后由 engine 内队列泵（factor-mining-queue）本地执行。
        parameters = dict(request_parameters)
        parameters["seed_factors"] = item_seed_factors
        try:
            from backend.services.engine.alpha_agent.resource_budget import (
                AlphaQueueFull,
                submit_budget,
            )
            from backend.services.engine.qlib_app.services.rd_agent_persistence import (
                AlphaMiningTaskPersistence,
            )

            specification = MiningTaskSpec.build(
                algorithm="rdagent",
                algorithm_version="rdagent",
                request=request_parameters,
                params=parameters,
                data_snapshot={},
                request_key=request_key,
            )
            task_id = uuid.uuid4().hex[:16]
            budget = submit_budget(task_id, tenant_id, user_id)
            store = AlphaMiningTaskPersistence()
            try:
                admitted_task_id = await store.create(
                    task_id,
                    tenant_id,
                    user_id,
                    specification=specification,
                    market=payload.market,
                    universe=payload.universe,
                    loop_n=payload.loop_n,
                    direction=direction,
                    data_source=payload.data_source or "",
                    source_doc_id=payload.doc_id,
                    status="queued",
                    phase="queued",
                    progress="等待前序任务完成",
                    executor_json="{}",
                )
            except Exception:
                try:
                    from backend.services.engine.alpha_agent.resource_budget import (
                        POOL as alpha_pool,
                    )

                    budget.store.cancel_queued(alpha_pool, task_id, tenant_id, user_id)
                except Exception:  # noqa: BLE001
                    pass
                raise
            task_id = admitted_task_id or task_id
            persisted = await store.get(
                task_id, tenant_id=tenant_id, user_id=user_id, consistent=True
            )
            if persisted is None:
                raise RuntimeError("任务状态暂时无法核验")
            status = persisted["status"]
            is_queued = status in {"pending", "queued"}
            item_error = None
            if status in {"failed", "cancelled"}:
                failed += 1
                item_error = "此幂等任务已进入终态；请核查任务详情后用新批次重试"
            elif is_queued:
                queued += 1
            else:
                started += 1
            items.append(
                {
                    "index": index,
                    "direction": direction,
                    "task_id": task_id,
                    "seed_factor_ids": item_seed_ids,
                    "status": status,
                    "queued": is_queued,
                    "queue_position": await _queue_position(
                        task_id, tenant_id, user_id
                    ),
                    "error": item_error,
                }
            )
        except IdempotencyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 -- preserve other item receipts
            if isinstance(exc, AlphaQueueFull):
                message = "因子挖掘队列暂不可用"
            elif isinstance(exc, ValueError):
                message = str(exc)
            else:
                message = "本方向派发失败，可用相同批次 ID 安全重试"
            logger.warning(
                "[alpha-agent] direction dispatch failed owner=%s/%s batch=%s index=%d error=%s",
                tenant_id,
                user_id,
                batch_id,
                index,
                type(exc).__name__,
            )
            failed += 1
            items.append(
                {
                    "index": index,
                    "direction": direction,
                    "task_id": None,
                    "status": "failed",
                    "queued": False,
                    "queue_position": None,
                    "error": message,
                }
            )

    return {
        "code": 200,
        "data": {
            "batch_id": batch_id,
            "items": items,
            "started": started,
            "queued": queued,
            "failed": failed,
        },
    }


# ---- 企业版下放：存储配额、提交回查、任务历史 ----


@router.get("/storage")
async def factor_mining_storage(request: Request):
    """Return only the authenticated user's factor-mining artifact quota."""
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    try:
        from backend.shared.storage_quota import user_usage_bytes

        launcher = get_launcher()
        quota_gb = float(os.getenv("FACTOR_QUOTA_GB", "30"))
        used_bytes = await asyncio.to_thread(
            user_usage_bytes, launcher._log_dir, auth_tenant_id, auth_user_id
        )
        quota_bytes = None if quota_gb < 0 else int(quota_gb * (1024**3))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="存储用量暂时无法核验") from exc
    return {
        "code": 200,
        "data": {
            "used_bytes": used_bytes,
            "quota_bytes": quota_bytes,
            "used_gb": round(used_bytes / (1024**3), 3),
            "quota_gb": None if quota_gb < 0 else quota_gb,
            "unlimited": quota_gb < 0,
            "remaining_bytes": (
                None if quota_bytes is None else max(0, quota_bytes - used_bytes)
            ),
        },
    }


@router.post("/storage/cleanup")
async def cleanup_factor_mining_artifacts(request: Request):
    """Preview or admit a durable cleanup; HTTP never deletes workspace files."""
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    if not auth_tenant_id or not auth_user_id:
        raise HTTPException(status_code=401, detail="Authenticated owner is required")
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422, detail="请求体必须是 JSON") from exc
    task_ids = payload.get("task_ids") if isinstance(payload, dict) else None
    confirm = payload.get("confirm") if isinstance(payload, dict) else None
    if (
        not isinstance(task_ids, list)
        or not task_ids
        or len(task_ids) > 20
        or any(not isinstance(item, str) or not item.strip() for item in task_ids)
    ):
        raise HTTPException(status_code=422, detail="task_ids 必须为 1–20 个任务 ID")
    if confirm is not None and not isinstance(confirm, bool):
        raise HTTPException(status_code=422, detail="confirm 必须是布尔值")
    if len(set(task_ids)) != len(task_ids):
        raise HTTPException(status_code=422, detail="task_ids 不能重复")
    if set(payload) - {"task_ids", "confirm", "preview_token"}:
        raise HTTPException(status_code=422, detail="清理请求包含未知字段")
    token = payload.get("preview_token")
    if token is not None and (
        not isinstance(token, str)
        or len(token) != 64
        or any(char not in "0123456789abcdef" for char in token)
    ):
        raise HTTPException(status_code=422, detail="preview_token 格式无效")

    from backend.shared.owner_path import owner_segment
    from backend.shared.owner_scope import OwnerScope
    from backend.services.engine.alpha_agent.artifact_cleanup import (
        ArtifactCleanupConflict,
        attach_cleanup,
        preview,
    )
    from backend.services.engine.alpha_agent.factor_jobs import (
        AlphaFactorJobPersistence,
        FactorJobIdempotencyConflict,
        FactorJobQueueFull,
    )
    from backend.services.engine.alpha_agent.factor_job_api import _public

    owner = OwnerScope(auth_tenant_id, auth_user_id)
    try:
        for task_id in task_ids:
            if owner_segment(task_id) != task_id:
                raise ValueError("任务 ID 含非法字符")
        jobs = AlphaFactorJobPersistence()
        key = request.headers.get("Idempotency-Key", "").strip() or token or None

        def receipt(job):
            frozen = job["request_snapshot"]["request"]
            items = [
                {"task_id": item["task_id"], "size_bytes": item["size_bytes"]}
                for item in frozen["items"]
            ]
            return JSONResponse(
                status_code=202,
                content={
                    "code": 202,
                    "data": {
                        "confirmed": True,
                        "job": _public(job),
                        "items": items,
                        "total_bytes": sum(item["size_bytes"] for item in items),
                        "note": "清理作业已接收，可在任务中心查看进度；文件删除不可恢复。",
                    },
                    "dispatch": "durable_outbox",
                },
            )

        if confirm is True and key:
            existing = await jobs.get_by_request_key(
                key,
                tenant_id=owner.tenant_id,
                user_id=owner.user_id,
            )
            if existing:
                frozen = existing["request_snapshot"]["request"]
                if (
                    existing["kind"] != "cleanup"
                    or frozen.get("task_ids") != sorted(task_ids)
                    or (token is not None and frozen.get("preview_token") != token)
                ):
                    raise FactorJobIdempotencyConflict("幂等键已用于其他清理请求")
                return receipt(existing)
        root = Path(get_launcher()._log_dir)
        approved = await preview(root, owner, task_ids)
        if confirm is True and token is not None and token != approved["preview_token"]:
            raise ArtifactCleanupConflict("预览后产物已变化，请重新预览")
        if confirm is not True:
            return {
                "code": 200,
                "data": {
                    "confirmed": False,
                    "preview_token": approved["preview_token"],
                    "items": [
                        {"task_id": item["task_id"], "size_bytes": item["size_bytes"]}
                        for item in approved["items"]
                    ],
                    "total_bytes": approved["total_bytes"],
                    "note": "清理不可恢复的任务文件；保留任务、规格、结果、因子代码及训练引用。",
                },
            }

        def attach(session, job_id):
            attach_cleanup(session, owner=owner, job_id=job_id, items=approved["items"])

        job_id = await jobs.create(
            tenant_id=owner.tenant_id,
            user_id=owner.user_id,
            kind="cleanup",
            request={
                "task_ids": sorted(task_ids),
                "items": approved["items"],
                "preview_token": approved["preview_token"],
                "root_binding": approved["root_binding"],
            },
            request_key=key,
            on_created=attach,
        )
        job = await jobs.get(
            job_id, tenant_id=owner.tenant_id, user_id=owner.user_id, consistent=True
        )
        if job is None:
            raise RuntimeError("Cleanup receipt is missing")
        return receipt(job)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ArtifactCleanupConflict, FactorJobIdempotencyConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FactorJobQueueFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="清理作业暂时无法核验或入队"
        ) from exc


@router.get("/submissions/by-request-key")
async def mining_submission_by_request_key(
    request: Request, request_key: str = Query(..., min_length=1, max_length=128)
):
    """Read back the caller's original submission, including terminal tasks."""
    from backend.services.engine.qlib_app.services.rd_agent_persistence import (
        AlphaMiningTaskPersistence,
    )
    from backend.services.engine.alpha_agent.public_task import public_task
    from backend.shared.secret_redaction import redact_data

    user_id, tenant_id = get_authenticated_identity(request)
    task = await AlphaMiningTaskPersistence().get_by_request_key(
        request_key, tenant_id=tenant_id, user_id=user_id
    )
    if task is None:
        raise HTTPException(status_code=404, detail="Mining submission not found")
    return JSONResponse(
        content=jsonable_encoder({"code": 200, "data": redact_data(public_task(task))}),
        headers={"Cache-Control": "private, no-store"},
    )


@router.post("/tasks/{task_id}/archive")
async def archive_mining_task(task_id: str, request: Request):
    """Archive an owned terminal mining task without deleting its evidence."""
    from backend.services.engine.qlib_app.services.rd_agent_persistence import (
        AlphaMiningTaskPersistence,
    )

    user_id, tenant_id = get_authenticated_identity(request)
    try:
        archived = await AlphaMiningTaskPersistence().archive_terminal(
            task_id, tenant_id=tenant_id, user_id=user_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not archived:
        raise HTTPException(status_code=404, detail="Mining task not found")
    return {"code": 200, "data": {"task_id": task_id, "archived": True}}


@router.post("/tasks/{task_id}/restore")
async def restore_mining_task(task_id: str, request: Request):
    """Restore an owned archived terminal task to the visible history."""
    from backend.services.engine.qlib_app.services.rd_agent_persistence import (
        AlphaMiningTaskPersistence,
    )

    user_id, tenant_id = get_authenticated_identity(request)
    try:
        restored = await AlphaMiningTaskPersistence().restore_terminal(
            task_id, tenant_id=tenant_id, user_id=user_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not restored:
        raise HTTPException(status_code=404, detail="Mining task not found")
    return {"code": 200, "data": {"task_id": task_id, "archived": False}}


@router.get("/tasks/{task_id}/result")
async def get_task_result(task_id: str, request: Request):
    """Return both algorithm output and persisted factors in the verified owner scope."""
    await _require_owned_task(task_id, request)
    user_id, tenant_id = get_authenticated_identity(request)
    from backend.services.engine.qlib_app.services.rd_agent_persistence import (
        AlphaMiningTaskPersistence,
    )
    from backend.shared.secret_redaction import redact_data

    store = AlphaMiningTaskPersistence()
    task = await store.get_for_owner_with_spec(
        task_id, tenant_id=tenant_id, user_id=user_id
    )
    if task is None:
        raise HTTPException(status_code=404, detail="Mining task not found")
    algorithm = task.get("algorithm") or "rdagent"
    result = await store.get_result(task_id, tenant_id=tenant_id, user_id=user_id)
    persisted_factors = await persistence.list_factors(
        user_id=user_id,
        task_id=task_id,
        limit=200,
    )
    factors = [
        {
            "factor_id": str(factor.get("factor_id") or ""),
            "factor_name": str(factor.get("factor_name") or ""),
            "factor_formulation": str(factor.get("factor_formulation") or "")[:2000],
            "status": str(factor.get("status") or "unknown"),
            "rank_ic": factor.get("rank_ic"),
            "factor_revision_no": factor.get("factor_revision_no"),
        }
        for factor in persisted_factors
    ]
    return {
        "code": 200,
        "data": redact_data(
            {
                "task_id": task_id,
                "algorithm": algorithm,
                "status": task.get("status"),
                "result": result,
                "factors": factors,
            }
        ),
    }


@router.get("/tasks/{task_id}/log/stream")
async def stream_task_log(
    task_id: str,
    request: Request,
    tail_lines: int = Query(200, ge=0, le=2000, description="首帧回看的日志行数"),
) -> StreamingResponse:
    """SSE 增量推送任务子进程日志（文件为事实源，按字节偏移只读新增）。"""
    import time as _time

    from backend.shared.sse_guard import guard_sse, identity_from_request

    await _require_owned_task(task_id, request)
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    from backend.services.engine.alpha_agent.log_stream import stream_log
    from backend.services.engine.qlib_app.services.rd_agent_persistence import (
        AlphaMiningTaskPersistence,
    )

    launcher = get_launcher()
    log_path = launcher.task_log_path(
        task_id, tenant_id=auth_tenant_id, user_id=auth_user_id
    )
    store = AlphaMiningTaskPersistence()
    terminal = {"value": False, "checked_at": 0.0}

    async def is_done() -> bool:
        if terminal["value"]:
            return True
        now = _time.monotonic()
        if now - terminal["checked_at"] < 3.0:
            return False
        terminal["checked_at"] = now
        record = await store.get(
            task_id, tenant_id=auth_tenant_id, user_id=auth_user_id
        )
        if str((record or {}).get("status") or "") in {
            "completed",
            "failed",
            "cancelled",
        }:
            terminal["value"] = True
            return True
        return False

    return StreamingResponse(
        guard_sse(
            identity_from_request(request),
            stream_log(log_path, tail_lines=tail_lines, is_done=is_done),
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "private, no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/tasks/{task_id}/trajectory")
async def get_task_trajectory(task_id: str, request: Request):
    """Read the current owner's RD-Agent loop and phase artifact summary."""
    from backend.shared.secret_redaction import redact_data

    task = await _require_owned_task(task_id, request)
    user_id, tenant_id = get_authenticated_identity(request)
    launcher = get_launcher()
    from backend.services.engine.alpha_agent.trajectory_store import load_trajectory

    try:
        trajectory = await load_trajectory(
            task=task,
            root=launcher._log_dir,
            tenant_id=tenant_id,
            user_id=user_id,
        )
    except (FileNotFoundError, ValueError):
        raise HTTPException(
            status_code=404, detail="Task trajectory not found"
        ) from None
    return {"code": 200, "data": redact_data(trajectory)}


# ---- 企业版下放：因子归档/生命周期/版本 ----


async def _set_factor_archived(
    factor_id: str, request: Request, *, archived: bool, reason: str
) -> dict:
    from backend.services.engine.alpha_agent.factor_visibility import (
        FactorVisibilityConflict,
        FactorVisibilityStore,
    )

    user_id, tenant_id = get_authenticated_identity(request)
    try:
        result = await FactorVisibilityStore().set_archived(
            factor_id,
            tenant_id=tenant_id,
            user_id=user_id,
            archived=archived,
            reason=reason,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Factor not found") from exc
    except FactorVisibilityConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"code": 200, "data": {**result, "history_preserved": True}}


@router.post("/factors/{factor_id}/archive")
async def archive_factor(factor_id: str, payload: dict, request: Request) -> dict:
    reason = payload.get("reason", "") if isinstance(payload, dict) else ""
    return await _set_factor_archived(
        factor_id, request, archived=True, reason=reason
    )


@router.post("/factors/{factor_id}/restore")
async def restore_factor(factor_id: str, payload: dict, request: Request) -> dict:
    reason = payload.get("reason", "") if isinstance(payload, dict) else ""
    return await _set_factor_archived(
        factor_id, request, archived=False, reason=reason
    )


@router.delete("/factors/{factor_id}")
async def archive_factor_legacy(factor_id: str, request: Request) -> dict:
    """Preserve frozen references when older clients request factor deletion."""
    return await _set_factor_archived(
        factor_id, request, archived=True, reason="兼容客户端归档"
    )


@router.post("/factors/{factor_id}/lifecycle/evaluate")
async def evaluate_factor_lifecycle(
    factor_id: str,
    request: Request,
    apply: bool = Query(False, description="显式保存本人因子的评估与降权状态"),
):
    """Evaluate one factor using only the authenticated owner's completed run."""
    from backend.services.engine.alpha_agent.factor_jobs import (
        AlphaFactorJobPersistence,
    )
    from backend.shared.factor_lifecycle import (
        STATE_DOWNWEIGHTED,
        STATE_OBSERVING,
        evaluate_lifecycle,
    )
    from backend.shared.utc_datetime import utc_now

    factor = await _require_owned_factor(factor_id, request, for_write=True)
    user_id, tenant_id = get_authenticated_identity(request)
    jobs = AlphaFactorJobPersistence()
    try:
        evidence = await jobs.latest_completed_backtest_evidence(
            [factor_id], tenant_id=tenant_id, user_id=user_id
        )
        first_completed = await jobs.first_completed_backtest_at(
            [factor_id], tenant_id=tenant_id, user_id=user_id
        )
    except Exception as exc:
        logger.warning("因子生命周期证据读取失败", exc_info=True)
        raise HTTPException(status_code=503, detail="因子评估证据暂不可用") from exc

    evidence_row = evidence.get(factor_id) or {}
    result_snapshot = evidence_row.get("result")
    if isinstance(result_snapshot, str):
        try:
            import json

            result_snapshot = json.loads(result_snapshot)
        except (TypeError, ValueError):
            result_snapshot = None
    chart = result_snapshot.get("series") if isinstance(result_snapshot, dict) else None
    raw_series = chart.get("lifecycle_ic_series") if isinstance(chart, dict) else None
    series = raw_series if isinstance(raw_series, dict) else None
    now = utc_now()
    result = evaluate_lifecycle(
        factor,
        series=series,
        first_completed_run_at=first_completed.get(factor_id),
        now=now,
    )
    lifecycle = result["state_before"]
    if apply:
        try:
            await persistence.record_factor_lifecycle_evaluation(
                factor_id,
                result,
                evaluated_at=now,
                factor_revision_no=(
                    result_snapshot.get("factor_revision_no")
                    if isinstance(result_snapshot, dict)
                    and isinstance(result_snapshot.get("factor_revision_no"), int)
                    else None
                ),
                evidence_job_id=evidence_row.get("job_id") or None,
                user_id=user_id,
                tenant_id=tenant_id,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="因子不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            logger.warning("因子生命周期结果写入失败", exc_info=True)
            raise HTTPException(status_code=503, detail="因子评估结果暂未保存") from exc

    if lifecycle == STATE_OBSERVING:
        return {
            "code": 200,
            "data": {
                "factor_id": factor_id,
                "state": STATE_OBSERVING,
                "blind_until": result["blind_until"],
                "eval_status": "blind_window",
                "action": "none",
                "applied": apply,
            },
        }

    verdict = result["verdict"]
    latest = verdict.get("latest") or {}
    return {
        "code": 200,
        "data": {
            "factor_id": factor_id,
            "state": result["state_after"] if apply else lifecycle,
            "blind_until": result["blind_until"],
            "eval_status": result["eval_status"],
            "decision": verdict.get("decision"),
            "streak": verdict.get("streak"),
            "latest": latest,
            "readings": result["readings"],
            "action": result["action"],
            "applied": apply,
            "downweighted": (
                result["state_after"] == STATE_DOWNWEIGHTED
                if apply
                else lifecycle == STATE_DOWNWEIGHTED
            ),
        },
    }


@router.get("/factors/{factor_id}/lifecycle/history")
async def factor_lifecycle_history(
    factor_id: str,
    request: Request,
    limit: int = Query(50, ge=1, le=100),
    before_event_id: int | None = Query(None, gt=0),
):
    """Return a bounded page of this owner's lifecycle evaluation history."""
    from backend.services.engine.alpha_agent.factor_jobs import (
        AlphaFactorJobPersistence,
    )
    from backend.shared.factor_lifecycle import blind_until_of
    from backend.shared.utc_datetime import utc_now

    factor = await _require_owned_factor(factor_id, request)
    user_id, tenant_id = get_authenticated_identity(request)
    jobs = AlphaFactorJobPersistence()
    try:
        first_completed = await jobs.first_completed_backtest_at(
            [factor_id], tenant_id=tenant_id, user_id=user_id
        )
        events = await persistence.list_factor_lifecycle_events(
            factor_id,
            tenant_id=tenant_id,
            user_id=user_id,
            limit=limit,
            before_event_id=before_event_id,
        )
    except Exception as exc:
        logger.warning("因子生命周期历史读取失败", exc_info=True)
        raise HTTPException(status_code=503, detail="因子生命周期历史暂不可用") from exc

    created_at = factor.get("created_at")
    blind_until = blind_until_of(
        created_at=created_at if isinstance(created_at, datetime) else None,
        first_completed_run_at=first_completed.get(factor_id),
    )
    redact = blind_until is not None and utc_now() < blind_until
    data = []
    for event in events:
        item = {
            "event_id": int(event["event_id"]),
            "event_type": event["event_type"],
            "evaluated_at": event["evaluated_at"],
        }
        if redact:
            item["redacted"] = True
            item["eval_status"] = "blind_window"
        else:
            item.update(
                {
                    "factor_revision_no": event.get("factor_revision_no"),
                    "evidence_job_id": event.get("evidence_job_id"),
                    "event_snapshot": event.get("event_snapshot"),
                }
            )
        data.append(item)
    return {
        "code": 200,
        "data": {
            "events": data,
            "next_before_event_id": (
                data[-1]["event_id"] if len(data) == limit else None
            ),
        },
    }


@router.post("/factors/{factor_id}/lifecycle/restore")
async def restore_factor_lifecycle(
    factor_id: str,
    request: Request,
    reason: str = Query(..., min_length=1, max_length=500),
):
    """Clear a downweight override with an owner-attributed restore record."""
    await _require_owned_factor(factor_id, request, for_write=True)
    user_id, tenant_id = get_authenticated_identity(request)
    try:
        lifecycle = await persistence.restore_factor_lifecycle(
            factor_id,
            reason,
            user_id=user_id,
            tenant_id=tenant_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Factor not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("因子生命周期恢复失败", exc_info=True)
        raise HTTPException(status_code=503, detail="因子状态暂未恢复") from exc

    return {
        "code": 200,
        "data": {
            "factor_id": factor_id,
            "lifecycle": lifecycle,
        },
    }


@router.get("/factors/{factor_id}/revisions")
async def list_factor_revisions(
    factor_id: str,
    request: Request,
    limit: int = Query(50, ge=1, le=100),
):
    """列出本人因子不可变代码版本及其内容哈希。"""
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    await _require_owned_factor(factor_id, request)
    revisions = await persistence.list_factor_revisions(
        factor_id,
        tenant_id=auth_tenant_id,
        user_id=auth_user_id,
        limit=limit,
    )
    return {"code": 200, "data": {"revisions": revisions, "total": len(revisions)}}


_MARKET_TO_QLIB: dict[str, str] = {
    "a_share": "CN",
    "hong_kong": "HK",
    "us_stock": "US",
    "crypto": "CRYPTO",
    "futures": "FUTURES",
}

_QLIB_NATIVE_UNIVERSES = ("csi300", "csi500", "csi1000", "csi800", "etf_all")


def _detect_factor_kind(factor_code: str) -> str:
    """AST 预检：判断是 Qlib Factor 类还是 RD-Agent 函数式 (calculate_*)。

    不执行因子代码，只解析语法树。
    """
    import ast
    try:
        tree = ast.parse(factor_code)
    except SyntaxError as e:
        raise RuntimeError(f"因子代码语法错误: {e.msg} (line {e.lineno})") from e

    has_class = False
    has_calculate = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            name_lower = node.name.lower()
            if "factor" in name_lower or any(
                isinstance(n, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "name" for t in n.targets
                )
                for n in node.body
            ):
                has_class = True
        elif isinstance(node, ast.FunctionDef) and node.name.startswith("calculate_"):
            has_calculate = True

    if has_calculate:
        return "functional"
    if has_class:
        return "factor_class"
    return "unknown"


def _vectorized_daily_spearman_ic(
    f: "pd.Series", r: "pd.Series"
) -> tuple[float, float, float, float, int]:
    """向量化计算日度 Spearman IC（秩相关 = 秩的 Pearson）。

    不用每日 spearmanr() 调用，全表 groupby 一次算完。
    Returns: (ic_mean, rank_ic_median, icir, rank_icir, observations)

    口径与挖掘阶段 scripts/alpha_agent/run_rd_agent.py:compute_factor_ic 一致：
    ic = 日度秩相关均值，rank_ic = 其中位数，std = 该序列标准差(ddof=1)，
    icir = ic/std，rank_icir = rank_ic/std。
    """
    import numpy as np
    import pandas as pd

    if len(f) < 100 or len(r) < 100:
        return 0.0, 0.0, 0.0, 0.0, 0

    df = pd.DataFrame({"f": f.values, "r": r.values})
    # Qlib MultiIndex: [instrument, datetime]
    df["date"] = f.index.get_level_values(1)
    df = df[np.isfinite(df["f"]) & np.isfinite(df["r"])]
    if len(df) < 100:
        return 0.0, 0.0, 0.0, 0.0, 0

    # 每日 rank
    df["f_rank"] = df.groupby("date")["f"].rank(method="average")
    df["r_rank"] = df.groupby("date")["r"].rank(method="average")

    # 每日去均值（per group, transform 一次算完）
    g = df.groupby("date")[["f_rank", "r_rank"]]
    means = g.transform("mean")
    df["fc"] = df["f_rank"] - means["f_rank"]
    df["rc"] = df["r_rank"] - means["r_rank"]

    # 每日 sum / (n - 1) = 协方差 / 方差
    df["fcr"] = df["fc"] * df["rc"]
    df["fc2"] = df["fc"] ** 2
    df["rc2"] = df["rc"] ** 2
    sums = df.groupby("date")[["fcr", "fc2", "rc2"]].transform("sum")
    counts = df.groupby("date")["fcr"].transform("count")
    n = (counts - 1).clip(lower=1)
    cov = sums["fcr"] / n
    var_f = sums["fc2"] / n
    var_r = sums["rc2"] / n
    denom = np.sqrt(var_f * var_r)
    # 避免除零
    df["corr"] = np.where(denom > 1e-12, cov / np.where(denom > 1e-12, denom, 1.0), np.nan)

    # 每日的 IC
    ic_by_date = df.groupby("date")["corr"].first().dropna()
    ic_by_date = ic_by_date[np.isfinite(ic_by_date)]
    if len(ic_by_date) == 0:
        return 0.0, 0.0, 0.0, 0.0, 0

    ic_mean = float(ic_by_date.mean())
    rank_ic_median = float(ic_by_date.median())
    std = float(ic_by_date.std(ddof=1)) if len(ic_by_date) > 1 else 0.0
    icir = ic_mean / (std + 1e-8)
    rank_icir = rank_ic_median / (std + 1e-8)
    return ic_mean, rank_ic_median, icir, rank_icir, int(len(df))


def _resolve_instruments_for_universe(
    market_upper: str,
    universe: str,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> list[str] | str:
    """返回 Qlib instruments 选择。

    A 股: Qlib 原生 (csi300/500/1000/800) 直接用 D.instruments(market=...)
         或按挖掘任务的股票池解析成分股
    其他市场: Qlib 原生 (csi300/500/...) 不存在 → 用 D.instruments(market="all")
    """
    from qlib.data import D

    if market_upper == "CN":
        if universe in _QLIB_NATIVE_UNIVERSES or universe == "all_a":
            return D.instruments(market=universe)
        from backend.services.engine.rd_agent.mining_inputs import resolve_symbols

        symbols = resolve_symbols(universe, user_id=user_id, tenant_id=tenant_id)
        return symbols if symbols is not None else D.instruments(market="all_a")
    # 非 CN 市场：Qlib cache 的 instruments/all.txt 是全集，universe 仅作过滤
    # 这里简化: 直接 D.instruments(market="all")
    return D.instruments(market="all")


def _default_backtest_window(market: str = "a_share") -> tuple[str, str]:
    """默认回测窗口：近一年（end=数据最新交易日，start=end 往前一年）。"""
    import pandas as pd

    end_ts = None
    try:
        if market == "a_share":
            from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

            cal = QuantDBDataHub.get_instance().fetch_calendar()
            if cal is not None and not cal.empty:
                for col in ("trade_date", "date", "time", "cal_date", "TradingDate"):
                    if col in cal.columns:
                        end_ts = pd.to_datetime(cal[col]).max()
                        break
    except Exception as exc:
        logger.warning("[alpha-backtest] resolve default window failed: %s", exc)
    if end_ts is None or pd.isna(end_ts):
        end_ts = pd.Timestamp.today().normalize()
    return (end_ts - pd.DateOffset(years=1)).strftime("%Y-%m-%d"), end_ts.strftime("%Y-%m-%d")


async def _run_factor_backtest(
    factor_id: str,
    factor_code: str,
    market: str = "a_share",
    data_source: str = "qlib_bin",
    start_date: str | None = None,
    end_date: str | None = None,
    universe: str = "csi300",
    owner: tuple[str, str] | None = None,
) -> None:
    """统一回测入口（多市场 + 数据源可选）。

    Args:
        market: 'a_share' | 'hong_kong' | 'us_stock' | 'crypto' | 'futures'
        data_source: 'qlib_bin' (默认) | 'parquet'
    """
    market_upper = _MARKET_TO_QLIB.get(market, "CN")
    _default_start, _default_end = _default_backtest_window(market)
    end = end_date or _default_end
    start = start_date or _default_start

    try:
        kind = _detect_factor_kind(factor_code)
        if kind == "unknown":
            raise RuntimeError("因子代码中未找到可调用的 Factor 类或 calculate_* 函数")

        from backend.services.engine.alpha_agent.factor_source import parquet_factor_source

        factor_code = parquet_factor_source(factor_code)
        if _panel_only_fields_in(factor_code):
            data_source = "parquet"
        user_id, tenant_id = owner or (None, None)
        if data_source == "parquet":
            df = await asyncio.to_thread(
                _load_backtest_panel, market, universe, start, end, user_id, tenant_id
            )
        elif data_source == "qlib_bin":
            df = await asyncio.to_thread(
                _load_backtest_qlib, market_upper, universe, start, end, user_id, tenant_id
            )
        else:
            raise ValueError(f"不支持的回测数据源: {data_source}")
        await _evaluate_backtest_frame(
            factor_id, factor_code, kind, df, data_source, market, universe, start, end
        )
    except FactorBacktestCancelled:
        logger.info("[alpha-backtest] %s cancelled by user", factor_id)
        try:
            await persistence.update_factor_metrics(
                factor_id,
                status="cancelled",
                metadata={"backtest_error": "cancelled_by_user"},
            )
        except Exception:
            pass
    except Exception as exc:
        logger.exception("[alpha-backtest] %s failed", factor_id)
        tb = getattr(exc, "__traceback__", None)
        tb_text = ""
        if tb:
            import traceback as _tb
            tb_text = "".join(_tb.format_tb(tb))[-1500:]
        err_msg = f"{type(exc).__name__}: {exc}" + (f"\n{tb_text}" if tb_text else "")
        try:
            await persistence.update_factor_metrics(
                factor_id,
                status="failed",
                metadata={"backtest_error": err_msg[-1500:]},
            )
        except Exception:
            pass
    finally:
        _running_backtests.discard(factor_id)
        _backtest_cancelled.discard(factor_id)


def _load_backtest_qlib(market_upper, universe, start, end, user_id, tenant_id):
    import qlib
    from qlib.data import D
    from backend.shared.qlib_paths import resolve_qlib_provider_uri

    qlib.init(
        provider_uri=resolve_qlib_provider_uri(market_upper),
        region="us" if market_upper == "US" else "cn",
    )
    instruments = _resolve_instruments_for_universe(
        market_upper, universe, tenant_id=tenant_id, user_id=user_id
    )
    return D.features(instruments, sorted("$" + c for c in _QLIB_BINARY_FIELDS),
                      start_time=start, end_time=end, freq="day")


def _load_backtest_panel(market, universe, start, end, user_id, tenant_id, *, frozen_symbols=None):
    import pandas as pd
    from backend.services.engine.rd_agent.mining_inputs import resolve_symbols

    path = _resolve_factor_panel_path_for_market(market)
    if not path:
        raise RuntimeError(f"{market} 缺少 Parquet 行情面板，请先同步市场数据")
    filters = [("datetime", ">=", pd.Timestamp(start)), ("datetime", "<=", pd.Timestamp(end))]
    if market == "a_share":
        symbols = frozen_symbols or resolve_symbols(universe, user_id=user_id, tenant_id=tenant_id)
        if symbols:
            filters.append(("instrument", "in", symbols + [s.upper() for s in symbols]))
    panel = pd.read_parquet(path, filters=filters)
    return panel.reorder_levels(["instrument", "datetime"]).sort_index()


async def _evaluate_backtest_frame(
    factor_id, factor_code, kind, df, data_source, market, universe, start, end
):
    import numpy as np
    import pandas as pd

    if df.empty:
        raise RuntimeError(f"{market} 股票池 {universe} 在回测区间没有数据")
    # 计算因子值（LLM 生成/用户提交的代码一律 subprocess 隔离执行，
    # 严禁在 engine 主进程 exec——主进程持有 DB 凭证与全部服务状态）
    factor_series = await _run_frame_factor_subprocess(factor_id, factor_code, kind, df)
    if factor_series is None or len(factor_series) == 0:
        raise RuntimeError("因子计算无输出，请检查 calculate_* 函数或 Factor 类")

    # 准备收益率（次日收益，Qlib index=(instrument, datetime)，level=0 是股码）
    close = df["$close"].sort_index()
    fwd_ret = close.groupby(level=0).shift(-1) / close - 1

    # 对齐 (instrument, datetime) MultiIndex
    common_idx = factor_series.index.intersection(fwd_ret.index)
    if len(common_idx) < 100:
        raise RuntimeError(f"因子与价格对齐后数据不足 (共 {len(common_idx)} 行)")
    f = factor_series.loc[common_idx]
    r = fwd_ret.loc[common_idx]
    mask = np.isfinite(f.values) & np.isfinite(r.values)
    if mask.sum() < 100:
        raise RuntimeError("清洗后有效数据 < 100 行")

    f_clean = pd.Series(f.values[mask], index=f.index[mask])
    r_clean = pd.Series(r.values[mask], index=r.index[mask])

    # 向量化 IC
    ic_mean, rank_ic_median, icir, rank_icir, n_obs = _vectorized_daily_spearman_ic(
        f_clean, r_clean
    )
    if n_obs == 0:
        raise RuntimeError("日度 IC 全部为 NaN，因子可能与价格列不匹配")

    # Sharpe / Annual Return / Max Drawdown: 简单 long-top30% 组合
    try:
        df_pair = pd.DataFrame({"f": f_clean, "r": r_clean})
        df_pair["date"] = df_pair.index.get_level_values(1)  # level 1 = datetime
        df_pair["f_rank"] = df_pair.groupby("date")["f"].rank(pct=True)
        # long top 30% 每日收益均值
        longs = df_pair[df_pair["f_rank"] >= 0.7].groupby("date")["r"].mean().dropna()
        if len(longs) > 1:
            daily_ret = longs
            ann_ret = float(daily_ret.mean() * 252)
            sharpe = float(daily_ret.mean() / (daily_ret.std(ddof=1) + 1e-8) * np.sqrt(252))
            cum = (1 + daily_ret).cumprod()
            peak = cum.cummax()
            dd = (peak - cum) / peak
            max_dd = float(dd.max()) if len(dd) else None
        else:
            ann_ret = sharpe = max_dd = None
    except Exception:
        ann_ret = sharpe = max_dd = None

    await persistence.update_factor_metrics(
        factor_id,
        status="completed",
        ic_value=ic_mean,
        rank_ic=rank_ic_median,
        sharpe_ratio=sharpe,
        annual_return=ann_ret,
        max_drawdown=max_dd,
        universe=universe,
        date_range=f"{start}~{end}",
        metadata={
            "data_source": data_source,
            "market": market,
            "icir": icir,
            "rank_icir": rank_icir,
            "n_obs": n_obs,
        },
    )
    logger.info(
        "[alpha-backtest] %s done market=%s ic=%.4f rank_ic=%.4f icir=%.4f sharpe=%s ann_ret=%s max_dd=%s n=%d",
        factor_id, market, ic_mean, rank_ic_median, icir,
        f"{sharpe:.3f}" if sharpe is not None else "N/A",
        f"{ann_ret:.3f}" if ann_ret is not None else "N/A",
        f"{max_dd:.3f}" if max_dd is not None else "N/A",
        n_obs,
    )


async def _run_frame_factor_subprocess(
    factor_id: str, factor_code: str, kind: str, df: "pd.DataFrame"
) -> "pd.Series":
    """子进程内执行因子，文件统一按 (datetime, instrument) 排列。"""
    import shutil
    import pandas as pd

    workdir = _new_backtest_workspace(factor_id)
    try:
        frame = df.reorder_levels(["datetime", "instrument"]).sort_index()
        for col in list(frame):
            if col.startswith("$") and col[1:] not in frame:
                frame[col[1:]] = frame[col]
        await asyncio.to_thread(frame.to_parquet, workdir / "daily_pv.parquet", index=True)
        (workdir / "factor.py").write_text(factor_code, encoding="utf-8")
        worker = workdir / "evaluate.py"
        worker.write_text(_FACTOR_EVALUATOR, encoding="utf-8")
        rc, stdout, stderr = await _run_subprocess_tracked(
            factor_id, [sys.executable, str(worker), kind], timeout=600
        )
        if rc != 0:
            raise RuntimeError(f"因子执行失败 (exit={rc}): {(stdout + stderr)[-1000:]}")
        result = pd.read_parquet(workdir / "result.parquet")
        if result.empty or result.index.nlevels != 2 or len(result.columns) != 1:
            raise ValueError("因子输出应为带 datetime、instrument 索引的单列数据")
        if result.index.names != ["instrument", "datetime"]:
            result.index.names = ["datetime", "instrument"]
            result = result.swaplevel()
        series = result.iloc[:, 0]
        if not series.index.equals(df.index):
            # 历史因子会更改股票代码大小写，按原面板的实际拼写对齐。
            names = df.index.get_level_values("instrument").unique()
            actual = {str(name).lower(): name for name in names}
            series = series.rename(index=lambda x: actual.get(str(x).lower(), x), level="instrument")
        return series.sort_index()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


_FACTOR_EVALUATOR = r"""
import os
import sys
from pathlib import Path
import numpy as np
import pandas as pd

os.chdir(Path(__file__).parent)
ns = {"__name__": "__main__", "pd": pd, "np": np}
exec(compile(Path("factor.py").read_text(encoding="utf-8"), "factor.py", "exec"), ns)
if sys.argv[1] == "functional":
    if not Path("result.parquet").is_file():
        calc = next(fn for k, fn in ns.items() if k.startswith("calculate_") and callable(fn))
        result = calc()
        if isinstance(result, (pd.DataFrame, pd.Series)):
            pd.DataFrame(result).to_parquet("result.parquet", index=True)
else:
    cls = next(v for v in ns.values() if isinstance(v, type) and v.__module__ == "__main__"
               and (getattr(v, "name", None) or v.__name__.lower().endswith("factor")))
    obj = cls()
    func = getattr(obj, "compute", None) or getattr(obj, "calculate", None) or obj
    frame = pd.read_parquet("daily_pv.parquet").swaplevel().sort_index()
    pieces = []
    for _, sub in frame.groupby(level="instrument"):
        values = func(sub.copy())
        if isinstance(values, pd.DataFrame):
            values = values.iloc[:, 0]
        pieces.append(pd.Series(np.asarray(values), index=sub.index, name="factor"))
    pd.concat(pieces).swaplevel().sort_index().to_frame().to_parquet("result.parquet")
"""


_PANEL_PATH_CANDIDATES = {
    "a_share": (
        "/data/quantdb/.panel_cache/daily_pv_all.parquet",
        "/data/mining_cache/panels/daily_pv_all.parquet",
        "/app/alphaagent/scenarios/qlib/experiment/factor_data_template/daily_pv_all.parquet",
        "/app/db/cn_data/daily_pv.parquet",
    ),
    "us_stock": ("/app/db/us_data/daily_pv.parquet",),
    "hong_kong": ("/app/db/hk_data/daily_pv.parquet",),
    "crypto": ("/app/db/crypto_data/5min_pv.parquet",),
    "futures": ("/app/db/futures_data/daily_pv.parquet",),
}


def _resolve_factor_panel_path_for_market(
    market: str, *, factor_code: str | None = None, datasets: object = None
) -> str | None:
    """仅从指定市场的公共 Parquet 文件取数。首次回测可由 QuantDB 构建面板。"""
    import tempfile

    candidates = _PANEL_PATH_CANDIDATES.get(market)
    if not candidates:
        return None
    if market != "a_share":
        filename = f"daily_pv_{market}.parquet"
        candidates = (
            f"/data/quantdb/.panel_cache/{filename}",
            f"/data/mining_cache/panels/{filename}",
            *candidates,
        )
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    if market == "a_share":
        from backend.services.engine.rd_agent.rd_loop_wrapper import RDLoopWrapper

        root = RDLoopWrapper._resolve_quantdb_dir()
        if root:
            with tempfile.TemporaryDirectory(prefix="qm_panel_") as tmp:
                target = str(Path(tmp) / "daily_pv.parquet")
                if RDLoopWrapper()._generate_panel_from_parquet(root, target):
                    return str(Path(root) / ".panel_cache" / "daily_pv_all.parquet")
    return None


# Qlib 二进制数据集（db/qlib_data/features/<symbol>/*.day.bin）实际可提供的字段。
# 只有这 7 个，超出范围的字段在 Qlib 路径下取不到。
_QLIB_BINARY_FIELDS = frozenset(
    {"open", "high", "low", "close", "volume", "amount", "factor"}
)

# 仅存在于 daily_pv.parquet（与因子挖掘/IC 阶段同源的富数据，共 39 字段）的扩展字段。
# 因子若引用其中任意字段，走 Qlib 二进制回测必然 KeyError，必须改用 Parquet 数据源。
_PANEL_ONLY_FIELDS = frozenset(
    {
        "rsi_14", "macd_hist", "atr_14", "beta_20", "pe_ttm", "pb", "ps_ttm",
        "div_yield", "total_mv", "float_mv", "np_ttm", "turn_5", "turn_20",
        "turn_z_20", "netflow_5", "netflow_20", "mfi_14", "obv_slope",
        "parkinson_20", "bb_width", "bb_pos", "adx_14", "maxdd_20", "bp", "ep",
        "roe", "peg", "np_growth", "chip_profit_20", "idio_vol_20",
        "ind_strength", "concept_hot",
    }
)


def _new_backtest_workspace(factor_id: str) -> Path:
    """每次回测独立存放输入与输出文件。"""
    import tempfile

    safe = "".join(c for c in factor_id if c.isalnum() or c in "-_")[:32] or "factor"
    return Path(tempfile.mkdtemp(prefix=f"bt_{safe}_"))


def _panel_only_fields_in(factor_code: str) -> list[str]:
    """找出因子代码引用的、Qlib 二进制数据集没有的字段。

    用于两件事：① 回测时自动选择能提供这些字段的数据源；② 都不可用时给出明确报错，
    而不是抛裸 KeyError: None of [Index(['rsi_14'])] are in the [columns]。
    """
    import re

    return sorted(
        name
        for name in _PANEL_ONLY_FIELDS
        if re.search(rf"(?<![A-Za-z0-9_$])\$?{name}(?![A-Za-z0-9_])", factor_code)
    )


async def _startup_recover_stuck_factors() -> None:
    """模块加载时启动一次性恢复任务：把超时的 backtesting 状态清理为 failed。

    在事件循环里 schedule 一个后台协程，等 3s DB 就绪后执行一次。
    """
    try:
        await asyncio.sleep(3)
        count = await persistence.recover_stuck_factors(max_age_min=15)
        if count:
            logger.info("[alpha-agent startup] recovered %d stuck backtests", count)
    except Exception as e:
        logger.debug("[alpha-agent startup] recovery skipped: %s", e)


# 模块加载时自动注册启动恢复任务（如果事件循环已运行）
try:
    _loop = asyncio.get_running_loop()
    _loop.create_task(_startup_recover_stuck_factors())
except RuntimeError:
    pass  # 事件循环未运行（导入阶段），跳过；下次请求时会懒触发（如果有的话）
