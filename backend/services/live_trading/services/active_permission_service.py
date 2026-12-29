"""运行中模拟盘可交易权限的刷新（唯一入口）。

`trading_permission` 在启动时由预检结果写入 ``trade:active_strategy:*`` 快照。
默认模型推理批次的可执行窗口（data_trade_date → prediction_trade_date 起
N 个交易日）会随时间开启或过期，但快照不会自己更新：

* 前一天启动的模拟盘会整日停在 ``observe_only``（只跑链路、不下单）白跑；
* 窗口已过期的会话会沿用启动时的 ``trade_enabled`` 继续下单。

本模块按最新窗口重新评估并就地回写快照，状态接口、托管调度器、沙箱信号消费者
统一走这里，保证三处读到的权限是同一份、且随时间推进。

REAL 模式不在此处自动改权限：实盘启动已被预检拦截，运行中不允许自动改写
真实交易权限。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from backend.shared.simulation_account_keys import (
    active_strategy_key,
    active_strategy_lookup_keys,
)

logger = logging.getLogger(__name__)

_REFRESH_GATE_PREFIX = "qm:sim:permission_refresh:"
DEFAULT_REFRESH_INTERVAL_SEC = 60
_REFRESHABLE_MODES = {"SIMULATION", "SHADOW"}
_VALID_PERMISSIONS = {"trade_enabled", "observe_only"}


def _raw_client(redis_client: Any) -> Any:
    """兼容 trade 服务的 RedisClient 包装与原生 redis 客户端。"""
    if redis_client is None:
        return None
    return getattr(redis_client, "client", None) or redis_client


def _decode_payload(raw: Any) -> dict | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    try:
        payload = json.loads(raw)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _read_active_payload(
    client: Any,
    *,
    tenant_id: str,
    user_id: str,
    active_key: str | None = None,
) -> tuple[str | None, dict | None]:
    candidates: list[str] = []
    if active_key:
        candidates.append(active_key)
    candidates.append(active_strategy_key(tenant_id, user_id))
    candidates.extend(active_strategy_lookup_keys(tenant_id, user_id))

    seen: set[str] = set()
    for key in candidates:
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            payload = _decode_payload(client.get(key))
        except Exception:
            continue
        if payload is not None:
            return key, payload
    return None, None


def _acquire_gate(client: Any, gate_key: str, ttl_sec: int) -> bool:
    """节流：同一用户 min_interval 内只评估一次，避免每次 5s 轮询打推理库。"""
    ttl = max(5, int(ttl_sec))
    try:
        return bool(client.set(gate_key, "1", ex=ttl, nx=True))
    except TypeError:
        # 测试替身/老客户端不支持 nx 关键字参数：退化为存在性检查
        try:
            if client.get(gate_key):
                return False
            client.set(gate_key, "1")
            return True
        except Exception:
            return True
    except Exception:
        # Redis 异常不阻断权限刷新
        return True


def apply_permission(
    payload: dict,
    permission: str,
    readiness: dict | None,
) -> dict:
    """把最新权限/就绪状态合并进 active_strategy 快照（其它字段原样保留）。"""
    updated = dict(payload)
    updated["trading_permission"] = permission
    if isinstance(readiness, dict):
        updated["signal_readiness"] = readiness
    auto_trade = permission == "trade_enabled"
    for field in ("execution_config", "live_trade_config"):
        cfg = updated.get(field)
        if isinstance(cfg, dict):
            updated[field] = {
                **cfg,
                "trading_permission": permission,
                "auto_trade_enabled": auto_trade,
            }
    return updated


async def _evaluate_permission(
    db: Any,
    *,
    client: Any,
    tenant_id: str,
    user_id: str,
    model_id: str | None = None,
) -> dict | None:
    try:
        from backend.services.live_trading.services.signal_readiness_service import (
            signal_readiness_service,
        )

        if db is not None:
            return await signal_readiness_service.evaluate(
                db,
                redis_client=client,
                tenant_id=tenant_id,
                user_id=user_id,
                mode="SIMULATION",
                model_id=model_id,
            )

        from backend.shared.database_manager_v2 import get_session

        async with get_session() as session:
            return await signal_readiness_service.evaluate(
                session,
                redis_client=client,
                tenant_id=tenant_id,
                user_id=user_id,
                mode="SIMULATION",
                model_id=model_id,
            )
    except Exception as exc:
        logger.warning(
            "刷新模拟盘信号就绪状态失败 tenant=%s user=%s: %s", tenant_id, user_id, exc
        )
        if db is not None:
            try:
                await db.rollback()
            except Exception:
                pass
        return None


def _write_back(
    client: Any,
    *,
    key: str,
    tenant_id: str,
    user_id: str,
    expected_payload: dict,
    updated: dict,
) -> dict:
    """回写快照；若期间发生启动/重启（run_id 变化）则以新快照为准，不覆盖。"""
    try:
        fresh = _decode_payload(client.get(key))
    except Exception:
        fresh = None
    if isinstance(fresh, dict) and str(fresh.get("run_id") or "") != str(
        expected_payload.get("run_id") or ""
    ):
        logger.info(
            "模拟盘权限回写跳过：快照已被新的运行实例替换 tenant=%s user=%s run_id=%s",
            tenant_id,
            user_id,
            fresh.get("run_id"),
        )
        return fresh

    encoded = json.dumps(updated, ensure_ascii=False, default=str)
    try:
        client.set(key, encoded)
        canonical = active_strategy_key(tenant_id, user_id)
        if canonical != key and str(key).startswith("trade:active_strategy:"):
            client.set(canonical, encoded)
    except Exception as exc:
        logger.warning(
            "回写模拟盘交易权限失败 tenant=%s user=%s: %s", tenant_id, user_id, exc
        )
    return updated


async def refresh_active_permission(
    *,
    redis_client: Any,
    tenant_id: str,
    user_id: str,
    active_key: str | None = None,
    min_interval_sec: int = DEFAULT_REFRESH_INTERVAL_SEC,
    db: Any | None = None,
) -> dict | None:
    """按最新可执行窗口重算并回写运行中模拟盘的 trading_permission。

    返回刷新后的 active_strategy 载荷（无运行态/不可刷新时为 None）。
    调用方应使用返回值，而不是刷新前读到的旧快照。
    """
    client = _raw_client(redis_client)
    if client is None:
        return None

    tenant = (tenant_id or "").strip() or "default"
    uid = str(user_id or "").strip()
    if not uid:
        return None

    key, payload = _read_active_payload(
        client, tenant_id=tenant, user_id=uid, active_key=active_key
    )
    if not payload or not key:
        return None

    mode = str(payload.get("mode") or "SIMULATION").strip().upper()
    if mode not in _REFRESHABLE_MODES:
        return payload

    task_part = str(payload.get("task_id") or "legacy")
    gate_key = f"{_REFRESH_GATE_PREFIX}{tenant}:{uid}:{task_part}"
    if not _acquire_gate(client, gate_key, min_interval_sec):
        return payload

    readiness = await _evaluate_permission(
        db,
        client=client,
        tenant_id=tenant,
        user_id=uid,
        model_id=str(payload.get("model_id") or "").strip() or None,
    )
    if not isinstance(readiness, dict):
        return payload

    permission = str(readiness.get("trading_permission") or "").strip().lower()
    if permission not in _VALID_PERMISSIONS:
        return payload

    current = str(payload.get("trading_permission") or "").strip().lower()
    updated = apply_permission(payload, permission, readiness)
    if current == permission and payload.get("signal_readiness") == readiness:
        return updated

    result = _write_back(
        client,
        key=key,
        tenant_id=tenant,
        user_id=uid,
        expected_payload=payload,
        updated=updated,
    )
    if current != permission:
        logger.info(
            "模拟盘交易权限刷新 tenant=%s user=%s strategy=%s %s -> %s (%s)",
            tenant,
            uid,
            payload.get("strategy_id"),
            current or "-",
            permission,
            str(readiness.get("status") or ""),
        )
    return result
