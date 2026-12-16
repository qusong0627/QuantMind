"""RD-Agent 因子管理 REST API"""

import asyncio
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request

from backend.services.engine.auth_context import (
    assert_identity_not_spoofed,
    get_authenticated_identity,
)
from backend.services.engine.qlib_app.services.rd_agent_persistence import (
    RDAgentFactorPersistence,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/rd-agent", tags=["RD-Agent"])
persistence = RDAgentFactorPersistence()

async def _require_owned_factor(factor_id: str, request: Request) -> dict:
    """返回因子，若不属于当前认证用户则 404（不泄露因子是否存在）。"""
    auth_user_id, _ = get_authenticated_identity(request)
    factor = await persistence.get_factor(factor_id)
    if not factor:
        raise HTTPException(status_code=404, detail=f"Factor {factor_id} not found")
    if factor.get("user_id") != auth_user_id:
        raise HTTPException(status_code=404, detail=f"Factor {factor_id} not found")
    return factor


@router.get("/factors")
async def list_factors(
    request: Request,
    user_id: str | None = Query(None, description="已废弃：身份取自 JWT，仅用于防伪校验"),
    status: str | None = Query(None, description="按状态过滤: pending/backtesting/completed/failed"),
    limit: int = Query(50, ge=1, le=200),
):
    """列出当前用户已生成的因子"""
    auth_user_id, auth_tenant_id = get_authenticated_identity(request)
    assert_identity_not_spoofed(
        auth_user_id=auth_user_id,
        auth_tenant_id=auth_tenant_id,
        provided_user_id=user_id,
    )
    factors = await persistence.list_factors(user_id=auth_user_id, status=status, limit=limit)
    return {"code": 200, "data": {"factors": factors, "total": len(factors)}}


@router.get("/factors/{factor_id}")
async def get_factor(factor_id: str, request: Request):
    """获取单个因子详情"""
    factor = await _require_owned_factor(factor_id, request)
    return {"code": 200, "data": factor}


@router.post("/factors/{factor_id}/backtest")
async def backtest_factor(
    factor_id: str,
    request: Request,
    start_date: str | None = None,
    end_date: str | None = None,
):
    """对 RD-Agent 因子发起轻量验证（异步跑 IC/夏普，回填到因子表）"""
    factor = await _require_owned_factor(factor_id, request)

    from backend.services.engine.routers.alpha_agent import backtest_factor as run_backtest

    return await run_backtest(
        factor_id, request, start_date, end_date,
        universe=factor.get("universe") or "csi300",
        data_source="qlib_bin",
    )


@router.get("/stats")
async def get_stats(request: Request):
    """当前用户的 RD-Agent 因子统计信息"""
    from sqlalchemy import text

    from backend.shared.database_manager_v2 import get_session

    auth_user_id, _ = get_authenticated_identity(request)

    async with get_session(read_only=True) as session:
        rows = await session.execute(text("""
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
            WHERE user_id = :user_id
        """), {"user_id": auth_user_id})
        row = rows.mappings().first()

    if not row:
        return {"code": 200, "data": {}}

    data = dict(row)
    for key in ("avg_ic", "best_ic", "avg_sharpe", "best_sharpe"):
        if data.get(key) is not None:
            data[key] = round(float(data[key]), 4)
    return {"code": 200, "data": data}
