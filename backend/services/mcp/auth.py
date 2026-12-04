"""AK/SK introspection and short-lived identity cache."""

import hashlib
import hmac
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import httpx

from .config import config
from .errors import McpError

INTROSPECT_TIMEOUT_S = 8.0
IDENTITY_CACHE_TTL_S = 60.0


@dataclass
class Identity:
    access_key: str
    user_id: str
    tenant_id: str
    scopes: list[str] = field(default_factory=list)
    expires_at: str | None = None

    @property
    def owner(self) -> str:
        return f"{self.tenant_id}:{self.user_id}"

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes

    def has_all(self, scopes: list[str]) -> bool:
        return all(scope in self.scopes for scope in scopes)


def _cache_key(access_key: str) -> str:
    return hashlib.sha256(access_key.encode("utf-8")).hexdigest()[:32]


class TokenExchange:
    def __init__(self) -> None:
        self._cache: OrderedDict[str, tuple[bytes, Identity, float]] = OrderedDict()
        self._hmac_key = secrets.token_bytes(32)
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=INTROSPECT_TIMEOUT_S)
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def resolve(self, access_key: str | None, secret_key: str | None) -> Identity:
        if not access_key or not secret_key:
            raise McpError("AUTH_MISSING_CREDENTIAL")

        key = _cache_key(access_key)
        fingerprint = hmac.digest(self._hmac_key, secret_key.encode(), "sha256")
        cached = self._cache.get(key)
        if (
            cached
            and hmac.compare_digest(cached[0], fingerprint)
            and cached[2] > time.time()
        ):
            self._cache.move_to_end(key)
            return cached[1]

        identity = await self._introspect(access_key, secret_key)
        self._cache[key] = (fingerprint, identity, time.time() + IDENTITY_CACHE_TTL_S)
        self._cache.move_to_end(key)
        if len(self._cache) > 512:
            self._cache.popitem(last=False)
        return identity

    async def _introspect(self, access_key: str, secret_key: str) -> Identity:
        client = await self._get_client()
        url = f"{config.api_base_url}/api/v1/open/auth/introspect"
        try:
            response = await client.post(
                url,
                json={"access_key": access_key, "secret_key": secret_key},
            )
        except httpx.TimeoutException as exc:
            raise McpError(
                "UPSTREAM_TIMEOUT", "身份校验超时", failed_source="auth/introspect"
            ) from exc
        except httpx.HTTPError as exc:
            raise McpError(
                "UPSTREAM_UNAVAILABLE",
                "认证服务不可用",
                failed_source="auth/introspect",
            ) from exc

        if response.status_code == 401:
            raise McpError("AUTH_INVALID_KEY")
        if response.status_code >= 500:
            raise McpError(
                "UPSTREAM_UNAVAILABLE",
                "认证服务异常",
                upstream_status=response.status_code,
                failed_source="auth/introspect",
            )
        if response.status_code >= 400:
            raise McpError(
                "AUTH_INVALID_KEY",
                f"身份校验失败（HTTP {response.status_code}）",
                upstream_status=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise McpError("UPSTREAM_ERROR", "认证响应不是合法 JSON") from exc

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise McpError("UPSTREAM_ERROR", "认证响应缺少 data")
        user_id = str(data.get("user_id") or "").strip()
        tenant_id = str(data.get("tenant_id") or "default").strip() or "default"
        if not user_id:
            raise McpError("UPSTREAM_ERROR", "认证响应缺少 user_id")
        raw_scopes = data.get("scopes")
        scopes = (
            [str(scope) for scope in raw_scopes] if isinstance(raw_scopes, list) else []
        )
        return Identity(
            access_key=str(data.get("access_key") or access_key),
            user_id=user_id,
            tenant_id=tenant_id,
            scopes=scopes,
            expires_at=str(data.get("expires_at") or "").strip() or None,
        )

    def invalidate(self, access_key: str) -> None:
        self._cache.pop(_cache_key(access_key), None)


token_exchange = TokenExchange()
