"""AI-IDE 执行任务共享状态存储（Redis Hash + Stream）。

替代 executor.py 的进程内存 `jobs` dict + `asyncio.Queue`，让任意 engine
副本都能服务 /logs、/stop（创建仍 sticky 在单个 Pod，执行容器不迁移）。

Schema（db 0，与事件流同库）：
  Hash   qm:ai-ide:job:{job_id}   status/user_id/tenant_id/image/file/runner/
                                   request_meta(json)/created_at/updated_at/
                                   heartbeat_ts/cancel_requested/error
  Stream qm:ai-ide:logs:{job_id}  {line, ts}，MAXLEN 2000，EOF 以 "[EOF]" 行标记
  String qm:ai-ide:smoke:{sha1}   smoke 结果 JSON（替代 _SMOKE_CACHE）
三者 TTL 均为 AI_IDE_JOB_TTL_SECONDS（默认 7d），写时刷新。

存活语义：runner 每 ~30s 写 heartbeat；读时若 status 为 running/provisioning
且 heartbeat 超过 AI_IDE_JOB_HEARTBEAT_TIMEOUT（默认 300s）未更新，视为 owner
Pod 死亡，懒回收为 failed（无需后台任务/选主）。

Redis 不可用时 fail-closed（抛 RuntimeError → 上层转 503），禁止静默退化为
本机 dict（会重现跨副本 404）。
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("AI-IDE-JobStore")

_JOB_PREFIX = "qm:ai-ide:job:"
_LOGS_PREFIX = "qm:ai-ide:logs:"
_SMOKE_PREFIX = "qm:ai-ide:smoke:"
_EOF_LINE = "[EOF]"
_TERMINAL_STATUSES = {"completed", "failed", "stopped", "blocked"}
_ACTIVE_STATUSES = {"running", "provisioning"}


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


class AIdeJobStore:
    def __init__(
        self,
        client: Any | None = None,
        *,
        host: str | None = None,
        port: int | None = None,
        password: str | None = None,
        db: int | None = None,
    ) -> None:
        self._injected = client
        self._client: Any | None = client
        self.host = host or os.getenv("REDIS_HOST", "quantmind-redis")
        try:
            self.port = int(
                port if port is not None else os.getenv("REDIS_PORT", "6379")
            )
        except (TypeError, ValueError):
            self.port = 6379
        self.password = (
            password if password is not None else (os.getenv("REDIS_PASSWORD") or None)
        )
        try:
            self.db = int(db if db is not None else os.getenv("REDIS_DB", "0"))
        except (TypeError, ValueError):
            self.db = 0
        try:
            self.ttl_seconds = max(
                600, int(os.getenv("AI_IDE_JOB_TTL_SECONDS", "604800"))
            )
        except (TypeError, ValueError):
            self.ttl_seconds = 604800
        try:
            self.heartbeat_timeout = max(
                60, int(os.getenv("AI_IDE_JOB_HEARTBEAT_TIMEOUT", "300"))
            )
        except (TypeError, ValueError):
            self.heartbeat_timeout = 300
        try:
            self.stream_maxlen = max(
                200, int(os.getenv("AI_IDE_JOB_STREAM_MAXLEN", "2000"))
            )
        except (TypeError, ValueError):
            self.stream_maxlen = 2000

    # ── 连接 ──────────────────────────────────────────────────────────────
    def _connect(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import redis as redis_lib
        except ImportError as exc:
            raise RuntimeError("AI-IDE job store 需要 redis 包") from exc
        try:
            client = redis_lib.Redis(
                host=self.host,
                port=self.port,
                db=self.db,
                password=self.password,
                decode_responses=True,
                socket_timeout=3.0,
                socket_connect_timeout=3.0,
            )
            client.ping()
        except Exception as exc:
            raise RuntimeError(f"AI-IDE job store Redis 不可用: {exc}") from exc
        self._client = client
        return client

    def _job_key(self, job_id: str) -> str:
        return f"{_JOB_PREFIX}{job_id}"

    def _logs_key(self, job_id: str) -> str:
        return f"{_LOGS_PREFIX}{job_id}"

    # ── 创建/读取 ─────────────────────────────────────────────────────────
    def create_job(
        self,
        job_id: str,
        *,
        user_id: str,
        tenant_id: str,
        image: str,
        file: str,
        runner: str,
        request_meta: dict[str, Any] | None = None,
        status: str = "running",
    ) -> None:
        client = self._connect()
        now = _now_iso()
        client.hset(
            self._job_key(job_id),
            mapping={
                "status": status,
                "user_id": str(user_id),
                "tenant_id": str(tenant_id or "default"),
                "image": str(image or ""),
                "file": str(file or ""),
                "runner": str(runner or ""),
                "request_meta": json.dumps(request_meta or {}, ensure_ascii=False),
                "created_at": now,
                "updated_at": now,
                "heartbeat_ts": str(time.time()),
                "cancel_requested": "0",
                "executor_started": "0",
                "executor_stopped": "0",
                "error": "",
            },
        )
        client.expire(self._job_key(job_id), self.ttl_seconds)

    def get_job(
        self, job_id: str, *, user_id: str | None = None, tenant_id: str | None = None
    ) -> dict[str, Any] | None:
        """读任务并执行懒回收：owner 心跳过期且仍非终态 → 置 failed。"""
        client = self._connect()
        raw = client.hgetall(self._job_key(job_id))
        if not raw:
            return None
        job = {str(k): ("" if v is None else str(v)) for k, v in dict(raw).items()}
        if (user_id is None) != (tenant_id is None):
            raise ValueError("Both owner fields are required")
        if user_id is not None and (
            job.get("user_id") != user_id or job.get("tenant_id") != tenant_id
        ):
            return None
        try:
            meta = json.loads(job.get("request_meta") or "{}")
            job["request_meta"] = meta if isinstance(meta, dict) else {}
        except Exception:
            job["request_meta"] = {}
        status = job.get("status", "")
        if status in _ACTIVE_STATUSES:
            try:
                age = time.time() - float(job.get("heartbeat_ts") or 0)
            except (TypeError, ValueError):
                age = float("inf")
            if age > self.heartbeat_timeout:
                job["status"] = "failed"
                job["error"] = "runner lost (owner 心跳超时，懒回收)"
                try:
                    client.hset(
                        self._job_key(job_id),
                        mapping={
                            "status": "failed",
                            "error": job["error"],
                            "updated_at": _now_iso(),
                        },
                    )
                    self.append_log(
                        job_id, "[ERROR] runner lost: owner 心跳超时，任务已标记失败"
                    )
                    self.append_log(job_id, _EOF_LINE)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("AI-IDE 懒回收写入失败 %s: %s", job_id, exc)
        return job

    def set_status(
        self,
        job_id: str,
        status: str,
        *,
        progress: int | None = None,
        error: str | None = None,
    ) -> None:
        client = self._connect()
        mapping: dict[str, str] = {"status": status, "updated_at": _now_iso()}
        if progress is not None:
            mapping["progress"] = str(int(progress))
        if error is not None:
            mapping["error"] = str(error)
        client.hset(self._job_key(job_id), mapping=mapping)
        client.expire(self._job_key(job_id), self.ttl_seconds)

    def heartbeat(self, job_id: str) -> None:
        try:
            client = self._connect()
            client.hset(
                self._job_key(job_id),
                mapping={"heartbeat_ts": str(time.time()), "updated_at": _now_iso()},
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("AI-IDE heartbeat 失败 %s: %s", job_id, exc)

    def mark_executor_started(self, job_id: str) -> None:
        self._connect().hset(
            self._job_key(job_id),
            mapping={"executor_started": "1", "executor_stopped": "0"},
        )

    def mark_executor_stopped(self, job_id: str) -> None:
        self._connect().hset(
            self._job_key(job_id), mapping={"executor_stopped": "1"}
        )

    # ── 取消 ──────────────────────────────────────────────────────────────
    def request_cancel(self, job_id: str) -> bool:
        """置取消标志（stop 接口调用，owner 轮询到后杀容器）。非终态返回 True。"""
        client = self._connect()
        status = client.hget(self._job_key(job_id), "status")
        if not status or str(status) in _TERMINAL_STATUSES:
            return False
        client.hset(self._job_key(job_id), mapping={"cancel_requested": "1"})
        return True

    def cancel_requested(self, job_id: str) -> bool:
        try:
            return (
                str(self._connect().hget(self._job_key(job_id), "cancel_requested"))
                == "1"
            )
        except Exception:
            return False

    # ── 日志流 ────────────────────────────────────────────────────────────
    def append_log(self, job_id: str, line: str) -> None:
        text = str(line or "").rstrip("\n")
        if not text:
            return
        client = self._connect()
        client.xadd(
            self._logs_key(job_id),
            {"line": text, "ts": _now_iso()},
            maxlen=self.stream_maxlen,
            approximate=True,
        )
        client.expire(self._logs_key(job_id), self.ttl_seconds)

    def append_eof(self, job_id: str) -> None:
        self.append_log(job_id, _EOF_LINE)

    def read_logs(
        self,
        job_id: str,
        last_id: str = "0-0",
        *,
        count: int = 200,
        block_ms: int = 2000,
    ) -> tuple[list[tuple[str, str]], str]:
        """阻塞读新条目。返回 ([(id, line)], 新游标），超时返回 ([], 原游标）。"""
        client = self._connect()
        try:
            resp = client.xread(
                {self._logs_key(job_id): last_id}, block=block_ms, count=count
            )
        except Exception as exc:
            # 阻塞 XREAD 超出 Redis socket_timeout 时按空闲轮询返回，
            # 避免中断正在运行的回测 SSE 日志流。
            if exc.__class__.__name__ == "TimeoutError" and "redis" in type(exc).__module__:
                return [], last_id
            raise
        if not resp:
            return [], last_id
        entries: list[tuple[str, str]] = []
        cursor = last_id
        for _, items in resp:
            for entry_id, fields in items:
                cursor = str(entry_id)
                line = fields.get("line", "") if isinstance(fields, dict) else ""
                entries.append((cursor, str(line)))
        return entries, cursor

    # ── smoke 缓存（替代进程内存 _SMOKE_CACHE）─────────────────────────────
    def smoke_get(self, key: str) -> dict[str, Any] | None:
        try:
            raw = self._connect().get(f"{_SMOKE_PREFIX}{key}")
        except Exception:
            return None
        if not raw:
            return None
        try:
            parsed = json.loads(raw if isinstance(raw, str) else raw.decode())
            return parsed if isinstance(parsed, dict) and parsed.get("ok") else None
        except Exception:
            return None

    def smoke_put(
        self, key: str, result: dict[str, Any], ttl_seconds: int = 1800
    ) -> None:
        try:
            self._connect().setex(
                f"{_SMOKE_PREFIX}{key}",
                max(60, int(ttl_seconds)),
                json.dumps(result, ensure_ascii=False, default=str),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("AI-IDE smoke 缓存写入失败: %s", exc)


def get_job_store(client_factory: Callable[[], Any] | None = None) -> AIdeJobStore:
    """单测可注入 fake client：get_job_store(lambda: FakeRedis())。"""
    if client_factory is not None:
        return AIdeJobStore(client=client_factory())
    return AIdeJobStore()
