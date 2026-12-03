"""MCP error envelope and upstream status mapping."""

import re
from typing import Any

_CAPACITY_LIMIT = re.compile(r"名额已满|已有.{0,16}在运行|排队上限|并发超限")
_EMBEDDED_CLIENT_STATUS = re.compile(r"拒绝派发（HTTP\s*(4\d\d)\b")

ERROR_CATALOG: dict[str, tuple[bool, str]] = {
    "AUTH_MISSING_CREDENTIAL": (False, "请配置 X-Access-Key 与 X-Secret-Key"),
    "AUTH_INVALID_KEY": (False, "凭据无效或已停用"),
    "SCOPE_DENIED": (False, "当前 Key 无该权限"),
    "TOOL_NOT_FOUND": (False, "该工具不存在或未授权"),
    "INVALID_ARGUMENT": (False, "入参不满足约束"),
    "NOT_FOUND": (False, "业务对象不存在"),
    "CONFLICT": (True, "已有同类型任务在跑，或请求冲突"),
    "UPSTREAM_TIMEOUT": (True, "上游超时，建议稍后重试"),
    "UPSTREAM_UNAVAILABLE": (True, "上游暂时不可用"),
    "UPSTREAM_ERROR": (False, "上游返回错误"),
    "RATE_LIMITED": (True, "请求过于频繁"),
    "CONCURRENCY_LIMITED": (True, "并发或任务名额已满"),
    "TASK_NOT_CANCELLABLE": (False, "该任务不支持取消"),
    "TASK_NOT_FOUND": (False, "任务不存在或已过期"),
    "PRECONDITION_FAILED": (False, "环境未就绪"),
    "INTERNAL_ERROR": (True, "MCP 内部异常"),
}

STATUS_TO_CODE: dict[int, str] = {
    401: "AUTH_INVALID_KEY",
    403: "UPSTREAM_ERROR",
    404: "NOT_FOUND",
    409: "CONFLICT",
    412: "PRECONDITION_FAILED",
    422: "INVALID_ARGUMENT",
    429: "RATE_LIMITED",
    507: "CONCURRENCY_LIMITED",
}


def error_payload(
    code: str,
    message: str | None = None,
    *,
    retryable: bool | None = None,
    failed_source: str | None = None,
    upstream_status: int | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    default_retryable, default_message = ERROR_CATALOG.get(code, (False, "未分类错误"))
    payload: dict[str, Any] = {
        "code": code,
        "message": message or default_message,
        "retryable": default_retryable if retryable is None else retryable,
    }
    if failed_source:
        payload["failed_source"] = failed_source
    if upstream_status is not None:
        payload["upstream_status"] = upstream_status
    if details:
        payload.update(details)
    return payload


def failure(code: str, message: str | None = None, **kwargs: Any) -> dict[str, Any]:
    return {"ok": False, "error": error_payload(code, message, **kwargs)}


def from_upstream_status(
    status: int,
    *,
    failed_source: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    embedded = _EMBEDDED_CLIENT_STATUS.search(message or "")
    embedded_status = int(embedded.group(1)) if embedded else None
    effective = embedded_status if embedded_status is not None else status

    if status == 501:
        code = "UPSTREAM_ERROR"
    elif status == 507 or effective == 507:
        code = "CONCURRENCY_LIMITED"
    elif effective == 429 and message and _CAPACITY_LIMIT.search(message):
        code = "CONCURRENCY_LIMITED"
    elif embedded_status is not None:
        code = STATUS_TO_CODE.get(embedded_status, "UPSTREAM_ERROR")
    elif status >= 500:
        code = "UPSTREAM_UNAVAILABLE"
    else:
        code = STATUS_TO_CODE.get(status, "UPSTREAM_ERROR")

    return failure(code, message, failed_source=failed_source, upstream_status=status)


class McpError(Exception):
    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
        failed_source: str | None = None,
        upstream_status: int | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message
        self.details = details or {}
        self.failed_source = failed_source
        self.upstream_status = upstream_status
        self.retryable = retryable

    def to_envelope(self) -> dict[str, Any]:
        return failure(
            self.code,
            self.message,
            retryable=self.retryable,
            failed_source=self.failed_source,
            upstream_status=self.upstream_status,
            details=self.details or None,
        )
