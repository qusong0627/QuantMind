"""Unified task ids, status normalization and the Redis task index."""

import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .config import config
from .errors import McpError

logger = logging.getLogger(__name__)

TERMINAL_STATES = {"succeeded", "failed", "cancelled", "not_found"}
ACTIVE_STATES = {"pending", "running", "submitting"}

STATE_MAP: dict[str, str] = {
    "pending": "pending",
    "queued": "pending",
    "created": "pending",
    "submitted": "pending",
    "waiting": "pending",
    "accepted": "pending",
    "running": "running",
    "processing": "running",
    "in_progress": "running",
    "inprogress": "running",
    "started": "running",
    "provisioning": "running",
    "waiting_callback": "running",
    "training": "running",
    "backtesting": "running",
    "evaluating": "running",
    "stopping": "running",
    "succeeded": "succeeded",
    "success": "succeeded",
    "completed": "succeeded",
    "complete": "succeeded",
    "done": "succeeded",
    "finished": "succeeded",
    "partial": "succeeded",
    "failed": "failed",
    "failure": "failed",
    "error": "failed",
    "timeout": "failed",
    "timed_out": "failed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "stopped": "cancelled",
    "terminated": "cancelled",
    "not_found": "not_found",
    "notfound": "not_found",
    "missing": "not_found",
}


def normalize_state(raw: Any) -> str:
    if raw is None:
        return "pending"
    text = str(raw).strip().lower()
    if not text:
        return "pending"
    return STATE_MAP.get(text, "running")


@dataclass(frozen=True)
class KindSpec:
    kind: str
    abbr: str
    label: str
    service: str
    status_path: str | None
    cancel_path: str | None = None
    cancellable: bool = False
    sync: bool = False
    note: str = ""


KINDS: dict[str, KindSpec] = {
    "model_training": KindSpec(
        kind="model_training",
        abbr="tr",
        label="模型训练",
        service="api",
        status_path="/api/v1/models/training-runs/{id}",
        cancel_path="/api/v1/models/training-runs/{id}/cancel",
        cancellable=True,
    ),
    "inference_batch": KindSpec(
        kind="inference_batch",
        abbr="ib",
        label="批量推理",
        service="api",
        status_path="/api/v1/models/inference/batch/{id}",
        cancellable=False,
        note="批量推理暂不支持取消",
    ),
    "inference_single": KindSpec(
        kind="inference_single",
        abbr="is",
        label="单次推理",
        service="api",
        status_path=None,
        sync=True,
        cancellable=False,
        note="单次推理同步执行，提交即结果；保留该类型以便解析历史的 task_is_* ID",
    ),
    "alpha_factor_mining": KindSpec(
        kind="alpha_factor_mining",
        abbr="fm",
        label="因子挖掘",
        service="engine",
        status_path="/api/v1/alpha-agent/tasks/{id}",
        cancel_path="/api/v1/alpha-agent/tasks/{id}/cancel",
        cancellable=True,
    ),
    "factor_job": KindSpec(
        kind="factor_job",
        abbr="fj",
        label="因子作业",
        service="engine",
        status_path="/api/v1/alpha-agent/factor-jobs/{id}",
        cancel_path="/api/v1/alpha-agent/factor-jobs/{id}/cancel",
        cancellable=True,
    ),
    "qlib_backtest": KindSpec(
        kind="qlib_backtest",
        abbr="bt",
        label="策略回测",
        service="engine",
        status_path="/api/v1/qlib/backtest/{id}/status",
        cancel_path="/api/v1/qlib/task/{id}/stop",
        cancellable=True,
    ),
}

ABBR_TO_KIND = {spec.abbr: spec for spec in KINDS.values()}


def build_task_id(kind: str, upstream_id: str) -> str:
    spec = KINDS.get(kind)
    if spec is None:
        raise McpError("INVALID_ARGUMENT", f"未知任务类型: {kind}")
    upstream = str(upstream_id or "").strip()
    if not upstream:
        raise McpError("INTERNAL_ERROR", "上游未返回任务 ID")
    return f"task_{spec.abbr}_{upstream}"


def parse_task_id(task_id: Any) -> tuple[KindSpec, str] | None:
    if not isinstance(task_id, str):
        return None
    value = task_id.strip()
    if not value.startswith("task_"):
        return None
    parts = value.split("_", 2)
    if len(parts) != 3 or not parts[2]:
        return None
    spec = ABBR_TO_KIND.get(parts[1])
    if spec is None:
        return None
    return spec, parts[2]


def _upstream_status(data: Any) -> Any:
    if not isinstance(data, dict):
        return None
    return data.get("status") or data.get("raw_status")


def status_from_payload(kind: str, data: Any) -> tuple[str, Any]:
    """Return (normalized_status, raw_status). Missing status is not running."""
    raw = _upstream_status(data)
    if kind == "qlib_backtest" and raw is None:
        return "not_found", None
    return normalize_state(raw), raw


