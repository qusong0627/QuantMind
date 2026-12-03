"""MCP 展示地址动态解析的单元测试。"""

from backend.services.api.routers.system import resolve_mcp_endpoint


def test_direct_host_uses_mcp_port(monkeypatch):
    monkeypatch.delenv("MCP_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("MCP_PUBLIC_MODE", raising=False)
    monkeypatch.setenv("MCP_PUBLIC_PORT", "8010")

    result = resolve_mcp_endpoint(
        host="192.168.1.10:8000",
        forwarded_host=None,
        forwarded_proto=None,
        scheme="http",
    )

    assert result["url"] == "http://192.168.1.10:8010/mcp"
    assert result["source"] == "request_host"
    assert result["mode"] == "port"


def test_forwarded_host_uses_same_origin_path(monkeypatch):
    monkeypatch.delenv("MCP_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("MCP_PUBLIC_MODE", raising=False)

    result = resolve_mcp_endpoint(
        host="127.0.0.1:8000",
        forwarded_host="qm.example.com",
        forwarded_proto="https",
        scheme="http",
    )

    assert result["url"] == "https://qm.example.com/mcp"
    assert result["mode"] == "path"
    assert result["scheme"] == "https"


def test_explicit_base_url_override(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_BASE_URL", "https://mcp.example.com/")

    result = resolve_mcp_endpoint(
        host="192.168.1.10:8000",
        forwarded_host=None,
        forwarded_proto=None,
        scheme="http",
    )

    assert result["url"] == "https://mcp.example.com/mcp"
    assert result["source"] == "env_override"
    assert result["mode"] == "override"


def test_override_keeps_explicit_mcp_path(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_BASE_URL", "https://example.com/gateway/mcp")

    result = resolve_mcp_endpoint(
        host="127.0.0.1:8000",
        forwarded_host=None,
        forwarded_proto=None,
        scheme="http",
    )

    assert result["url"] == "https://example.com/gateway/mcp"


def test_ipv6_host_is_bracketed(monkeypatch):
    monkeypatch.delenv("MCP_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("MCP_PUBLIC_MODE", raising=False)

    result = resolve_mcp_endpoint(
        host="[::1]:8000",
        forwarded_host=None,
        forwarded_proto=None,
        scheme="http",
    )

    assert result["url"] == "http://[::1]:8010/mcp"


def test_path_mode_keeps_host_port(monkeypatch):
    monkeypatch.delenv("MCP_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("MCP_PUBLIC_MODE", "path")

    result = resolve_mcp_endpoint(
        host="192.168.1.10:8000",
        forwarded_host=None,
        forwarded_proto=None,
        scheme="http",
    )

    assert result["url"] == "http://192.168.1.10:8000/mcp"
    assert result["mode"] == "path"
