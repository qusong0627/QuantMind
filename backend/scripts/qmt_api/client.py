"""QMT 数据面统一调用层：HTTP 桥（8550）与 Redis RPC（大 QMT 直连）。

两条通道的边界（2026-11-17 实测）：

* HTTP 桥只放行只读白名单里的十来个方法，其余一律 403。
* Redis RPC 能取到财务/除权/板块/期权/港股通等扩展数据，但需要容器内的
  ``bigqmt_signal_trader`` 客户端。

调用方只关心 ``call(method, params) -> result``；传输差异由本模块收敛。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

BROKER_CONFIG_KEY = "broker:config:qmt_exec"
DEFAULT_REDIS_DB = 5


class QmtError(RuntimeError):
    """QMT 调用失败；``code`` 用于区分可重试/权限/通道卡死。"""

    def __init__(self, message: str, *, code: str = "QMT_ERROR", status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


def _env(name: str, default: str = "") -> str:
    return str(os.environ.get(name, default) or "")


def _as_result(payload: Any) -> Any:
    if isinstance(payload, dict) and "result" in payload:
        return payload["result"]
    return payload


@dataclass
class HttpBridge:
    """Windows 桥 8550 的 ``/api/v1/tdx/call``（``source=qmt``）。"""

    url: str
    token: str
    timeout: float = 120.0

    @classmethod
    def from_env(cls, timeout: float = 120.0) -> "HttpBridge":
        url = _env("TDX_BRIDGE_URL") or _env("QM_BRIDGE_URL")
        token = _env("TDX_BRIDGE_TOKEN") or _env("QM_BRIDGE_TOKEN")
        if not url or not token:
            raise QmtError(
                "TDX_BRIDGE_URL / TDX_BRIDGE_TOKEN 未配置（HTTP 通道不可用）",
                code="NOT_CONFIGURED",
            )
        return cls(url.rstrip("/"), token, timeout)

    def call(self, method: str, params: dict | None = None, source: str = "qmt") -> Any:
        body = {"method": method, "params": params or {}}
        if source:
            body["source"] = source
        req = urllib.request.Request(
            self.url + "/api/v1/tdx/call",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            code = "METHOD_NOT_ALLOWED" if exc.code == 403 else f"HTTP_{exc.code}"
            raise QmtError(f"{method} 失败 HTTP {exc.code}: {detail}", code=code, status=exc.code) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise QmtError(f"{method} 连接失败: {exc}", code="TRANSPORT") from exc
        if isinstance(payload, dict) and payload.get("success") is False:
            err = payload.get("error") or {}
            raise QmtError(
                f"{method} 失败: {err.get('code')} {err.get('message')}",
                code=str(err.get("code") or "BRIDGE_ERROR"),
            )
        return _as_result(payload)


@dataclass
class RedisRpc:
    """大 QMT Redis RPC（kit 客户端），可调用 kit 白名单里的全部只读方法。"""

    account_id: str
    redis: dict = field(default_factory=dict)
    timeout: float = 25.0

    @classmethod
    def from_env(cls, timeout: float = 25.0) -> "RedisRpc":
        account, redis_cfg = _resolve_account()
        if not account:
            raise QmtError("未找到 QMT 资金账号（QMT_ACCOUNT_ID 或 broker:config:qmt_exec）", code="NOT_CONFIGURED")
        return cls(account, redis_cfg, timeout)

    def call(self, method: str, params: dict | None = None) -> Any:
        try:
            from bigqmt_signal_trader.xtquant_compat import configure, xt_trader
        except ImportError as exc:  # pragma: no cover - 宿主未装客户端
            raise QmtError("未安装 bigqmt_signal_trader（RPC 通道需在容器内运行）", code="IMPORT_FAIL") from exc
        configure(account_id=self.account_id, redis_config=self.redis, timeout_seconds=self.timeout)
        try:
            return xt_trader.client.call(method, params or {})
        except Exception as exc:  # noqa: BLE001 - 统一包装成 QmtError
            text = str(exc)
            code = "STRATEGY_UNHEALTHY" if "STRATEGY_UNHEALTHY" in text else type(exc).__name__
            raise QmtError(f"{method} 失败: {text[:300]}", code=code) from exc


def _resolve_account() -> tuple[str, dict]:
    """账号与桥 Redis 配置：环境变量优先，其次读 trade Redis 的 broker 配置。"""
    account = _env("QMT_ACCOUNT_ID")
    redis_cfg = {
        "host": _env("QMT_BRIDGE_REDIS_HOST") or _env("REDIS_HOST") or "redis",
        "port": int(_env("QMT_BRIDGE_REDIS_PORT") or _env("REDIS_PORT") or 6379),
        "db": int(_env("QMT_BRIDGE_REDIS_DB") or DEFAULT_REDIS_DB),
        "password": _env("QMT_BRIDGE_REDIS_PASSWORD") or _env("REDIS_PASSWORD"),
    }
    if account:
        return account, redis_cfg
    try:
        import redis  # type: ignore
    except ImportError:  # pragma: no cover
        return "", redis_cfg
    try:
        client = redis.Redis(
            host=_env("REDIS_HOST") or "redis",
            port=int(_env("REDIS_PORT") or 6379),
            db=int(_env("REDIS_DB") or 2),
            password=_env("REDIS_PASSWORD") or None,
            socket_connect_timeout=3,
            socket_timeout=3,
        )
        raw = client.get(BROKER_CONFIG_KEY)
    except Exception:  # noqa: BLE001 - 配置读取失败不该阻断调用方判断
        return "", redis_cfg
    if not raw:
        return "", redis_cfg
    try:
        cfg = json.loads(raw)
    except json.JSONDecodeError:
        return "", redis_cfg
    account = str(cfg.get("account_id") or "")
    redis_cfg.update(
        {
            "host": cfg.get("redis_host") or redis_cfg["host"],
            "port": int(cfg.get("redis_port") or redis_cfg["port"]),
            "db": int(cfg.get("redis_db") or redis_cfg["db"]),
            "password": cfg.get("redis_password") or redis_cfg["password"],
        }
    )
    return account, redis_cfg


def client(transport: str, timeout: float | None = None):
    """按名称取通道：``http`` / ``rpc``。"""
    if transport == "http":
        return HttpBridge.from_env(timeout or 120.0)
    if transport == "rpc":
        return RedisRpc.from_env(timeout or 25.0)
    raise QmtError(f"未知通道: {transport}", code="BAD_TRANSPORT")
