"""Qlib 回测历史与结果路由"""

import logging
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.services.engine.qlib_app.api.history_filters import (
    _filter_legacy_optimization_clusters,
    _filter_optimization_sub_backtests,
)
from backend.services.engine.qlib_app.api.identity import _identity_from_request
from backend.services.engine.qlib_app.api.strategy_name import (
    _normalize_strategy_key,
    _resolve_strategy_display_name,
)
from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestResult
from backend.services.engine.qlib_app.services.pandas_backtest_service import (
    get_backtest_service,
)

router = APIRouter(tags=["qlib"])

logger = logging.getLogger(__name__)

_QUANTDB_NAMES_CACHE: dict[str, str] | None = None
_QUANTDB_NAMES_CACHE_AT = 0.0
_QUANTDB_NAMES_TTL = 600.0


def _load_quantdb_stock_names() -> dict[str, str]:
    """从 QuantDB 加载 {suffix_symbol: 股票简称} 映射（10 分钟内存缓存）。"""
    global _QUANTDB_NAMES_CACHE, _QUANTDB_NAMES_CACHE_AT  # noqa: PLW0603
    import time

    now = time.monotonic()
    if (
        _QUANTDB_NAMES_CACHE is not None
        and now - _QUANTDB_NAMES_CACHE_AT < _QUANTDB_NAMES_TTL
    ):
        return _QUANTDB_NAMES_CACHE

    from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
    from backend.shared.stock_utils import StockCodeUtil

    result: dict[str, str] = {}
    try:
        df = QuantDBDataHub.get_instance().fetch_stock_list()
        if df is not None and not df.empty:
            symbol_col = next((c for c in ("Symbol", "symbol") if c in df.columns), None)
            name_col = next((c for c in ("Name", "stock_name") if c in df.columns), None)
            if symbol_col and name_col:
                for _, row in df[[symbol_col, name_col]].dropna().iterrows():
                    sym = StockCodeUtil.to_suffix(str(row[symbol_col]).strip())
                    nm = str(row[name_col]).strip()
                    if sym and nm:
                        result[sym] = nm
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 QuantDB 股票简称失败: %s", exc)
    _QUANTDB_NAMES_CACHE = result
    _QUANTDB_NAMES_CACHE_AT = now
    return result


def _enrich_stock_names(items: list[Any]) -> list[Any]:
    if not items:
        return items
    from backend.shared.stock_utils import StockCodeUtil

    name_map = _load_quantdb_stock_names()
    enriched: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            enriched.append(item)
            continue
        raw_symbol = str(item.get("symbol") or item.get("instrument") or "").strip()
        existing_name = str(item.get("name") or "").strip()
        if raw_symbol and (not existing_name or existing_name == raw_symbol):
            copied = dict(item)
            copied["name"] = (
                name_map.get(StockCodeUtil.to_suffix(raw_symbol)) or raw_symbol
            )
            enriched.append(copied)
        else:
            enriched.append(item)
    return enriched


class BacktestCompareRequest(BaseModel):
    backtest_ids: list[str] = Field(min_length=2, max_length=5)
    metrics: list[str] | None = None


def _result_content(result: Any) -> dict[str, Any]:
    if hasattr(result, "model_dump"):
        return result.model_dump(mode="json")
    from fastapi.encoders import jsonable_encoder

    return jsonable_encoder(result)


