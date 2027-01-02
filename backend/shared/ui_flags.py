"""全局 UI 功能开关（Redis db 0 持久化）。

当前包含：
  - multi_market_enabled：前端顶栏多市场切换（A股/港股/美股/区块链/期货/自定义）总开关。
    默认开启（true）；关闭后前端隐藏多市场切换胶囊并锁定回 A股（CN）。
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

_UI_FLAGS_KEY = "quantmind:ui_flags:config"
DEFAULT_UI_FLAGS: dict[str, Any] = {
    "multi_market_enabled": True,
}


def _redis():
    from backend.shared.redis_sentinel_client import get_redis_sentinel_client

    return get_redis_sentinel_client()


def get_ui_flags() -> dict[str, Any]:
    """读取全部 UI 功能开关，Redis 异常时安全回退默认值。"""
    flags = dict(DEFAULT_UI_FLAGS)
    try:
        raw = _redis().get(_UI_FLAGS_KEY)
        if raw:
            text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            parsed = json.loads(text)
            if isinstance(parsed, dict) and "multi_market_enabled" in parsed:
                flags["multi_market_enabled"] = bool(parsed["multi_market_enabled"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 UI 功能开关失败，回退默认值: %s", exc)
    return flags


def save_ui_flags(updates: dict[str, Any]) -> dict[str, Any]:
    """合并更新并持久化 UI 功能开关到 Redis db 0。"""
    flags = get_ui_flags()
    if "multi_market_enabled" in updates:
        flags["multi_market_enabled"] = bool(updates["multi_market_enabled"])
    _redis().set(_UI_FLAGS_KEY, json.dumps(flags, ensure_ascii=False))
    return flags
