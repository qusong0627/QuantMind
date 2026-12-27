"""
Trade 服务代理路由 (V2 健壮版)

将订单、持仓、模拟盘等请求透明转发到交易服务 (8002)。
"""

import asyncio
import logging
import os
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse

from backend.services.api.routers.proxy_error_mapping import map_upstream_http_error
from backend.services.api.user_app.middleware.auth import get_optional_user

logger = logging.getLogger(__name__)

TRADE_BASE_URL = os.getenv("TRADE_SERVICE_URL", "http://trade-core:8002").rstrip("/")

router = APIRouter(tags=["Trade-Proxy"])

_SKIP_HEADERS = {"host", "content-length", "transfer-encoding"}


_client: httpx.AsyncClient | None = None


def _get_proxy_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=3.0),
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=50, max_connections=100),
        )
    return _client


# 重接口（手动任务预览/创建：账户快照 + 全市场信号计划构建，
# 信号表被覆盖清空时还要回退读 pred.parquet 截面）的读超时，
# 避免 10 秒全局超时把慢而正确的请求打成 504。
_SLOW_PATH_TIMEOUT_SECONDS = float(os.getenv("TRADE_PROXY_SLOW_TIMEOUT_SECONDS", "120"))


def _resolve_proxy_timeout(path: str) -> httpx.Timeout:
    if "/manual-executions" in path:
        return httpx.Timeout(_SLOW_PATH_TIMEOUT_SECONDS, connect=3.0)
    return httpx.Timeout(10.0, connect=3.0)


async def _do_stream_proxy(request: Request, url: str, headers: dict[str, str]) -> Response:
    """SSE / 长连接透传：逐块转发上游字节流，避免等待完整响应导致事件流被缓冲。"""
    client = _get_proxy_client()
    upstream_headers = {k: v for k, v in headers.items() if k.lower() not in {"accept-encoding"}}
    upstream_req = client.build_request(
        request.method,
        url,
        headers=upstream_headers,
        timeout=httpx.Timeout(None, connect=3.0),
    )
    upstream = await client.send(upstream_req, stream=True)
    resp_headers = {
        k: v
        for k, v in upstream.headers.items()
        if k.lower() not in {"content-encoding", "content-length", "transfer-encoding", "connection"}
    }

    async def _body_iter():
        try:
            async for chunk in upstream.aiter_raw():
                if chunk:
                    yield chunk
        except Exception:  # noqa: BLE001
            pass
        finally:
            await upstream.aclose()

    return StreamingResponse(
        _body_iter(),
        status_code=upstream.status_code,
        headers=resp_headers,
        media_type=upstream.headers.get("content-type"),
    )


async def _do_proxy(request: Request, user: dict | None = None) -> Response:
    path = request.url.path

    # 兼容旧版前端：重写路径到 /api/v1
    if path.startswith("/internal/strategy") or \
       path.startswith("/simulation") or \
       path.startswith("/real-trading"):
        if not path.startswith("/api/v1"):
            path = f"/api/v1{path}"

    url = f"{TRADE_BASE_URL}{path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"

    headers = {k: v for k, v in request.headers.items() if k.lower() not in _SKIP_HEADERS}

    # 显式注入身份
    if user:
        headers["X-User-Id"] = str(user.get("user_id") or "")
        headers["X-Tenant-Id"] = str(user.get("tenant_id") or "default")
    else:
        user_from_state = getattr(request.state, "user", None)
        if user_from_state:
            headers["X-User-Id"] = str(user_from_state.get("user_id") or "")
            headers["X-Tenant-Id"] = str(user_from_state.get("tenant_id") or "default")

    # SSE 事件流：不走缓冲式代理
    accept = str(request.headers.get("accept") or "").lower()
    if request.method == "GET" and (path.endswith("/stream") or "text/event-stream" in accept):
        return await _do_stream_proxy(request, url, headers)

    body = await request.body()

    logger.debug(f"Proxying request: {request.method} {url}")

    max_retries = 3
    last_exc = None
    client = _get_proxy_client()

    for attempt in range(max_retries):
        try:
            resp = await client.request(
                method=request.method,
                url=url,
                headers=headers,
                content=body if body else None,
                follow_redirects=True,
                timeout=_resolve_proxy_timeout(path),
            )

            resp_headers = {
                k: v
                for k, v in resp.headers.items()
                if k.lower() not in {"content-encoding", "content-length", "transfer-encoding"}
            }
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                headers=resp_headers,
                media_type=resp.headers.get("content-type"),
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_exc = exc
            logger.warning(f"⚠️ Trade Proxy Attempt {attempt + 1} failed: {exc}")
            if attempt < max_retries - 1:
                wait_time = (attempt + 1) * 1.0
                await asyncio.sleep(wait_time)
                continue
            break
        except Exception as exc:
            last_exc = exc
            break

    logger.error(f"❌ TRADE PROXY FINAL FAILURE: {request.method} {url} -> {type(last_exc).__name__}: {last_exc}")
    raise map_upstream_http_error("trade", last_exc or Exception("Unknown trade proxy error"))


@router.api_route("/api/v1/simulation", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/simulation/{p:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"], include_in_schema=False
)
@router.api_route("/api/v1/real-trading", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/real-trading/{p:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], include_in_schema=False
)
@router.api_route("/api/v1/replay", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/replay/{p:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"], include_in_schema=False
)
@router.api_route("/api/v1/orders", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/orders/{p:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], include_in_schema=False
)
@router.api_route("/api/v1/tdx", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/tdx/{p:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], include_in_schema=False
)
@router.api_route("/api/v1/broker-config-status", methods=["GET", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/broker-config/selected/{market}", methods=["GET", "PUT", "OPTIONS"], include_in_schema=False
)
@router.api_route(
    "/api/v1/broker-config", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], include_in_schema=False
)
@router.api_route(
    "/api/v1/broker-config/{p:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    include_in_schema=False,
)
@router.api_route("/api/v1/trades", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route("/api/v1/trades/{p:path}", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route("/api/v1/qmt-mirror", methods=["GET", "POST", "PUT", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/qmt-mirror/{p:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    include_in_schema=False,
)
@router.api_route("/api/v1/portfolios", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/portfolios/{p:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], include_in_schema=False
)
# 持仓直调（/positions/{id}/price|adjust|close|history）：trade 侧 positions.router
# 挂载于 /api/v1（trade/main.py），此前网关缺转发导致直调 404。
# /internal/sync-trade 刻意不暴露：服务间内部调用且无用户鉴权，不应过网关。
@router.api_route("/api/v1/positions", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/positions/{p:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], include_in_schema=False
)
@router.api_route("/api/v1/internal/strategy", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/api/v1/internal/strategy/{p:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    include_in_schema=False,
)
# 兼容旧版前端路径（不带 /api/v1 前缀）
@router.api_route("/internal/strategy", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/internal/strategy/{p:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    include_in_schema=False,
)
@router.api_route("/simulation", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/simulation/{p:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    include_in_schema=False,
)
@router.api_route("/real-trading", methods=["GET", "POST", "OPTIONS"], include_in_schema=False)
@router.api_route(
    "/real-trading/{p:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    include_in_schema=False,
)
async def trade_proxy_handler(request: Request, user: dict | None = Depends(get_optional_user)):
    return await _do_proxy(request, user)