@router.post("/results/compare")
async def compare_selected_backtests(
    request: Request,
    body: BacktestCompareRequest,
    tenant_id: str | None = Query(
        None, description="租户ID（已废弃，自动使用认证身份）"
    ),
    service: Any = Depends(get_backtest_service),
) -> dict[str, Any]:
    """按回测 ID 比较，不依赖当前列表页。口径与 MCP qm_backtest_compare 相同。"""
    from backend.shared.backtest_compare import compare_backtest_results

    ids = [str(item).strip() for item in body.backtest_ids]
    if len(ids) != len(set(ids)) or any(not item for item in ids):
        raise HTTPException(status_code=400, detail="需要 2 到 5 个不同的回测")
    auth_user_id, auth_tenant_id = _identity_from_request(
        request, provided_tenant_id=tenant_id
    )
    records: list[dict[str, Any]] = []
    for sid in ids:
        result = await service.get_result(
            sid,
            tenant_id=auth_tenant_id,
            user_id=auth_user_id,
            exclude_trades=True,
        )
        if not result:
            raise HTTPException(status_code=404, detail=f"回测结果不存在: {sid}")
        content = _result_content(result)
        content["backtest_id"] = str(content.get("backtest_id") or sid)
        records.append(content)
    try:
        return compare_backtest_results(records, body.metrics)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/results/compare")
async def get_backtest_comparison(
    request: Request,
    backtest_ids: str = Query(min_length=1, max_length=1024),
    service: Any = Depends(get_backtest_service),
) -> dict[str, Any]:
    """Read-only portal route through the Nexus engine gateway."""
    ids = backtest_ids.split(",")
    if not 2 <= len(ids) <= 5:
        raise HTTPException(status_code=400, detail="需要 2 到 5 个不同的回测")
    return await compare_selected_backtests(
        request, BacktestCompareRequest(backtest_ids=ids), tenant_id=None, service=service
    )


@router.get("/results/{backtest_id}", response_model=QlibBacktestResult)
async def get_backtest_result(
    request: Request,
    backtest_id: str,
    tenant_id: str | None = Query(
        None, description="租户ID（已废弃，自动使用认证身份）"
    ),
    exclude_trades: bool = Query(False, description="是否排除交易流水数据以加速返回"),
    service: Any = Depends(get_backtest_service),
) -> QlibBacktestResult:
    """获取回测结果"""
    auth_user_id, auth_tenant_id = _identity_from_request(
        request, provided_tenant_id=tenant_id
    )
    result = await service.get_result(
        backtest_id,
        tenant_id=auth_tenant_id,
        user_id=auth_user_id,
        exclude_trades=exclude_trades,
    )
    if not result:
        raise HTTPException(status_code=404, detail="回测结果不存在")

    content = _result_content(result)

    if exclude_trades:
        content.pop("trades", None)
        content.pop("trade_list", None)
        content.pop("positions", None)

    return JSONResponse(content=content)


@router.get("/results/{backtest_id}/trades")
async def get_backtest_trades(
    request: Request,
    backtest_id: str,
    tenant_id: str | None = Query(
        None, description="租户ID（已废弃，自动使用认证身份）"
    ),
    limit: int = Query(20, ge=1, le=500, description="本页成交条数"),
    offset: int = Query(0, ge=0, description="跳过的成交条数"),
    service: Any = Depends(get_backtest_service),
) -> dict[str, Any]:
    """成交按页返回。持仓改走 /positions，避免首屏把全部流水一次拉回。"""
    auth_user_id, auth_tenant_id = _identity_from_request(
        request, provided_tenant_id=tenant_id
    )
    result = await service.get_result(
        backtest_id,
        tenant_id=auth_tenant_id,
        user_id=auth_user_id,
        exclude_trades=False,
    )
    if not result:
        raise HTTPException(status_code=404, detail="回测结果不存在")

    content = _result_content(result)
    trades = content.get("trades") or content.get("trade_list") or []
    if not isinstance(trades, list):
        trades = []
    page = _enrich_stock_names(trades[offset : offset + limit])
    return JSONResponse(
        content={
            "trades": page,
            "limit": limit,
            "offset": offset,
            "total": len(trades),
        }
    )


