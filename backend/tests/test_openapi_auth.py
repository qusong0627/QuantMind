"""OpenAPI 令牌签发/验签往返测试（不碰 DB）。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.api.user_app.middleware.openapi_auth import (
    TOKEN_TYPE,
    issue_openapi_token,
    resolve_effective_scopes,
    verify_openapi_token,
)
from backend.services.api.user_app.services.api_key_service import (
    DEFAULT_KEY_PERMISSIONS,
    is_mcp_only_key,
)


def test_issue_verify_roundtrip():
    token, ttl = issue_openapi_token(
        user_id="10000001",
        tenant_id="default",
        access_key="qm_live_test",
        scopes=["news.read"],
    )
    assert ttl == 12 * 3600
    payload = verify_openapi_token(token)
    assert payload is not None
    assert payload["typ"] == TOKEN_TYPE
    assert payload["sub"] == "10000001"
    assert payload["ak"] == "qm_live_test"
    assert payload["scopes"] == ["news.read"]


def test_tampered_token_rejected():
    token, _ = issue_openapi_token(
        user_id="u", tenant_id="t", access_key="qm_live_x", scopes=[]
    )
    assert verify_openapi_token(token + "tamper") is None
    assert verify_openapi_token("not-a-token") is None
    assert verify_openapi_token("") is None


def test_effective_scopes():
    # 老 Key（permissions 为空）全开；显式填写则取交集
    assert resolve_effective_scopes(None) == {"news.read", "inference.read", "paper.read"}
    assert resolve_effective_scopes([]) == {"news.read", "inference.read", "paper.read"}
    assert resolve_effective_scopes(["news.read"]) == {"news.read"}
    assert resolve_effective_scopes(["news.read", "bogus"]) == {"news.read"}
    # MCP scopes 必须显式写入；空 permissions 不会自动获得算力任务权限。
    assert resolve_effective_scopes(["quant.read", "task.run"]) == {
        "quant.read",
        "task.run",
    }
    assert "task.run" not in resolve_effective_scopes(None)
    assert "quant.read" not in resolve_effective_scopes([])

    # 存量 /api-keys/init 默认 Key 仅写 ["trade.read", "trade.write"]，应兼容获得 OpenAPI 读权限
    assert resolve_effective_scopes(["trade.read", "trade.write"]) == {
        "news.read",
        "inference.read",
        "paper.read",
    }
    assert resolve_effective_scopes(["trade.read"]) == {
        "news.read",
        "inference.read",
        "paper.read",
    }
    assert "task.run" not in resolve_effective_scopes(["trade.read", "trade.write"])
    # 显式指定了某个 OpenAPI scope 时不放大到其它 scope
    assert resolve_effective_scopes(["trade.read", "news.read"]) == {"news.read"}
    # 纯无效权限不会误放行
    assert resolve_effective_scopes(["bogus"]) == frozenset()
    # 新建默认 Key 显式包含全部 OpenAPI 读权限
    assert resolve_effective_scopes(list(DEFAULT_KEY_PERMISSIONS)) == {
        "news.read",
        "inference.read",
        "paper.read",
    }


def test_is_mcp_only_key():
    assert is_mcp_only_key(["quant.read", "task.run"]) is True
    assert is_mcp_only_key(["quant.read"]) is True
    assert is_mcp_only_key([]) is False
    assert is_mcp_only_key(None) is False
    assert is_mcp_only_key(["trade.read", "trade.write"]) is False
    assert is_mcp_only_key(list(DEFAULT_KEY_PERMISSIONS)) is False
    assert is_mcp_only_key(["quant.read", "news.read"]) is False


def test_get_openapi_user_uses_live_db_permissions(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from fastapi.security import HTTPAuthorizationCredentials

    from backend.services.api.user_app.middleware import openapi_auth

    # 模拟旧 Token 里 scopes 为空（例如修复前签发给 trade.* 默认 Key 的令牌）
    token, _ = issue_openapi_token(
        user_id="10000001",
        tenant_id="default",
        access_key="qm_live_legacy",
        scopes=[],
    )
    fake_key = SimpleNamespace(
        is_active=True,
        expires_at=None,
        permissions=["trade.read", "trade.write"],
    )

    class _FakeResult:
        def scalar_one_or_none(self):
            return fake_key

    class _FakeSession:
        async def execute(self, _stmt):
            return _FakeResult()

    @asynccontextmanager
    async def _fake_get_session(read_only=True):
        yield _FakeSession()

    monkeypatch.setattr(openapi_auth, "get_session", _fake_get_session)
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    user = asyncio.run(openapi_auth.get_openapi_user(request=None, credentials=creds))
    assert user["scopes"] == ["inference.read", "news.read", "paper.read"]
