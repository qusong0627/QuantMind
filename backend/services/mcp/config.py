"""MCP service configuration (environment variables only)."""

import os


def _env_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


class Config:
    def __init__(self) -> None:
        self.enabled = _env_bool("MCP_ENABLED", True)
        self.host = _env_str("MCP_HOST", "0.0.0.0")
        self.port = _env_int("MCP_PORT", 8010)

        # Business services. MCP talks to them with X-Internal-Call identity
        # headers; it never accepts a client-supplied upstream URL.
        self.api_base_url = _env_str(
            "MCP_API_BASE_URL", "http://127.0.0.1:8000"
        ).rstrip("/")
        self.engine_base_url = _env_str(
            "MCP_ENGINE_BASE_URL", "http://127.0.0.1:8001"
        ).rstrip("/")
        self.internal_call_secret = _env_str("INTERNAL_CALL_SECRET", "")

        # Timeouts (milliseconds).
        self.read_timeout_ms = _env_int("MCP_READ_TIMEOUT_MS", 15000)
        self.heavy_timeout_ms = _env_int("MCP_HEAVY_TIMEOUT_MS", 30000)
        self.report_timeout_ms = _env_int("MCP_REPORT_TIMEOUT_MS", 60000)
        self.submit_timeout_ms = _env_int("MCP_SUBMIT_TIMEOUT_MS", 60000)
        self.inference_sync_timeout_ms = _env_int(
            "MCP_INFERENCE_SYNC_TIMEOUT_MS", 300000
        )

        # Task registry / idempotency.
        self.task_registry_ttl_s = _env_int("MCP_TASK_REGISTRY_TTL_S", 604800)
        self.max_task_concurrency = _env_int("MCP_MAX_TASK_CONCURRENCY", 3)
        self.poll_after_ms_fast = _env_int("MCP_POLL_AFTER_MS_FAST", 5000)
        self.poll_after_ms_slow = _env_int("MCP_POLL_AFTER_MS_SLOW", 30000)
        self.poll_fast_window_s = _env_int("MCP_POLL_FAST_WINDOW_S", 30)
        # A task that is still "pending" long after submission was most likely
        # never polled to its terminal state; stop counting it against the
        # per-user concurrency quota so the quota cannot deadlock for 6h.
        self.pending_stale_s = _env_int("MCP_PENDING_STALE_S", 1800)
        self.active_task_max_age_s = _env_int("MCP_ACTIVE_TASK_MAX_AGE_S", 21600)

        # Governance.
        self.rate_limit_per_min = _env_int("MCP_RATE_LIMIT_PER_MIN", 60)
        # Reconnect window after a failed Redis probe. Without it a single
        # transient failure would pin the process to the in-memory fallback
        # for its whole lifetime.
        self.redis_retry_s = _env_int("MCP_REDIS_RETRY_S", 30)
        self.max_request_bytes = _env_int("MCP_MAX_REQUEST_BYTES", 2 * 1024 * 1024)

        # Redis (task registry / idempotency / rate limit).
        self.redis_host = _env_str("REDIS_HOST", "127.0.0.1")
        self.redis_port = _env_int("REDIS_PORT", 6379)
        self.redis_password = _env_str("REDIS_PASSWORD", "")
        self.redis_db = _env_int("MCP_REDIS_DB", 0)

        self.log_level = _env_str("MCP_LOG_LEVEL", "INFO").upper()

    def service_base(self, service: str) -> str:
        return self.engine_base_url if service == "engine" else self.api_base_url


config = Config()
