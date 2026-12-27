from __future__ import annotations

import asyncio
import logging
import os

from .smart_decision_service import smart_decision_service

logger = logging.getLogger(__name__)


def auto_worker_enabled() -> bool:
    return os.getenv("SMART_DECISION_AUTO_ENABLED", "true").lower() in {"1", "true", "yes", "on"}


def auto_worker_interval_seconds() -> float:
    try:
        return max(5.0, float(os.getenv("SMART_DECISION_AUTO_INTERVAL_SECONDS", "30")))
    except Exception:  # noqa: BLE001
        return 30.0


async def run_smart_decision_auto_worker(interval_seconds: float | None = None) -> None:
    """决策中心自动执行后台常驻任务。

    与页面无关：开启自动执行后，即使不打开决策中心，后台也会按周期评估
    （市场环境 → 预案 → 闸门）并在交易窗口内满足 EXECUTE 时提交模拟执行。
    """
    interval = interval_seconds or auto_worker_interval_seconds()
    logger.info("smart decision auto worker started, interval=%ss", interval)
    try:
        while True:
            try:
                actions = await smart_decision_service.auto_tick()
                for action in actions:
                    if action.get("action") not in {"noop", "outside_window", "already_submitted"}:
                        logger.info(
                            "smart decision auto tick: user=%s action=%s decision=%s headline=%s",
                            action.get("user_id"),
                            action.get("action"),
                            action.get("decision"),
                            action.get("headline") or action.get("error"),
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("smart decision auto worker loop failed: %s", exc, exc_info=True)
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.info("smart decision auto worker cancelled")
        raise