@router.get("/results/{backtest_id}/positions")
async def get_backtest_positions(
    request: Request,
    backtest_id: str,
    tenant_id: str | None = Query(
        None, description="租户ID（已废弃，自动使用认证身份）"
    ),
    service: Any = Depends(get_backtest_service),
) -> dict[str, Any]:
    """持仓与成交分开读取。"""
    auth_user_id, auth_tenant_id = _identity_from_request(
        request, provided_tenant_id=tenant_id
    )
    result = await service.get_result(
        backtest_id,
        tenant_id=auth_tenant_id,
        user_id=auth_user_id,
        exclude_trades=False,
    )
    if not result:
        raise HTTPException(status_code=404, detail="回测结果不存在")
    content = _result_content(result)
    positions = content.get("positions") or []
    if not isinstance(positions, list):
        positions = []
    positions = _enrich_stock_names(positions)
    return JSONResponse(content={"positions": positions, "total": len(positions)})


@router.get("/history/me")
async def get_my_backtest_history(
    request: Request,
    tenant_id: str | None = Query(
        None, description="租户ID（已废弃，自动使用认证身份）"
    ),
    include_optimization: bool = Query(
        False, description="是否包含参数优化产生的子回测记录"
    ),
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(10, ge=1, le=100, description="每页数量"),
    sort_by: str = Query("created_at", description="排序字段"),
    sort_order: str = Query("desc", pattern="^(asc|desc)$", description="排序方向"),
    status: str | None = Query(None, description="状态过滤"),
    symbol: str | None = Query(None, description="股票代码过滤"),
    strategy_name: str | None = Query(None, description="策略名称过滤"),
    service: Any = Depends(get_backtest_service),
):
    """获取当前用户的回测历史 (支持分页和排序)。使用认证 token 自动识别用户。"""
    auth_user_id, auth_tenant_id = _identity_from_request(
        request,
        provided_tenant_id=tenant_id,
    )
    return await _build_history_response(
        service=service,
        user_id=auth_user_id,
        tenant_id=auth_tenant_id,
        include_optimization=include_optimization,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
        status=status,
        symbol=symbol,
        strategy_name=strategy_name,
    )


@router.get("/history/{user_id}")
async def get_backtest_history(
    request: Request,
    user_id: str,
    tenant_id: str | None = Query(
        None, description="租户ID（已废弃，自动使用认证身份）"
    ),
    include_optimization: bool = Query(
        False, description="是否包含参数优化产生的子回测记录"
    ),
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(10, ge=1, le=100, description="每页数量"),
    sort_by: str = Query("created_at", description="排序字段"),
    sort_order: str = Query("desc", pattern="^(asc|desc)$", description="排序方向"),
    status: str | None = Query(None, description="状态过滤"),
    symbol: str | None = Query(None, description="股票代码过滤"),
    strategy_name: str | None = Query(None, description="策略名称过滤"),
    service: Any = Depends(get_backtest_service),
):
    """获取回测历史 (支持分页和排序)"""
    auth_user_id, auth_tenant_id = _identity_from_request(
        request,
        provided_user_id=user_id,
        provided_tenant_id=tenant_id,
    )
    return await _build_history_response(
        service=service,
        user_id=auth_user_id,
        tenant_id=auth_tenant_id,
        include_optimization=include_optimization,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
        status=status,
        symbol=symbol,
        strategy_name=strategy_name,
    )


