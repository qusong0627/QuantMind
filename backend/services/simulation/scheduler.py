"""
Simulation Scheduler - 模拟盘定时调度器
每日固定时间自动执行调仓，支持多用户多策略并行调度

每日流程：unlock_t1() → 触发推理（如无当日信号）→ run_cycle()
"""

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.trade_shared.redis_client import RedisClient
from backend.services.simulation.engine import SimulationEngine, simulation_engine
from backend.services.simulation.services.simulation_manager import (
    SimulationAccountManager,
    canonical_sim_uid,
)
from backend.shared.database_manager_v2 import get_db_manager

logger = logging.getLogger(__name__)

_SH_TZ = ZoneInfo("Asia/Shanghai")


@dataclass
class ActiveSimulationAccount:
    """激活的模拟盘账户"""
    tenant_id: str
    user_id: str
    strategy_id: str
    account_id: int


class SimulationScheduler:
    """
    模拟盘定时调度器：
    - 每日固定时间（如 9:35）自动执行调仓
    - 支持多用户、多策略并行调度
    - 仅在交易日运行
    """

    def __init__(
        self,
        engine: SimulationEngine | None = None,
        redis: RedisClient | None = None,
    ):
        self.engine = engine or simulation_engine
        self.redis = redis or RedisClient()
        self.is_running = False
        self._task: asyncio.Task | None = None

        # 调度时间配置（上海时区）
        self.schedule_time = self._parse_schedule_time()
        self.poll_interval = 60  # 每分钟检查一次

    def _parse_schedule_time(self) -> time:
        """解析调度时间配置"""
        time_str = os.getenv("SIMULATION_SCHEDULE_TIME", "09:35")
        try:
            parts = time_str.split(":")
            return time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
        except Exception:
            return time(9, 35)

    async def start(self) -> None:
        """启动调度器"""
        if self.is_running:
            logger.warning("SimulationScheduler: 已在运行中")
            return

        self.is_running = True
        self._task = asyncio.create_task(self._run_loop(), name="simulation-scheduler")
        logger.info(
            "SimulationScheduler: 已启动, 调度时间=%s",
            self.schedule_time.strftime("%H:%M"),
        )

    async def stop(self) -> None:
        """停止调度器"""
        self.is_running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("SimulationScheduler: 已停止")

    async def _run_loop(self) -> None:
        """调度循环"""
        last_executed_date: str | None = None

        while self.is_running:
            try:
                now = datetime.now(_SH_TZ)
                today = now.strftime("%Y-%m-%d")

                # 检查是否进入调度窗口（到点后 60 分钟内均可补跑）。
                # 此前用「分钟等值」判断：sleep(60)+处理耗时会让 tick 从 09:34
                # 跳到 09:36，当天整窗错过；进程重启又会因内存 last_date 丢失
                # 重复执行（2026-12-03 复核）。改为窗口 + Redis 日锁。
                deadline = (
                    datetime.combine(now.date(), self.schedule_time)
                    + timedelta(minutes=60)
                )
                in_window = (
                    now.replace(tzinfo=None) >= datetime.combine(
                        now.date(), self.schedule_time
                    )
                    and now.replace(tzinfo=None) < deadline
                )
                if self._is_trading_day(now) and in_window:
                    if await self._claim_daily_run(today, last_executed_date):
                        logger.info(
                            "SimulationScheduler: 进入调度窗口 %s, 开始执行",
                            self.schedule_time.strftime("%H:%M"),
                        )
                        await self.run_all_users()
                        last_executed_date = today

                await asyncio.sleep(self.poll_interval)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("SimulationScheduler: 调度循环异常 %s", e, exc_info=True)
                await asyncio.sleep(self.poll_interval)

    async def _claim_daily_run(self, today: str, in_memory_last: str | None) -> bool:
        """当日执行权（Redis SET NX）：重启/多实例都不会重复调仓。"""
        key = f"simulation:scheduler:executed:{today}"
        try:
            if self.redis.client:
                return bool(
                    self.redis.client.set(key, "1", ex=2 * 86400, nx=True)
                )
        except Exception as exc:
            logger.warning(
                "SimulationScheduler: 日锁获取失败，回退进程内去重: %s", exc
            )
        return in_memory_last != today

    def _is_trading_day(self, dt: datetime) -> bool:
        """检查是否为交易日（XSHG 日历；日历不可用时回退周一至周五）"""
        try:
            from backend.services.simulation.services.simulation_hosted_scheduler import (
                _is_trading_day as _calendar_is_trading_day,
            )

            return _calendar_is_trading_day(dt.date())
        except Exception as exc:
            logger.debug("SimulationScheduler: 交易日历不可用, 回退周判断: %s", exc)
            return dt.weekday() < 5

    async def run_all_users(self) -> dict[str, Any]:
        """
        遍历所有激活的模拟盘账户，执行调仓。

        每日开盘流程：
        1. 解除 T+1 锁定（available_volume = volume）
        2. 遍历账户执行调仓

        Returns:
            执行统计
        """
        start_time = datetime.now()
        stats = {
            "total": 0,
            "success": 0,
            "failed": 0,
            "skipped": 0,
            "errors": [],
        }

        try:
            # 步骤 0: 解除所有账户的 T+1 锁定
            await self._unlock_all_accounts()

            # 加载所有激活的模拟盘账户
            active_accounts = await self._load_active_accounts()
            stats["total"] = len(active_accounts)

            if not active_accounts:
                logger.info("SimulationScheduler: 无激活的模拟盘账户")
                return stats

            logger.info(
                "SimulationScheduler: 开始执行 %d 个账户的调仓",
                len(active_accounts),
            )

            # 并行执行（限制并发数）
            semaphore = asyncio.Semaphore(10)  # 最多 10 个并发

            async def run_with_limit(account: ActiveSimulationAccount) -> bool:
                async with semaphore:
                    return await self._run_single_account(account)

            results = await asyncio.gather(
                *[run_with_limit(acc) for acc in active_accounts],
                return_exceptions=True,
            )

            for _, result in enumerate(results):
                if isinstance(result, Exception):
                    stats["failed"] += 1
                    stats["errors"].append(str(result))
                elif result is True:
                    stats["success"] += 1
                else:
                    stats["skipped"] += 1

            elapsed = (datetime.now() - start_time).total_seconds()
            logger.info(
                "SimulationScheduler: 执行完成, total=%d success=%d failed=%d skipped=%d elapsed=%.2fs",
                stats["total"],
                stats["success"],
                stats["failed"],
                stats["skipped"],
                elapsed,
            )

        except Exception as e:
            logger.error("SimulationScheduler: run_all_users 失败 %s", e, exc_info=True)
            stats["errors"].append(str(e))

        return stats

    async def _load_active_accounts(self) -> list[ActiveSimulationAccount]:
        """加载所有激活的模拟盘账户"""
        accounts = []

        try:
            if self.redis.client:
                keys = list(self.redis.client.scan_iter(match="simulation:account:*", count=500))
                for key in keys:
                    try:
                        # 解析 key: simulation:account:{tenant_id}:{user_id}
                        parts = str(key).split(":")
                        if len(parts) >= 4:
                            tenant_id = parts[2]
                            user_id = parts[3]

                            # 获取账户数据，检查是否有绑定策略
                            raw = self.redis.client.get(key)
                            if raw:
                                import json
                                data = json.loads(raw)
                                # 检查是否有策略绑定
                                strategy_id = data.get("strategy_id")
                                if strategy_id:
                                    accounts.append(ActiveSimulationAccount(
                                        tenant_id=tenant_id,
                                        user_id=user_id,
                                        strategy_id=str(strategy_id),
                                        account_id=canonical_sim_uid(user_id),
                                    ))
                    except Exception as e:
                        logger.debug("SimulationScheduler: 解析账户 key 失败 %s: %s", key, e)

        except Exception as e:
            logger.error("SimulationScheduler: 加载激活账户失败 %s", e, exc_info=True)

        return accounts

    def _resolve_pool_ref(self, account: ActiveSimulationAccount) -> str | None:
        """从运行时 active_strategy 配置取全局股票池引用（P3 接线）。

        与 hosted scheduler / 手动托管同一事实源：前端「模拟盘托管」保存的
        live_trade_config.pool_id 存在 trade:active_strategy:{tenant}:{user}。
        此前 SimulationScheduler 每日调仓从不读它，导致配置的池只对托管链路
        生效、对本调度器静默失效（按全市场信号调仓）。
        """
        try:
            if not self.redis.client:
                return None
            from backend.shared.simulation_account_keys import active_strategy_key

            raw = self.redis.client.get(
                active_strategy_key(account.tenant_id, account.user_id)
            )
            if not raw:
                return None
            data = json.loads(raw)
            if not isinstance(data, dict):
                return None
            if str(data.get("strategy_id") or "").strip() != str(account.strategy_id):
                return None
            cfg = data.get("live_trade_config")
            if isinstance(cfg, str):
                cfg = json.loads(cfg)
            if not isinstance(cfg, dict):
                return None
            return str(cfg.get("pool_id") or "").strip() or None
        except Exception as e:
            logger.debug(
                "SimulationScheduler: 解析账户池配置失败 tenant=%s user=%s: %s",
                account.tenant_id,
                account.user_id,
                e,
            )
            return None

    def _active_runtime(self, account: ActiveSimulationAccount) -> str:
        """激活策略的运行时装填（``minibt`` / ``sandbox``）；读不到按 sandbox。"""
        try:
            if not self.redis.client:
                return "sandbox"
            from backend.shared.simulation_account_keys import active_strategy_key

            raw = self.redis.client.get(
                active_strategy_key(account.tenant_id, account.user_id)
            )
            if not raw:
                return "sandbox"
            data = json.loads(raw)
            if not isinstance(data, dict):
                return "sandbox"
            active_id = str(
                data.get("runtime_strategy_id") or data.get("strategy_id") or ""
            ).strip()
            if active_id != str(account.strategy_id):
                return "sandbox"
            return str(data.get("runtime") or "sandbox").strip().lower()
        except Exception as exc:  # noqa: BLE001 - 状态读失败不得阻断调度，按旧行为
            logger.debug("SimulationScheduler: 读取运行时类型失败: %s", exc)
            return "sandbox"

    async def _run_single_account(self, account: ActiveSimulationAccount) -> bool:
        """执行单个账户的调仓"""
        try:
            # minibt 策略由自身信号驱动，托管调度在买入窗口触发；
            # 09:35 的模型信号周期必须显式跳过，避免同一账户被两套信号双重驱动。
            if self._active_runtime(account) == "minibt":
                logger.info(
                    "SimulationScheduler: 跳过 minibt 账户（由托管调度在买入窗口触发）"
                    " tenant=%s user=%s strategy=%s",
                    account.tenant_id,
                    account.user_id,
                    account.strategy_id,
                )
                return False
            # 市场提示取自激活策略配置（parameters.market；港股信号为裸数字需显式指明）
            market_hint: str | None = None
            try:
                if self.redis.client:
                    raw = self.redis.client.hget(
                        "quantmind:active_strategies", account.strategy_id
                    )
                    if raw:
                        cfg = json.loads(raw)
                        market_hint = str(
                            cfg.get("market")
                            or (cfg.get("parameters") or {}).get("market")
                            or ""
                        ).strip() or None
            except Exception:
                market_hint = None
            report = await self.engine.run_cycle(
                tenant_id=account.tenant_id,
                user_id=account.user_id,
                strategy_id=account.strategy_id,
                market=market_hint,
                pool_id=self._resolve_pool_ref(account),
            )
            return report.error is None
        except Exception as e:
            logger.error(
                "SimulationScheduler: 账户执行失败 tenant=%s user=%s error=%s",
                account.tenant_id,
                account.user_id,
                e,
            )
            return False

    async def _unlock_all_accounts(self) -> None:
        """解除所有模拟账户的 T+1 锁定：把 available_volume 补齐为 volume。"""
        manager = SimulationAccountManager(self.redis)
        try:
            if not self.redis.client:
                return
            keys = list(self.redis.client.scan_iter(match="simulation:account:*", count=500))
            unlocked_count = 0
            for key in keys:
                try:
                    parts = str(key).split(":")
                    if len(parts) >= 4:
                        tenant_id = parts[2]
                        user_id_str = parts[3]
                        if user_id_str.isdigit():
                            result = await manager.sync_t1_from_ledger(
                                user_id=int(user_id_str),
                                tenant_id=tenant_id,
                            )
                            if result.get("success") and result.get("unlocked", 0) > 0:
                                unlocked_count += 1
                except Exception as e:
                    logger.debug("SimulationScheduler: unlock_t1 失败 key=%s: %s", key, e)
            if unlocked_count > 0:
                logger.info("SimulationScheduler: T+1 解锁完成, %d 个账户有新解锁持仓", unlocked_count)
        except Exception as e:
            logger.error("SimulationScheduler: T+1 批量解锁失败 %s", e, exc_info=True)


simulation_scheduler = SimulationScheduler()
