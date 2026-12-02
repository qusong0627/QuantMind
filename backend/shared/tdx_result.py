"""通达信桥 JSON-RPC 响应解包（纯函数，无 I/O，供行情任务与单测共用）。

``tdx_pusher.tdx_call`` 返回的是桥响应里的**内层** ``result``
（形如 ``{"ErrorId": 0, "Value": ...}``）；但部分调用方仍拿到
``{"result": {"Value": ...}}`` 的旧形态。``value_of`` 同时兼容两层，
避免出现「再取一次 result 恒空 → 任务空转」的隐性故障
（2026-12-02 全市场快照循环 universe=0 的根因）。
"""

from __future__ import annotations


def value_of(res: object):
    """取 ``Value`` 字段：支持内层 ``{"Value": ...}`` 与旧的外层 ``{"result": {...}}``。"""
    if not isinstance(res, dict):
        return None
    if "Value" in res:
        return res.get("Value")
    inner = res.get("result")
    if isinstance(inner, dict):
        return inner.get("Value")
    return None


__all__ = ["value_of"]