class _RedisTaskStore:
    def __init__(self) -> None:
        self._client = None
        self._checked = False
        self._retry_at = 0.0
        self._lock = threading.Lock()
        self._memory: dict[str, tuple[str, float]] = {}
        self._indexes: dict[str, dict[str, float]] = {}

    def client(self):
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
                    decode_responses=True,
                )
                client.ping()
                self._client = client
            except Exception as exc:
                logger.warning("MCP task registry falling back to memory: %s", exc)
                self._client = None
                # Retry later instead of latching the in-memory fallback for the
                # whole process lifetime; a single Redis blip must not turn task
                # list / idempotency / rate limit process-local until restart.
                self._retry_at = time.time() + config.redis_retry_s
            self._checked = True
        return self._client

    @staticmethod
    def _key(task_id: str) -> str:
        return f"mcp:task:{task_id}"

    @staticmethod
    def _index_key(owner: str) -> str:
        return f"mcp:tasks:{owner}"

    def save(self, record: dict[str, Any]) -> None:
        task_id = str(record["task_id"])
        owner = str(record["owner"])
        payload = json.dumps(record, ensure_ascii=False)
        ttl = config.task_registry_ttl_s
        client = self.client()
        if client is not None:
            try:
                pipe = client.pipeline()
                pipe.set(self._key(task_id), payload, ex=ttl)
                pipe.zadd(
                    self._index_key(owner), {task_id: float(record["created_at"])}
                )
                pipe.expire(self._index_key(owner), ttl)
                pipe.execute()
                return
            except Exception as exc:
                logger.warning("MCP task registry write failed: %s", exc)
        now = time.time()
        with self._lock:
            self._memory[task_id] = (payload, now + ttl)
            index = self._indexes.setdefault(owner, {})
            index[task_id] = float(record["created_at"])

    def get(self, task_id: str) -> dict[str, Any] | None:
        client = self.client()
        if client is not None:
            try:
                payload = client.get(self._key(task_id))
                return json.loads(payload) if payload else None
            except Exception:
                return None
        with self._lock:
            item = self._memory.get(task_id)
            if not item or item[1] <= time.time():
                self._memory.pop(task_id, None)
                return None
            return json.loads(item[0])

    def update_status(self, task_id: str, status: str, raw_status: Any = None) -> None:
        record = self.get(task_id)
        if not record:
            return
        record["status"] = status
        record["raw_status"] = raw_status
        record["updated_at"] = time.time()
        self.save(record)

    def get_many(self, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Read several records in one round trip (list/active count hot path)."""
        if not task_ids:
            return {}
        client = self.client()
        if client is not None:
            try:
                raw = client.mget([self._key(task_id) for task_id in task_ids])
            except Exception:
                return {}
            records: dict[str, dict[str, Any]] = {}
            for task_id, payload in zip(task_ids, raw, strict=False):
                if payload:
                    try:
                        records[task_id] = json.loads(payload)
                    except ValueError:
                        continue
            return records
        now = time.time()
        records = {}
        with self._lock:
            for task_id in task_ids:
                item = self._memory.get(task_id)
                if item is None:
                    continue
                if item[1] <= now:
                    self._memory.pop(task_id, None)
                    continue
                records[task_id] = json.loads(item[0])
        return records

    def _scan_ids(self, owner: str, limit: int) -> list[str]:
        client = self.client()
        if client is not None:
            try:
                return [
                    str(task_id)
                    for task_id in client.zrevrange(
                        self._index_key(owner), 0, max(0, limit - 1)
                    )
                ]
            except Exception:
                return []
        with self._lock:
            index = self._indexes.get(owner, {})
            ordered = sorted(index.items(), key=lambda item: item[1], reverse=True)
            return [task_id for task_id, _score in ordered[:limit]]

    def _prune_memory(self) -> None:
        """Drop expired records and their index entries (memory fallback only)."""
        now = time.time()
        with self._lock:
            for task_id, (_payload, expires_at) in list(self._memory.items()):
                if expires_at <= now:
                    self._memory.pop(task_id, None)
                    for index in self._indexes.values():
                        index.pop(task_id, None)
            for owner, index in list(self._indexes.items()):
                for task_id in list(index):
                    if task_id not in self._memory:
                        index.pop(task_id, None)
                if not index:
                    self._indexes.pop(owner, None)

    def list(
        self,
        owner: str,
        limit: int = 20,
        *,
        kind: str = "",
        status: str = "",
    ) -> list[dict[str, Any]]:
        if self.client() is None:
            self._prune_memory()
        # Filters are applied over an over-scanned window; filtering after a
        # single page would return 0 rows even when matches exist deeper in the
        # index. The scan cap bounds the cost on long-lived accounts.
        scan = min(max(limit * 10, 100), 500) if (kind or status) else limit
        task_ids = self._scan_ids(owner, scan)
        records = self.get_many(task_ids)
        out: list[dict[str, Any]] = []
        for task_id in task_ids:
            record = records.get(task_id)
            if not record:
                continue
            if kind and str(record.get("kind") or "") != kind:
                continue
            if status and normalize_state(record.get("status")) != status:
                continue
            out.append(record)
            if len(out) >= limit:
                break
        return out

    def active_count(self, owner: str) -> int:
        now = time.time()
        count = 0
        for record in self.list(owner, limit=200):
            status = str(record.get("status") or "pending")
            created_at = float(record.get("created_at") or 0)
            age = now - created_at
            if status == "running":
                if age < config.active_task_max_age_s:
                    count += 1
            elif status in ACTIVE_STATES:
                # Unpolled submissions stay "pending" forever; only count them
                # while they are plausibly still queued.
                if age < config.pending_stale_s:
                    count += 1
        return count


task_store = _RedisTaskStore()


class SubmissionStore:
    """Idempotency receipts for task submissions.

    A receipt is created before the upstream call and finalized after it. A
    retry with the same key while the first submit is in flight gets CONFLICT,
    so it never starts a second upstream task.
    """

    @staticmethod
    def _key(owner: str, tool: str, key: str) -> str:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return f"mcp:idem:{owner}:{tool}:{digest}"

    @staticmethod
    def _args_digest(args: dict[str, Any]) -> str:
        payload = {
            key: value for key, value in args.items() if key != "idempotency_key"
        }
        return hashlib.sha256(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=str,
            ).encode("utf-8")
        ).hexdigest()

    def begin(
        self, owner: str, tool: str, args: dict[str, Any]
    ) -> tuple[tuple[str, str] | None, dict[str, Any] | None]:
        key = str(args.get("idempotency_key") or "").strip()
        if not key:
            return None, None
        digest = self._args_digest(args)
        redis_key = self._key(owner, tool, key)
        record = {"state": "submitting", "digest": digest, "created_at": time.time()}
        ttl = config.task_registry_ttl_s

        client = task_store.client()
        if client is not None:
            try:
                created = client.set(
                    redis_key,
                    json.dumps(record, ensure_ascii=False),
                    nx=True,
                    ex=ttl,
                )
                if created:
                    return (redis_key, digest), None
                raw = client.get(redis_key)
                existing = json.loads(raw) if raw else None
            except Exception as exc:
                raise McpError(
                    "UPSTREAM_UNAVAILABLE",
                    "提交登记暂不可用",
                    failed_source="idempotency",
                ) from exc
        else:
            existing = None
            with task_store._lock:
                item = task_store._memory.get(redis_key)
                if item is None or item[1] <= time.time():
                    task_store._memory[redis_key] = (
                        json.dumps(record, ensure_ascii=False),
                        time.time() + ttl,
                    )
                    return (redis_key, digest), None
                existing = json.loads(item[0])

        if not isinstance(existing, dict):
            raise McpError("CONFLICT", "提交登记状态异常，请查询任务历史")
        if existing.get("digest") != digest:
            raise McpError("CONFLICT", "同一幂等键不能用于不同请求")
        if existing.get("state") == "finished" and isinstance(
            existing.get("envelope"), dict
        ):
            return None, existing["envelope"]
        raise McpError(
            "CONFLICT",
            "该请求正在提交或结果尚待核对，请先用 qm_task_list 核对是否已创建任务，"
            "不要更换或复用幂等键重复提交",
            details={"submission_state": "submitting_or_unknown"},
        )

    def finish(
        self,
        reservation: tuple[str, str] | None,
        envelope: dict[str, Any],
    ) -> None:
        if reservation is None:
            return
        redis_key, digest = reservation
        record = {"state": "finished", "digest": digest, "envelope": envelope}
        client = task_store.client()
        if client is not None:
            try:
                client.set(
                    redis_key,
                    json.dumps(record, ensure_ascii=False),
                    ex=config.task_registry_ttl_s,
                )
                return
            except Exception as exc:
                raise McpError(
                    "UPSTREAM_UNAVAILABLE", "提交回执保存失败，请查询任务历史"
                ) from exc
        with task_store._lock:
            task_store._memory[redis_key] = (
                json.dumps(record, ensure_ascii=False),
                time.time() + config.task_registry_ttl_s,
            )

    def keep(self, reservation: tuple[str, str] | None) -> None:
        """Keep a receipt whose submission outcome is unknown.

        The upstream may already have accepted the task (timeout after the
        request reached it). Keeping the receipt makes a retry with the same
        idempotency key fail with CONFLICT instead of starting a second task.
        """
        if reservation is None:
            return
        redis_key, _digest = reservation
        client = task_store.client()
        if client is not None:
            try:
                client.expire(redis_key, config.task_registry_ttl_s)
                return
            except Exception as exc:
                logger.warning("MCP idempotency receipt keep failed: %s", exc)
                return
        with task_store._lock:
            item = task_store._memory.get(redis_key)
            if item is not None:
                task_store._memory[redis_key] = (
                    item[0],
                    time.time() + config.task_registry_ttl_s,
                )

    def drop(self, reservation: tuple[str, str] | None) -> None:
        if reservation is None:
            return
        redis_key, _digest = reservation
        client = task_store.client()
        if client is not None:
            try:
                client.delete(redis_key)
                return
            except Exception:
                pass
        with task_store._lock:
            task_store._memory.pop(redis_key, None)


submission_store = SubmissionStore()
