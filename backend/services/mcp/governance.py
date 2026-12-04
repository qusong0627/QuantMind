"""Rate limiting and audit logging."""

import hashlib
import json
import logging
import threading
import time
from typing import Any

from .config import config

logger = logging.getLogger("quantmind.mcp.audit")


class RateLimiter:
    def __init__(self) -> None:
        self._client = None
        self._checked = False
        self._retry_at = 0.0
        self._lock = threading.Lock()
        self._memory: dict[str, tuple[int, float]] = {}

    def _get_client(self):
        now = time.time()
        if self._checked and (self._client is not None or now < self._retry_at):
            return self._client
        with self._lock:
            if self._checked and (
                self._client is not None or time.time() < self._retry_at
            ):
                return self._client
            try:
                import redis  # type: ignore

                client = redis.Redis(
                    host=config.redis_host,
                    port=config.redis_port,
                    password=config.redis_password or None,
                    db=config.redis_db,
                    socket_connect_timeout=1,
                    socket_timeout=1,
                )
                client.ping()
                self._client = client
            except Exception as exc:
                logger.warning("MCP rate limiter falling back to memory: %s", exc)
                self._client = None
                self._retry_at = time.time() + config.redis_retry_s
            self._checked = True
        return self._client

    def consume(
        self, subject: str, *, limit: int, window_s: int = 60
    ) -> tuple[bool, int]:
        bucket = int(time.time()) // window_s
        key = f"mcp:rl:{subject}:{bucket}"
        client = self._get_client()
        if client is not None:
            try:
                pipe = client.pipeline()
                pipe.incr(key)
                pipe.expire(key, window_s + 5)
                count, _ = pipe.execute()
                if int(count) > limit:
                    ttl = client.ttl(key)
                    return False, max(
                        200, (ttl if ttl and ttl > 0 else window_s) * 1000
                    )
                return True, 0
            except Exception as exc:
                logger.warning("MCP rate limit Redis error, using memory: %s", exc)

        now = time.time()
        with self._lock:
            count, expires_at = self._memory.get(key, (0, now + window_s))
            if expires_at <= now:
                count, expires_at = 0, now + window_s
            count += 1
            self._memory[key] = (count, expires_at)
        if count > limit:
            return False, max(200, int((expires_at - now) * 1000))
        return True, 0


def _subject_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def audit(
    *,
    trace_id: str,
    identity,
    tool_name: str,
    status: str,
    error_code: str | None,
    elapsed_ms: float,
    upstream_calls: int,
    response_bytes: int,
    client_info: dict[str, Any] | None = None,
    replayed: bool = False,
) -> None:
    logger.info(
        json.dumps(
            {
                "event": "mcp_tool_call",
                "trace_id": trace_id,
                "user_id": identity.user_id,
                "tenant_id": identity.tenant_id,
                "access_key": _subject_hash(identity.access_key),
                "tool": tool_name,
                "status": status,
                "error_code": error_code,
                "elapsed_ms": int(elapsed_ms),
                "upstream_calls": upstream_calls,
                "response_bytes": response_bytes,
                "replayed": replayed,
                "client": client_info or {},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )


rate_limiter = RateLimiter()
