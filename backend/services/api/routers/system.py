import os
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request

from config.settings import settings
from backend.services.api.user_app.middleware.auth import get_current_user
from backend.shared.version import get_version_info, check_updates
from backend.shared.ui_flags import get_ui_flags

router = APIRouter(prefix="/api/v1/system", tags=["System"])

MCP_DEFAULT_PORT = "8010"


def _host_header_value(raw: str | None) -> str:
    """Return the first host from a possibly comma-separated proxy header."""
    if not raw:
        return ""
    return raw.split(",")[0].strip()


def _split_host(value: str) -> tuple[str, int | None]:
    """Split a Host header into hostname and port, tolerating IPv6 brackets."""
    value = _host_header_value(value)
    if not value:
        return "", None
    try:
        parsed = urlsplit(f"//{value}")
    except ValueError:
        return value, None
    hostname = parsed.hostname or ""
    try:
        port = parsed.port
    except ValueError:
        port = None
    return hostname, port


def _url_host(value: str) -> str:
    """Keep the original Host value but make IPv6 safe for a URL."""
    value = _host_header_value(value)
    if not value:
        return "127.0.0.1"
    if value.startswith("["):
        return value
    hostname, port = _split_host(value)
    if hostname and ":" in hostname:
        # Bare IPv6 without brackets cannot be used inside a URL authority.
        return f"[{hostname}]" + (f":{port}" if port else "")
    return value


def _public_base_override() -> str:
    override = os.getenv("MCP_PUBLIC_BASE_URL", "").strip()
    if not override:
        return ""
    url = override.rstrip("/")
    if not urlsplit(url).path.rstrip("/").endswith("/mcp"):
        url = f"{url}/mcp"
    return url


def resolve_mcp_endpoint(
    *,
    host: str | None,
    forwarded_host: str | None,
    forwarded_proto: str | None,
    scheme: str,
) -> dict:
    """Resolve the MCP URL shown to clients from the current request.

    The public address must follow the server address the frontend is using.
    We cannot read the frontend localStorage from the backend, so use the
    request Host (or the reverse proxy's X-Forwarded-* headers) and allow an
    explicit MCP_PUBLIC_BASE_URL override for fixed domains / TLS.
    """
    override = _public_base_override()
    if override:
        return {
            "url": override,
            "scheme": urlsplit(override).scheme or "http",
            "host": urlsplit(override).hostname or "",
            "port": urlsplit(override).port,
            "source": "env_override",
            "mode": "override",
            "headers": ["X-Access-Key", "X-Secret-Key"],
            "hint": "地址由 MCP_PUBLIC_BASE_URL 固定；修改服务器 IP 后不会自动变化。",
        }

    forwarded = _host_header_value(forwarded_host)
    host_value = forwarded or _host_header_value(host) or "127.0.0.1:8000"
    proto = _host_header_value(forwarded_proto) or scheme or "http"
    proto = proto.lower() if proto.lower() in {"http", "https"} else "http"

    mode = os.getenv("MCP_PUBLIC_MODE", "auto").strip().lower()
    if mode not in {"auto", "port", "path"}:
        mode = "auto"
    if mode == "auto":
        # A reverse proxy normally exposes MCP on the same origin as /mcp;
        # direct connections use the dedicated MCP port.
        mode = "path" if forwarded else "port"

    # Default to the port MCP actually listens on: a deployment that only
    # changes MCP_PORT must not be shown a stale 8010 address.
    port = (
        os.getenv("MCP_PUBLIC_PORT", "").strip()
        or os.getenv("MCP_PORT", "").strip()
        or MCP_DEFAULT_PORT
    )
    hostname, _ = _split_host(host_value)

    if mode == "path":
        url = f"{proto}://{_url_host(host_value)}/mcp"
        display_host = hostname
        display_port = _split_host(host_value)[1]
    else:
        safe_host = hostname or "127.0.0.1"
        if ":" in safe_host and not safe_host.startswith("["):
            safe_host = f"[{safe_host}]"
        url = f"{proto}://{safe_host}:{port}/mcp"
        display_host = hostname or "127.0.0.1"
        try:
            display_port = int(port)
        except ValueError:
            display_port = None

    return {
        "url": url,
        "scheme": proto,
        "host": display_host,
        "port": display_port,
        "source": "request_host",
        "mode": mode,
        "headers": ["X-Access-Key", "X-Secret-Key"],
        "hint": (
            "地址按当前请求 Host 推导，服务器换 IP 后刷新页面即可更新；"
            "客户端与服务器不在同一内网时，请手动改为可访问的域名或公网 IP。"
        ),
    }


@router.get("/mcp-endpoint")
async def system_mcp_endpoint(
    request: Request,
    _current_user: dict = Depends(get_current_user),
):
    """返回前端应展示给 MCP 客户端的连接地址（按请求 Host 动态推导）。"""
    return resolve_mcp_endpoint(
        host=request.headers.get("host"),
        forwarded_host=request.headers.get("x-forwarded-host"),
        forwarded_proto=request.headers.get("x-forwarded-proto"),
        scheme=request.url.scheme,
    )


@router.get("/version")
async def system_version(force: bool = False):
    """当前运行代码版本与上游更新检查。

    - version/commit/branch：由 deploy/update.sh 写入 version.json（build 时拷入镜像）。
    - update：读取 Gitea release-index.json，用本机 commit 在提交列表中的
      下标算出落后数。容器无外网、索引不可用或未走 update.sh 时省略；
      force=true 可绕过缓存强制刷新。更新检查失败不影响版本读取。
    """
    info = get_version_info()
    try:
        update = await check_updates(force=force)
    except Exception:
        update = None
    return {
        "version": info["version"],
        "edition": settings.edition,
        "commit": info["commit"],
        "branch": info["branch"],
        "update": update,
    }


@router.get("/capabilities")
async def get_capabilities():
    """获取当前版本的系统能力与开关"""
    return settings.capabilities


@router.get("/ui-config")
async def get_ui_config():
    """返回前端公开 UI 功能开关（非管理员可读）。"""
    return get_ui_flags()
