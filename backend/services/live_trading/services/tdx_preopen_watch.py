"""盘前 TDX 终端健康提醒（每交易日 08:50 / 09:05 / 09:20）。

用户日常在开盘前重启/登录通达信（TdxW + TQ keepalive）；忘记重启时，
免费 ``get_pricevol`` 会把上一交易日日线当竞价返回（2026-12-07 事故）。
本任务只做「桥 health.tdx_connected 检查 + 管理员/QQ 提醒」，不重启终端
（TdxW 登录仍需人工；桥 launcher 也明确不做这一步）。

纪律：
- 仅交易日、仅三个提醒档；单进程每档最多一次（重启会重来，可接受）。
- 桥不可达/tdx_connected=false/未知 → 都提醒（fail-closed，宁可多提醒）。
- 投递失败只记日志，不影响任务循环；不改任何交易状态。
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

logger = logging.getLogger(__name__)

TZ = timezone(timedelta(hours=8))
#: 盘前提醒档（交易日；到点后 90s 内检查一次）。
SLOTS: tuple[tuple[int, int], ...] = ((8, 50), (9, 5), (9, 20))
CHECK_WINDOW_S = 90.0
TICK_S = 30.0


def now_cn() -> datetime:
    return datetime.now(TZ)


def slot_due(
    now: datetime,
    *,
    slots: tuple[tuple[int, int], ...] = SLOTS,
    window_s: float = CHECK_WINDOW_S,
) -> str | None:
    """当前时刻命中的提醒档（``HH:MM``），未命中返回 None。"""
    for hour, minute in slots:
        due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        delta = (now - due).total_seconds()
        if 0 <= delta < float(window_s):
            return f"{hour:02d}:{minute:02d}"
    return None


def health_verdict(payload: Any) -> str:
    """桥 health → ok / down / unknown（fail-closed：只有 True 算 ok）。"""
    if not isinstance(payload, dict):
        return "unknown"
    if payload.get("tdx_connected") is True:
        return "ok"
    if payload.get("tdx_connected") is False:
        return "down"
    return "unknown"


def is_trading_day(day) -> bool:
    """CN 交易日判定；日历不可用时退回工作日。"""
    try:
        from backend.shared.trading_calendar import is_trading_day_xcal

        verdict = is_trading_day_xcal("CN", day)
        return True if verdict is None else bool(verdict)
    except Exception:  # noqa: BLE001 - 日历不可用不阻断提醒
        return day.weekday() < 5


async def _check_bridge() -> tuple[str, dict[str, Any]]:
    from backend.services.live_trading.services.tdx_ingest.bridge_client import (
        _resolve_bridge,
    )

    url, _token = _resolve_bridge()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{url}/api/v1/health")
            resp.raise_for_status()
            payload = resp.json()
            return url, payload if isinstance(payload, dict) else {}
    except Exception as exc:  # noqa: BLE001 - 不可达按 unknown 提醒
        return url, {"tdx_connected": None, "error": f"{type(exc).__name__}: {exc}"}


async def _notify_preopen(
    *, url: str, payload: dict[str, Any], slot: str, verdict: str
) -> bool:
    """管理员站内通知（QQ 旁路自动外发 warning/error）。"""
    title = "通达信终端未连接，请在 09:26 前重启登录"
    content = (
        f"[盘前体检 {slot}] TDX 桥 {url} health.tdx_connected="
        f"{payload.get('tdx_connected')!r}（verdict={verdict}）。\n"
        "若开盘前未重启/登录通达信，09:26 竞价档会拿到上一交易日日线，"
        "并被竞价新鲜度闸拒绝（stale_auction_snapshot）。\n"
        f"error={payload.get('error') or '—'}"
    )
    try:
        from backend.shared.notification_publisher import (
            publish_notification_to_admins_async,
        )

        delivered, audience = await publish_notification_to_admins_async(
            title=title, content=content, type="health", level="warning", qq_alert=True
        )
        logger.warning(
            "[TdxPreopen] %s delivered=%s audience=%s", title, delivered, audience
        )
        return int(delivered or 0) > 0
    except Exception as exc:  # noqa: BLE001 - 提醒失败不影响任务
        logger.warning("[TdxPreopen] 站内/QQ 通知投递失败: %s", exc)
        return False


async def run_tdx_preopen_watch_task() -> None:
    """trade 常驻任务：交易日三个提醒档检查 TDX 终端连接。"""
    if str(os.getenv("TDX_PREOPEN_WATCH_ENABLED", "true")).strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        logger.info("[TdxPreopen] disabled (TDX_PREOPEN_WATCH_ENABLED=false)")
        return
    alerted: set[tuple[str, str]] = set()
    logger.info("[TdxPreopen] started, slots=%s", SLOTS)
    while True:
        try:
            current = now_cn()
            slot = slot_due(current)
            if slot and is_trading_day(current.date()):
                key = (current.date().isoformat(), slot)
                if key not in alerted:
                    url, payload = await _check_bridge()
                    verdict = health_verdict(payload)
                    logger.info(
                        "[TdxPreopen] %s verdict=%s tdx_connected=%r",
                        slot,
                        verdict,
                        payload.get("tdx_connected"),
                    )
                    if verdict != "ok":
                        await _notify_preopen(
                            url=url, payload=payload, slot=slot, verdict=verdict
                        )
                    alerted.add(key)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 监视循环必须活着
            logger.warning("[TdxPreopen] tick failed: %s", exc, exc_info=True)
        await asyncio.sleep(TICK_S)