async def _build_history_response(
    service: Any,
    user_id: str,
    tenant_id: str,
    *,
    include_optimization: bool = False,
    page: int = 1,
    page_size: int = 10,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    status: str | None = None,
    symbol: str | None = None,
    strategy_name: str | None = None,
) -> dict[str, Any]:
    """Shared logic for building paginated backtest history response."""
    results = await service.list_history(
        user_id, tenant_id, limit=max(page * page_size * 5, 200)
    )

    def _field(item: Any, key: str, default: Any = None) -> Any:
        if isinstance(item, dict):
            val = item.get(key)
        else:
            val = getattr(item, key, None)
        return val if val is not None else default

    def _history_source(item: Any) -> str:
        config = _field(item, "config", {}) or {}
        if isinstance(config, dict):
            source = str(config.get("history_source") or "manual").strip().lower()
            return source or "manual"
        return "manual"

    if not include_optimization:
        results = [r for r in results if _history_source(r) != "optimization"]
        results = await _filter_optimization_sub_backtests(
            results, user_id=user_id, tenant_id=tenant_id
        )
        results = _filter_legacy_optimization_clusters(results)

    if status:
        results = [r for r in results if _field(r, "status") == status]

    if symbol:
        results = [r for r in results if _field(r, "symbol") == symbol]

    if strategy_name:
        results = [
            r
            for r in results
            if _field(r, "strategy_name") == strategy_name
            or _field(r, "strategy_display_name") == strategy_name
        ]

    reverse = sort_order == "desc"
    if sort_by == "created_at":
        results.sort(
            key=lambda x: _field(x, "created_at", datetime.min), reverse=reverse
        )
    elif sort_by in ["total_return", "sharpe_ratio", "max_drawdown"]:
        results.sort(key=lambda x: _field(x, sort_by, 0.0), reverse=reverse)

    total = len(results)
    start = (page - 1) * page_size
    end = start + page_size
    paginated_results = results[start:end]

    normalized_backtests: list[dict[str, Any]] = []
    for item in paginated_results:
        if isinstance(item, dict):
            payload = dict(item)
        elif hasattr(item, "model_dump"):
            payload = item.model_dump(mode="json")
        else:
            from fastapi.encoders import jsonable_encoder

            payload = jsonable_encoder(item)

        display_name = _resolve_strategy_display_name(payload)
        if display_name:
            payload["strategy_display_name"] = display_name
            normalized_strategy_name = _normalize_strategy_key(
                payload.get("strategy_name")
            )
            if normalized_strategy_name and normalized_strategy_name.lower() in {
                "topkdropout",
                "weightstrategy",
                "customstrategy",
                "custom",
                "custom_strategy",
            }:
                payload["strategy_name"] = display_name

        normalized_backtests.append(payload)

    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "backtests": normalized_backtests,
    }


@router.delete("/results/{backtest_id}")
async def delete_backtest(
    request: Request,
    backtest_id: str,
    user_id: str | None = Query(None, description="用户ID（已废弃，自动使用认证身份）"),
    tenant_id: str | None = Query(
        None, description="租户ID（已废弃，自动使用认证身份）"
    ),
    service: Any = Depends(get_backtest_service),
) -> dict[str, str]:
    """删除回测记录"""
    auth_user_id, auth_tenant_id = _identity_from_request(
        request,
        provided_user_id=user_id,
        provided_tenant_id=tenant_id,
    )
    success = await service.delete_backtest(backtest_id, auth_user_id, auth_tenant_id)
    if not success:
        raise HTTPException(status_code=404, detail="回测记录不存在或无权删除")
    return {"message": "删除成功", "backtest_id": backtest_id}


@router.get("/compare/{id1}/{id2}")
async def compare_backtests(
    request: Request,
    id1: str,
    id2: str,
    user_id: str | None = Query(None, description="用户ID（已废弃，自动使用认证身份）"),
    tenant_id: str | None = Query(
        None, description="租户ID（已废弃，自动使用认证身份）"
    ),
    service: Any = Depends(get_backtest_service),
) -> dict[str, Any]:
    """对比两个回测结果"""
    try:
        auth_user_id, auth_tenant_id = _identity_from_request(
            request,
            provided_user_id=user_id,
            provided_tenant_id=tenant_id,
        )
        result = await service.compare_backtests(id1, id2, auth_user_id, auth_tenant_id)
        return result
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"对比失败: {str(e)}")


@router.get("/backtest/{backtest_id}/status")
async def get_backtest_status(
    request: Request,
    backtest_id: str,
    tenant_id: str | None = Query(
        None, description="租户ID（已废弃，自动使用认证身份）"
    ),
    service: Any = Depends(get_backtest_service),
) -> dict[str, Any]:
    """获取回测状态"""
    auth_user_id, auth_tenant_id = _identity_from_request(
        request, provided_tenant_id=tenant_id
    )
    status = await service.get_status(
        backtest_id,
        tenant_id=auth_tenant_id,
        user_id=auth_user_id,
    )

    if status:
        return status

    raise HTTPException(status_code=404, detail="回测任务不存在")
