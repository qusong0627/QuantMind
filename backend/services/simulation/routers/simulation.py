from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status, File, UploadFile
from pydantic import BaseModel

from backend.services.trade_shared.deps import AuthContext, get_auth_context, get_db, get_redis
from backend.services.trade_shared.redis_client import RedisClient
from backend.services.simulation.services.fund_snapshot_service import (
    SimulationFundSnapshotService,
)
from backend.services.simulation.services.simulation_manager import (
    SimulationAccountManager,
    require_sim_user_id,
)
from backend.services.simulation.services.ocr_service import SimulationOCRService
from backend.services.trade_shared.trade_config import settings
from backend.shared.database_manager_v2 import get_db_manager
from backend.shared.stock_utils import StockCodeUtil
import asyncio
import logging
import httpx
from sqlalchemy import text

logger = logging.getLogger(__name__)

router = APIRouter()


def _require_user_id(raw_user_id: str, tenant_id: str = "default") -> int:
    """兼容别名，统一走 require_sim_user_id（OSS admin 归 10000001）。"""
    return require_sim_user_id(raw_user_id, tenant_id=tenant_id)

def _to_quantdb_suffix(symbol: str) -> str:
    """prefix(SH600036) → suffix(600036.SH)；返回空即无法归一化，原样返回。"""
    suffix = StockCodeUtil.to_suffix(str(symbol or ""))
    return suffix or str(symbol or "")


async def _enrich_positions_with_prev_close(
    positions: dict | None,
) -> None:
    """给模拟持仓逐只补 `prev_close`（原地写入，失败静默跳过）。

    背景：持仓 payload 只写 `price/market_value/cost`，前端当日收益
    `(现价-昨收)*股数` 的昨收此前 100% 依赖 WS `pre_close` 推送；WS 断流、
    快照超 300s 被丢弃或新订阅无差分不推送时，明细全 `--`。
    此处用本地 QuantDB 日线（与撮合/EOD 同源）在 `/account` 单点补齐，昨收取
    「最新交易日收盘价」（当日日线已同步时取当日 pre_close），前端
    `pos.prev_close/pre_close/close_price` 兜底即生效；WS 仍可覆盖为更新值。
    `remark` 只改现价不删键，补的键可保留。
    """
    if not isinstance(positions, dict) or not positions:
        return
    try:
        wanted: list[str] = []
        for _key, _pos in positions.items():
            if not isinstance(_pos, dict):
                continue
            try:
                _has = float(
                    _pos.get("prev_close")
                    or _pos.get("pre_close")
                    or _pos.get("close_price")
                    or 0
                )
            except (TypeError, ValueError):
                _has = 0.0
            if _has > 0:
                continue
            _sym = str(_pos.get("symbol") or str(_key).split("::")[0] or "").strip()
            if _sym:
                wanted.append(_sym)
        wanted = sorted(set(wanted))
        if not wanted:
            return

        def _load() -> dict[str, float]:
            from backend.services.simulation.services.local_market_data import (
                get_local_market_data,
            )

            md = get_local_market_data()
            latest = md.latest_trade_date()
            if latest is None:
                return {}
            bars = md.load_date(latest, symbols=wanted)
            if not bars:
                return {}
            # 昨收口径：最新交易日早于今天时，它的收盘价才是「今天」的昨收；
            # 最新交易日就是今天（盘后当日日线已同步）时，昨收取当日 pre_close。
            # 历史 BUG：一律取 DailyBar.pre_close（= 上一交易日收盘），昨收整体
            # 差一个交易日，当日收益变成「两天涨跌合计」。
            use_close = latest < date.today()
            values: dict[str, float] = {}
            for _sym, _bar in bars.items():
                try:
                    _value = float(
                        getattr(_bar, "close" if use_close else "pre_close", 0) or 0
                    )
                except (TypeError, ValueError):
                    continue
                if _value <= 0:
                    continue
                try:
                    values[StockCodeUtil.to_suffix(str(_sym)).upper()] = _value
                except Exception:
                    continue
            return values

        by_suffix = await asyncio.to_thread(_load)
        if not by_suffix:
            return
        for _key, _pos in positions.items():
            if not isinstance(_pos, dict):
                continue
            try:
                _has = float(
                    _pos.get("prev_close")
                    or _pos.get("pre_close")
                    or _pos.get("close_price")
                    or 0
                )
            except (TypeError, ValueError):
                _has = 0.0
            if _has > 0:
                continue
            _sym = str(_pos.get("symbol") or str(_key).split("::")[0] or "").strip()
            if not _sym:
                continue
            try:
                _lookup = StockCodeUtil.to_suffix(_sym).upper() or _sym.upper()
            except Exception:
                _lookup = _sym.upper()
            _pre = by_suffix.get(_lookup) or 0.0
            if _pre > 0:
                _pos["prev_close"] = round(_pre, 4)
                _pos.setdefault("pre_close", round(_pre, 4))
                _pos.setdefault("close_price", round(_pre, 4))
    except Exception as exc:
        logger.warning("Enrich sim prev_close failed: %s", exc)


async def _get_latest_close_from_quantdb(symbol: str) -> float:
    """从 QuantDB 未复权 K 线(daily_unadjusted)最新交易日读取收盘价。"""
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        hub = QuantDBDataHub.get_instance()
        if not hub.available:
            return 0.0
        end = date.today()
        start = end - timedelta(days=90)
        df = hub.fetch_daily_kline(
            _to_quantdb_suffix(symbol), start, end, adjust="none"
        )
        if df is None or df.empty or "close" not in df.columns:
            return 0.0
        df = df.dropna(subset=["close"])
        if df.empty:
            return 0.0
        return float(df["close"].iloc[-1])
    except Exception as exc:
        logger.error("Failed to fetch quantdb price for %s: %s", symbol, exc)

    return 0.0


async def _get_latest_price(symbol: str) -> float:
    """
    获取股票最新价格逻辑：
    1. 优先尝试行情服务实时数据
    2. 如果失败或数据为0，查询数据库 stock_daily_latest 获取最后一天收盘价
    """
    market_url = settings.MARKET_DATA_SERVICE_URL.rstrip("/")
    price = 0.0

    # Level 1: 实时行情
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{market_url}/api/v1/quotes/{symbol}")
            if resp.status_code == 200:
                q_data = resp.json()
                price = float(q_data.get("current_price") or q_data.get("last_price") or 0)
    except Exception as e:
        logger.warning(f"Failed to fetch real-time price for {symbol}: {e}")

    # Level 2: QuantDB 未复权 K 线兜底
    if price <= 0:
        price = await _get_latest_close_from_quantdb(symbol)
        if price > 0:
            logger.info(f"Fallback to QuantDB close for {symbol}: {price}")

    return price


async def _resolve_symbol_by_name(name: str) -> str | None:
    """
    通过股票名称反查标准 Prefix 代码
    """
    if not name:
        return None

    try:
        db_manager = get_db_manager()
        # 清理名称中的特殊字符，如 *ST
        clean_name = name.replace("*", "").strip()
        query = text("""
            SELECT symbol FROM stock_daily_latest
            WHERE stock_name LIKE :name
            ORDER BY trade_date DESC LIMIT 1
        """)

        async with db_manager.get_master_session() as session:
            # 先试完全匹配
            result = await session.execute(query, {"name": f"%{clean_name}%"})
            row = result.fetchone()
            if row:
                return row[0]
    except Exception as e:
        logger.error(f"Failed to resolve symbol for name {name}: {e}")

    return None


async def _resolve_user_api_key(user_id: str) -> str | None:
    """从 user_profiles 读取用户级 API Key，兼容常见 user_id 形态。"""
    uid = str(user_id or "").strip()
    if not uid:
        return None

    candidates = [uid]
    if uid.isdigit():
        candidates.extend([uid.zfill(8), str(int(uid))])

    try:
        db_manager = get_db_manager()
        query = text("SELECT api_key FROM user_profiles WHERE user_id = :uid LIMIT 1")
        async with db_manager.get_master_session() as session:
            for cand in candidates:
                row = await session.execute(query, {"uid": cand})
                found = row.fetchone()
                if found and found[0]:
                    key = str(found[0]).strip()
                    if key:
                        return key
    except Exception as e:
        logger.warning(f"Failed to resolve user API key for OCR, user_id={uid}: {e}")

    return None


DEFAULT_INITIAL_CASH = 1_000_000.0
SIM_AMOUNT_STEP = 100_000
COOLDOWN_DAYS = 30


class AccountResetRequest(BaseModel):
    initial_cash: float | None = None
    market: str | None = None  # 模拟账户市场维度（CN/HK/US/FUTURES/CRYPTO），缺省 CN


class HoldingItem(BaseModel):
    symbol: str
    quantity: float
    name: str | None = None
    current_price: float | None = None


class SyncHoldingsRequest(BaseModel):
    holdings: list[HoldingItem]
    available_cash: float | None = None


# SimulationSettingsRequest removed as it is deprecated.


class SimulationSettingsResponse(BaseModel):
    initial_cash: float
    last_modified_at: str | None = None
    next_allowed_modified_at: str | None = None
    can_modify: bool
    cooldown_days: int
    amount_step: int


class SimulationFundSnapshotResponse(BaseModel):
    snapshot_date: date
    total_asset: Decimal
    available_balance: Decimal
    frozen_balance: Decimal
    market_value: Decimal
    initial_capital: Decimal
    total_pnl: Decimal
    today_pnl: Decimal
    source: str


@router.get("/settings")
async def get_simulation_settings(
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
):
    manager = SimulationAccountManager(redis)
    uid = _require_user_id(auth.user_id, auth.tenant_id)
    data = await manager.get_settings(
        user_id=uid,
        tenant_id=auth.tenant_id,
        default_initial_cash=DEFAULT_INITIAL_CASH,
        cooldown_days=COOLDOWN_DAYS,
    )
    return {
        "success": True,
        "data": {
            "initial_cash": data.get("initial_cash", DEFAULT_INITIAL_CASH),
            "can_modify": False, # Modification deprecated
            "amount_step": SIM_AMOUNT_STEP,
            "cooldown_days": COOLDOWN_DAYS
        }
    }


async def _capture_simulation_snapshot(redis: RedisClient) -> None:
    try:
        await SimulationFundSnapshotService.capture_all(redis)
    except Exception as exc:
        # 快照失败不应影响主流程；只记录日志，避免配置/重置接口被历史数据采集问题阻断。
        import logging

        logging.getLogger(__name__).warning(
            "Failed to capture simulation fund snapshot: %s",
            exc,
            exc_info=True,
        )


# update_simulation_settings (PUT /settings) removed as it is deprecated.


class LiquidatePositionsRequest(BaseModel):
    market: str = "CN"
    stop_running_strategy: bool = True
    cancel_open_orders: bool = True
    force_immediate: bool = False
    idempotency_key: str | None = None


async def _stop_simulation_runtime_and_clear_locks(
    auth: AuthContext,
    uid: int,
    redis: RedisClient,
    db,
) -> bool:
    """停止用户当前模拟盘运行态（沙箱 + active_strategy + portfolio）并清理托管幂等锁。"""
    stopped_any = False
    _raw_sub = str(auth.user_id or "").strip()
    _runtime_user = _raw_sub.zfill(8) if _raw_sub.isdigit() else _raw_sub
    _runtime_tenant = str(auth.tenant_id or "default").strip() or "default"
    try:
        if redis.client:
            redis.delete_pattern(f"sim_trade:list:{auth.tenant_id}:{uid}:*")
            redis.delete_pattern(f"sim_trade:stats:{auth.tenant_id}:{uid}:*")
            redis.delete_pattern(f"sim_trade:list:{auth.tenant_id}:{auth.user_id}:*")
            redis.delete_pattern(f"sim_trade:stats:{auth.tenant_id}:{auth.user_id}:*")
            redis.delete_pattern(f"order:list:user:{uid}:*")
            # 清掉托管调度的幂等锁与 bootstrap 锁，保证切新策略后同日即可触发交易
            for pat in (
                f"qm:hosted:simulation:{auth.tenant_id}:{uid}:*",
                f"qm:hosted:simulation:{auth.tenant_id}:{auth.user_id}:*",
                f"qm:hosted:simulation:{_runtime_tenant}:{_runtime_user}:*",
                f"qm:hosted:simulation:bootstrap:{auth.tenant_id}:{uid}:*",
                f"qm:hosted:simulation:bootstrap:{auth.tenant_id}:{auth.user_id}:*",
                f"qm:hosted:simulation:bootstrap:{_runtime_tenant}:{_runtime_user}:*",
            ):
                try:
                    redis.delete_pattern(pat)
                except Exception:
                    pass
            try:
                from backend.services.trade.sandbox.manager import sandbox_manager

                _sids: set[str] = set()
                for key in (
                    f"trade:active_strategy:{_runtime_tenant}:{_runtime_user}",
                    f"trade:active_strategy:{_runtime_tenant}:{_runtime_user.zfill(8)}",
                    f"trade:active_strategy:{auth.tenant_id}:{_raw_sub}",
                    f"trade:active_strategy:{auth.tenant_id}:{_raw_sub.zfill(8)}",
                    f"trade:active_strategy:default:{_raw_sub}",
                    f"trade:active_strategy:default:{_raw_sub.zfill(8)}",
                ):
                    try:
                        raw = redis.client.get(key)
                        if raw:
                            import json as _json

                            d = _json.loads(raw)
                            sid = str(
                                d.get("strategy_id") or d.get("strategy_name") or ""
                            ).strip()
                            if sid:
                                _sids.add(sid)
                    except Exception:
                        pass
                for sid in _sids:
                    try:
                        sandbox_manager.stop_strategy(_runtime_tenant, _runtime_user, sid)
                        stopped_any = True
                    except Exception:
                        pass
                for t_uid in {
                    (_runtime_tenant, _runtime_user),
                    (auth.tenant_id, _raw_sub),
                    ("default", _raw_sub),
                }:
                    try:
                        sandbox_manager.stop_user_strategies(t_uid[0], t_uid[1])
                    except Exception:
                        pass
            except Exception as _e:
                logger.warning(
                    f"Simulation sandbox stop failed for {_runtime_tenant}:{_runtime_user}: {_e}"
                )
            for key in {
                f"trade:active_strategy:{_runtime_tenant}:{_runtime_user}",
                f"trade:active_strategy:{_runtime_tenant}:{_runtime_user.zfill(8)}",
                f"trade:active_strategy:{auth.tenant_id}:{_raw_sub}",
                f"trade:active_strategy:{auth.tenant_id}:{_raw_sub.zfill(8)}",
                f"trade:active_strategy:default:{_raw_sub}",
                f"trade:active_strategy:default:{_raw_sub.zfill(8)}",
                f"trade:active_strategy:{auth.tenant_id}:{uid}",
                f"trade:active_strategy:{auth.tenant_id}:{str(uid).zfill(8)}",
            }:
                try:
                    if redis.client.delete(key):
                        stopped_any = True
                except Exception:
                    pass
    except Exception:
        pass

    try:
        from sqlalchemy import desc as _desc
        from sqlalchemy import select as _select
        from backend.services.trade_shared.portfolio.models import Portfolio as _Portfolio

        for _pu in {_runtime_user, _raw_sub}:
            try:
                _stmt = (
                    _select(_Portfolio)
                    .where(
                        _Portfolio.tenant_id == _runtime_tenant,
                        _Portfolio.user_id == _pu,
                        _Portfolio.run_status == "running",
                        _Portfolio.is_deleted.is_(False),
                    )
                    .order_by(_desc(_Portfolio.updated_at))
                    .limit(1)
                )
                _res = await db.execute(_stmt)
                _pf = _res.scalars().first()
                if _pf is not None:
                    _pf.run_status = "stopped"
                    await db.commit()
                    stopped_any = True
            except Exception:
                try:
                    await db.rollback()
                except Exception:
                    pass
    except Exception as _e:
        logger.warning(
            f"Simulation portfolio stop failed for {_runtime_tenant}:{_runtime_user}: {_e}"
        )

    return stopped_any


@router.post("/reset")
async def reset_simulation_account(
    request: AccountResetRequest,
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db=Depends(get_db),
):
    """
    Reset simulation account with initial cash.
    重置即视为全新起点：必须同步停止当前运行任务（沙箱+active_strategy+portfolio），
    否则会出现“资金已清零但控制台仍显示运行中”。
    """
    manager = SimulationAccountManager(redis)
    uid = _require_user_id(auth.user_id, auth.tenant_id)
    if request.initial_cash is None:
        settings = await manager.get_settings(
            user_id=uid,
            tenant_id=auth.tenant_id,
            default_initial_cash=DEFAULT_INITIAL_CASH,
            cooldown_days=COOLDOWN_DAYS,
        )
        initial_cash = float(settings.get("initial_cash", DEFAULT_INITIAL_CASH))
    else:
        initial_cash = float(request.initial_cash)
    if initial_cash < SIM_AMOUNT_STEP or int(initial_cash) % SIM_AMOUNT_STEP != 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"初始金额必须为{int(SIM_AMOUNT_STEP / 10000)}万元的整数倍",
        )

    market = str(request.market or "CN").upper()
    # 清空数据库中的历史交易/订单/快照，避免重置后前端仍拉到旧数据。
    # user_id 有 int 与原始 sub 两种口径（历史 varchar 兼容），一并清理。
    # 新台账（accounts/lots/ledger/daily/fills/orders_v2）同步清空，否则 PG 新旧两套
    # 台账分叉，对账与重建读到孤儿数据。
    _NEW_LEDGER_TABLES = (
        "simulation_accounts",
        "simulation_position_lots",
        "simulation_cash_ledger",
        "simulation_account_daily",
        "simulation_position_daily",
        "simulation_fills",
        "simulation_orders",
    )
    try:
        from sqlalchemy import text as _text
        from backend.shared.database_manager_v2 import get_session as _get_session
        uid_str_variants = {str(uid), str(auth.user_id)}
        async with _get_session() as _session:
            await SimulationFundSnapshotService.clear_user_daily(
                _session, auth.tenant_id, uid_str_variants
            )
            await _session.execute(_text("DELETE FROM sim_trades WHERE tenant_id=:tid AND user_id=:uid"), {"tid": auth.tenant_id, "uid": uid})
            await _session.execute(_text("DELETE FROM sim_orders WHERE tenant_id=:tid AND user_id=:uid"), {"tid": auth.tenant_id, "uid": uid})
            for uv in uid_str_variants:
                await _session.execute(_text("DELETE FROM sim_trades WHERE tenant_id=:tid AND cast(user_id as varchar)=:uid_str"), {"tid": auth.tenant_id, "uid_str": uv})
                await _session.execute(_text("DELETE FROM sim_orders WHERE tenant_id=:tid AND cast(user_id as varchar)=:uid_str"), {"tid": auth.tenant_id, "uid_str": uv})
                for _table in _NEW_LEDGER_TABLES:
                    try:
                        # SAVEPOINT 隔离：表不存在（如旧库）只回滚本条，不影响已删数据
                        async with _session.begin_nested():
                            await _session.execute(
                                _text(f"DELETE FROM {_table} WHERE tenant_id=:tid AND user_id=:uid2"),
                                {"tid": auth.tenant_id, "uid2": uv},
                            )
                    except Exception:
                        continue
            await _session.commit()
    except Exception as _e:
        logger.warning(f"Reset DB cleanup failed for {auth.tenant_id}:{uid}: {_e}")
        raise HTTPException(503, "清理模拟盘历史失败，请重试") from _e

    # 当显式传入 initial_cash 时，同步更新 settings，保证后续 initial_equity 口径一致。
    if request.initial_cash is not None:
        await manager.set_initial_cash(uid, initial_cash, tenant_id=auth.tenant_id)

    # 清空 Redis 缓存并停止当前模拟运行态（沙箱+active_strategy+portfolio+托管锁）
    await _stop_simulation_runtime_and_clear_locks(auth, uid, redis, db)

    account = await manager.init_account(
        uid, initial_cash, tenant_id=auth.tenant_id, market=market
    )
    await _capture_simulation_snapshot(redis)
    return {
        "success": True,
        "message": "Simulation account reset",
        "data": account,
        "market": market,
    }


@router.post("/positions/liquidate")
async def liquidate_simulation_positions(
    request: LiquidatePositionsRequest,
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db=Depends(get_db),
):
    """
    模拟盘一键清仓（保留历史收益曲线、成交记录与当前总资金，仅将持仓卖出变现）。
    适用于清仓后直接以当前资金无缝切换并运行新策略。
    """
    from uuid import uuid4
    from backend.services.simulation.models.order import (
        OrderSide,
        OrderStatus,
        OrderType,
        TradingMode,
    )
    from backend.services.simulation.schemas.order import SimOrderCreate
    from backend.services.simulation.services.execution_engine import (
        MarketSnapshot,
        SimulationExecutionEngine,
    )
    from backend.services.simulation.services.order_service import SimOrderService

    manager = SimulationAccountManager(redis)
    uid = _require_user_id(auth.user_id, auth.tenant_id)
    market = str(request.market or "CN").upper()
    batch_id = f"liq_{uuid4().hex[:12]}"

    # 防重复点击短时幂等锁（30s）
    idem_key = (request.idempotency_key or "").strip()
    if idem_key and redis.client:
        redis_idem = f"sim:liquidate:idem:{auth.tenant_id}:{uid}:{idem_key}"
        acquired = redis.client.set(redis_idem, batch_id, nx=True, ex=30)
        if not acquired:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="清仓请求正在处理中，请勿重复提交",
            )

    order_service = SimOrderService(db)
    engine = SimulationExecutionEngine(db, manager)

    cancelled_orders = 0
    strategy_stopped = False
    items: list[dict] = []
    filled_count = 0
    queued_count = 0
    skipped_count = 0
    failed_count = 0

    try:
        async with SimulationAccountManager.locked_execution(uid, auth.tenant_id):
            if request.stop_running_strategy:
                strategy_stopped = await _stop_simulation_runtime_and_clear_locks(
                    auth, uid, redis, db
                )

            if request.cancel_open_orders:
                for st in ("PENDING", "SUBMITTED", "QUEUED"):
                    try:
                        open_orders = await order_service.list_orders(
                            auth.tenant_id, uid, status=st, limit=200
                        )
                    except Exception:
                        open_orders = []
                    for o in open_orders:
                        try:
                            await order_service.cancel_order(o, "manual_liquidate_all")
                            cancelled_orders += 1
                        except Exception as exc:
                            logger.warning(
                                "Liquidate cancel order %s failed: %s",
                                getattr(o, "order_id", ""),
                                exc,
                            )

            account = await manager.get_account(
                uid, tenant_id=auth.tenant_id, market=market
            )
            if not account:
                return {
                    "success": True,
                    "data": {
                        "batch_id": batch_id,
                        "market": market,
                        "strategy_stopped": strategy_stopped,
                        "cancelled_orders": cancelled_orders,
                        "total": 0,
                        "filled": 0,
                        "queued": 0,
                        "skipped": 0,
                        "failed": 0,
                        "items": [],
                        "account": None,
                    },
                }

            positions = account.get("positions") or {}
            pos_entries: list[tuple[str, dict]] = []
            if isinstance(positions, dict):
                for raw_key, raw_pos in positions.items():
                    if isinstance(raw_pos, dict):
                        pos_entries.append((str(raw_key), raw_pos))
            elif isinstance(positions, list):
                for raw_pos in positions:
                    if isinstance(raw_pos, dict):
                        pos_entries.append(
                            (str(raw_pos.get("symbol") or raw_pos.get("code") or ""), raw_pos)
                        )

            for raw_key, raw_pos in pos_entries:
                vol = float(
                    raw_pos.get("volume")
                    or raw_pos.get("qty")
                    or raw_pos.get("quantity")
                    or 0
                )
                if vol <= 0:
                    continue

                raw_sym = str(raw_pos.get("symbol") or raw_pos.get("code") or raw_key).split(":")[0].strip()
                symbol = StockCodeUtil.normalize(raw_sym) or raw_sym
                pos_side = str(raw_pos.get("side") or raw_pos.get("position_side") or "long").lower()
                is_short = pos_side == "short" or ":short" in raw_key.lower()
                order_side = OrderSide.BUY if is_short else OrderSide.SELL

                qty = float(int(round(vol))) if market == "CN" else vol
                if qty <= 0:
                    skipped_count += 1
                    items.append(
                        {
                            "symbol": symbol,
                            "side": order_side.value,
                            "quantity": 0,
                            "status": "skipped",
                            "reason": "可卖数量为 0",
                        }
                    )
                    continue

                try:
                    order_payload = SimOrderCreate(
                        symbol=symbol,
                        side=order_side,
                        order_type=OrderType.MARKET,
                        quantity=qty,
                        trading_mode=TradingMode.SIMULATION,
                        remarks=f"manual_liquidate_all:{batch_id}",
                    )
                    order = await order_service.create_order(
                        auth.tenant_id, uid, order_payload
                    )

                    if not request.force_immediate:
                        session_decision = await engine.assess_execution_window(order)
                        if not session_decision.can_execute:
                            await order_service.queue_order(
                                order,
                                session_decision.message,
                                trading_session_date=session_decision.target_trade_date,
                            )
                            queued_count += 1
                            items.append(
                                {
                                    "symbol": symbol,
                                    "side": order_side.value,
                                    "quantity": qty,
                                    "status": "queued",
                                    "order_id": str(order.order_id),
                                    "reason": session_decision.message,
                                }
                            )
                            continue

                    order.status = OrderStatus.SUBMITTED
                    await db.commit()
                    await db.refresh(order)

                    snapshot = None
                    if request.force_immediate:
                        live_snap = await engine._latest_price(
                            symbol, user_id=uid, tenant_id=auth.tenant_id
                        )
                        if (
                            live_snap.price > 0
                            and live_snap.price_source != "realtime_quote_unavailable"
                        ):
                            snapshot = live_snap
                        else:
                            fallback_price = await _get_latest_price(symbol)
                            if fallback_price <= 0:
                                for pk in ("price", "last_price", "current_price", "cost_price", "avg_cost"):
                                    pv = float(raw_pos.get(pk) or 0)
                                    if pv > 0:
                                        fallback_price = pv
                                        break
                            if fallback_price > 0:
                                snapshot = MarketSnapshot(
                                    price=fallback_price,
                                    price_source="local_daily_close",
                                )

                    result = await engine.execute_order(
                        order,
                        market=market,
                        snapshot=snapshot,
                        allow_stale_market_fill=bool(request.force_immediate),
                        bypass_t_plus_1=bool(request.force_immediate),
                    )
                    if not result.success:
                        await engine.mark_rejected(order, result.message)
                        is_t1_locked = "T+1" in (result.message or "")
                        if is_t1_locked:
                            skipped_count += 1
                        else:
                            failed_count += 1
                        items.append(
                            {
                                "symbol": symbol,
                                "side": order_side.value,
                                "quantity": qty,
                                "status": "skipped" if is_t1_locked else "failed",
                                "order_id": str(order.order_id),
                                "reason": result.message,
                            }
                        )
                        continue

                    await engine.apply_filled(order, result)
                    filled_count += 1
                    items.append(
                        {
                            "symbol": symbol,
                            "side": order_side.value,
                            "quantity": result.quantity,
                            "price": result.price,
                            "commission": result.commission,
                            "status": "filled",
                            "order_id": str(order.order_id),
                            "reason": "",
                        }
                    )
                except Exception as exc:
                    logger.exception("Liquidate symbol %s failed: %s", symbol, exc)
                    failed_count += 1
                    items.append(
                        {
                            "symbol": symbol,
                            "side": order_side.value,
                            "quantity": qty,
                            "status": "failed",
                            "reason": str(exc),
                        }
                    )

            # 清理交易与订单列表缓存，确保前端立即看到清仓后的成交与余额
            try:
                if redis.client:
                    redis.delete_pattern(f"sim_trade:list:{auth.tenant_id}:{uid}:*")
                    redis.delete_pattern(f"sim_trade:stats:{auth.tenant_id}:{uid}:*")
                    redis.delete_pattern(f"sim_trade:list:{auth.tenant_id}:{auth.user_id}:*")
                    redis.delete_pattern(f"sim_trade:stats:{auth.tenant_id}:{auth.user_id}:*")
                    redis.delete_pattern(f"order:list:user:{uid}:*")
            except Exception:
                pass

            updated_account = await manager.get_account(
                uid, tenant_id=auth.tenant_id, market=market
            )
            await _capture_simulation_snapshot(redis)

            return {
                "success": True,
                "data": {
                    "batch_id": batch_id,
                    "market": market,
                    "strategy_stopped": strategy_stopped,
                    "cancelled_orders": cancelled_orders,
                    "total": len(items),
                    "filled": filled_count,
                    "queued": queued_count,
                    "skipped": skipped_count,
                    "failed": failed_count,
                    "items": items,
                    "account": updated_account,
                },
            }
    except RuntimeError as exc:
        if str(exc) == "SIM_EXEC_LOCK_BUSY":
            raise HTTPException(
                status_code=429, detail="账户撮合繁忙，请稍后重试"
            ) from exc
        raise


@router.get("/account")
async def get_simulation_account(
    market: str = Query("CN", description="模拟账户市场（CN/HK/US/FUTURES/CRYPTO）"),
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
):
    """
    Get current simulation account state.
    如果账户不存在，返回空账户（total_asset=0），不自动初始化。
    需用户在个人中心显式重置为 100 万，避免自动重置覆盖手动任务后的持仓。
    """
    manager = SimulationAccountManager(redis)
    uid = _require_user_id(auth.user_id, auth.tenant_id)
    market = market.upper()
    account = await manager.get_account(uid, tenant_id=auth.tenant_id, market=market)
    if not account:
        # 不自动初始化，返回空账户标记，由前端引导用户去个人中心重置
        return {
            "success": True,
            "data": {
                "cash": 0.0,
                "total_asset": 0.0,
                "market_value": 0.0,
                "positions": {},
                "account_not_initialized": True,
            },
            "market": market,
        }

    # 持仓自带昨收：WS 断流/快照过期/新订阅无差分时明细当日收益不再全 `--`。
    # 只补缺失键、不覆盖已有值；失败不影响主流程（前端回退 WS）。
    await _enrich_positions_with_prev_close(account.get("positions"))

    # 从 settings 中读取 initial_cash 作为 initial_equity
    settings = await manager.get_settings(
        user_id=uid,
        tenant_id=auth.tenant_id,
        default_initial_cash=DEFAULT_INITIAL_CASH,
        cooldown_days=COOLDOWN_DAYS,
    )
    initial_equity = float(settings.get("initial_cash", DEFAULT_INITIAL_CASH))

    # 补算盈亏字段（手续费已从现金扣减，天然计入盈亏）：
    # 总盈亏 = 总资产 - 初始资金；今日/本月盈亏基于日快照基线推导。
    total_asset = float(account.get("total_asset") or 0.0)
    total_pnl = total_asset - initial_equity
    baselines = await SimulationFundSnapshotService.get_baselines(
        tenant_id=auth.tenant_id,
        user_id=str(uid),
        initial_capital=Decimal(str(initial_equity)),
    )
    day_open_equity = float(baselines["day_open_equity"])
    month_open_equity = float(baselines["month_open_equity"])
    today_pnl = total_asset - day_open_equity
    monthly_pnl = total_asset - month_open_equity

    account["initial_equity"] = initial_equity
    account["total_pnl"] = total_pnl
    account["today_pnl"] = today_pnl
    account["daily_pnl"] = today_pnl
    account["monthly_pnl"] = monthly_pnl
    # 持仓数量统一口径：只计 volume > 0 的有效持仓（与前端/组合快照一致）
    try:
        _positions = account.get("positions") or {}
        if isinstance(_positions, dict):
            account["position_count"] = sum(
                1
                for _pos in _positions.values()
                if isinstance(_pos, dict) and float(_pos.get("volume") or 0) > 0
            )
        elif isinstance(_positions, list):
            account["position_count"] = len(_positions)
    except Exception:
        pass
    account["total_return_ratio"] = (total_pnl / initial_equity) if initial_equity > 0 else 0.0
    # 日收益率（今日实时锚点，智能图表每日收益率用）
    account["daily_return_ratio"] = (today_pnl / day_open_equity) if day_open_equity > 0 else 0.0
    account["baseline"] = {
        "initial_equity": initial_equity,
        "day_open_equity": day_open_equity,
        "month_open_equity": month_open_equity,
    }

    return {"success": True, "data": account}


@router.post("/snapshots/capture")
async def capture_simulation_fund_snapshot(
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
):
    """手动触发一次模拟账户资金快照采集（按天 upsert）。"""
    result = await SimulationFundSnapshotService.capture_all(redis)
    return {
        "success": True,
        "message": "simulation fund snapshot captured",
        "data": {
            "upserted_rows": result.upserted_rows,
            "scanned_accounts": result.scanned_accounts,
            "requested_by": str(auth.user_id),
        },
    }


@router.get("/snapshots/daily", response_model=list[SimulationFundSnapshotResponse])
async def list_simulation_fund_snapshots(
    days: int = Query(default=30, ge=1, le=3650),
    market: str | None = Query(
        default=None,
        description="按市场取分市场日快照（CN/HK/US/FUTURES/CRYPTO/CUSTOM）；缺省为用户级合并口径",
    ),
    auth: AuthContext = Depends(get_auth_context),
):
    """查询当前用户的模拟盘日级资金快照历史（可按市场取）。"""
    if market:
        snapshots = await SimulationFundSnapshotService.list_market_daily(
            tenant_id=auth.tenant_id,
            user_id=str(auth.user_id),
            market=market,
            days=days,
        )
    else:
        snapshots = await SimulationFundSnapshotService.list_user_daily(
            tenant_id=auth.tenant_id,
            user_id=str(auth.user_id),
            days=days,
        )
    return [
        SimulationFundSnapshotResponse(
            snapshot_date=s.snapshot_date,
            total_asset=s.total_asset,
            available_balance=s.available_balance,
            frozen_balance=s.frozen_balance,
            market_value=s.market_value,
            initial_capital=s.initial_capital,
            total_pnl=s.total_pnl,
            today_pnl=s.today_pnl,
            source=s.source,
        )
        for s in snapshots
    ]
@router.post("/sync/ocr")
async def ocr_sync_holdings(
    images: list[UploadFile] = File(...),
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
):
    user_api_key = await _resolve_user_api_key(str(auth.user_id))
    ocr_service = SimulationOCRService(api_key=user_api_key)
    image_data = []
    for img in images:
        content = await img.read()
        image_data.append(content)

    ocr_result = await ocr_service.analyze_images(image_data)
    recognized_items = ocr_result if isinstance(ocr_result, list) else (ocr_result.get("holdings", []) if isinstance(ocr_result, dict) else [])
    available_cash = ocr_result.get("available_cash") if isinstance(ocr_result, dict) else None

    # 4. 后处理：纠偏代码 & 统一价格口径（OCR 识别价优先，后端仅兜底）
    results = []

    for item in recognized_items:
        original_symbol = item.get("symbol")
        name = item.get("name")

        # 优先使用 OCR 识别出的代码（已在服务层通过 stocks_index.json 对齐）
        symbol = original_symbol if original_symbol else await _resolve_symbol_by_name(name)

        if not symbol:
            logger.warning(f"Skipping holding {name}: Symbol could not be resolved.")
            continue

        raw_price = item.get("current_price")
        try:
            current_price = float(raw_price or 0)
        except (TypeError, ValueError):
            current_price = 0.0

        # OCR 未识别到有效价格时，才用后端价格源兜底
        if current_price <= 0:
            current_price = await _get_latest_close_from_quantdb(symbol)

        results.append({
            **item,
            "symbol": symbol,
            "current_price": current_price,
            "market_value": round(current_price * item["quantity"], 2)
        })

    return {
        "success": True,
        "data": results,
        "available_cash": available_cash
    }


@router.post("/sync/confirm")
async def confirm_holding_sync(
    request: SyncHoldingsRequest,
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
):
    """
    确认同步 OCR 识别的持仓。
    逻辑：根据识别出的股票和数量，拉取当前最新市价，并重新计算账户初始金额，使同步后的盈亏对齐。
    """
    manager = SimulationAccountManager(redis)
    uid = _require_user_id(auth.user_id, auth.tenant_id)

    # 确认持仓价格可用后，再清理原有账户数据。
    sync_positions = []
    total_market_value = 0.0
    for item in request.holdings:
        # 与预览一致：优先使用前端回传的 OCR 识别价，仅在缺失时兜底。
        try:
            price = float(item.current_price or 0)
        except (TypeError, ValueError):
            price = 0.0
        if price <= 0:
            price = await _get_latest_close_from_quantdb(item.symbol)
        if price <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"无法获取股票 {item.symbol} 的实时价格或历史收盘价，同步中止。请检查代码是否正确。",
            )
        total_market_value += price * item.quantity
        sync_positions.append({"symbol": item.symbol, "quantity": item.quantity, "price": price})

    # OCR 同步即“重新对齐起点”：先清旧成交/快照/新台账，避免旧基线导致
    # today_pnl 脉冲、历史曲线串基线（与 reset 同口径）。
    try:
        from sqlalchemy import text as _text
        from backend.shared.database_manager_v2 import get_session as _get_session
        _uid_variants = {str(uid), str(auth.user_id)}
        async with _get_session() as _session:
            await SimulationFundSnapshotService.clear_user_daily(
                _session, auth.tenant_id, _uid_variants
            )
            await _session.execute(_text("DELETE FROM sim_trades WHERE tenant_id=:tid AND user_id=:uid"), {"tid": auth.tenant_id, "uid": uid})
            await _session.execute(_text("DELETE FROM sim_orders WHERE tenant_id=:tid AND user_id=:uid"), {"tid": auth.tenant_id, "uid": uid})
            for _uv in _uid_variants:
                await _session.execute(_text("DELETE FROM sim_trades WHERE tenant_id=:tid AND cast(user_id as varchar)=:uid_str"), {"tid": auth.tenant_id, "uid_str": _uv})
                await _session.execute(_text("DELETE FROM sim_orders WHERE tenant_id=:tid AND cast(user_id as varchar)=:uid_str"), {"tid": auth.tenant_id, "uid_str": _uv})
                for _table in (
                    "simulation_accounts",
                    "simulation_position_lots",
                    "simulation_cash_ledger",
                    "simulation_account_daily",
                    "simulation_position_daily",
                    "simulation_fills",
                    "simulation_orders",
                ):
                    try:
                        async with _session.begin_nested():
                            await _session.execute(
                                _text(f"DELETE FROM {_table} WHERE tenant_id=:tid AND user_id=:uid2"),
                                {"tid": auth.tenant_id, "uid2": _uv},
                            )
                    except Exception:
                        continue
            await _session.commit()
    except Exception as _e:
        logger.warning(f"OCR sync DB cleanup failed for {auth.tenant_id}:{uid}: {_e}")
        raise HTTPException(503, "清理模拟盘历史失败，请重试") from _e

    # 2. 计算同步后的”初始总资产”
    # 逻辑：我们将”可用现金”优先使用截图识别到的数值，如果没有则使用默认基数
    sync_cash = request.available_cash if request.available_cash is not None else 100.0
    calculated_initial_cash = total_market_value + sync_cash

    # 3. 更新 settings 中的 initial_cash（用于前端显示初始权益）
    await manager.set_initial_cash(uid, calculated_initial_cash, auth.tenant_id)

    # 4. 初始化账户 (重置现金为 calculated_initial_cash)
    await manager.init_account(uid, calculated_initial_cash, auth.tenant_id)

    # 5. 写入持仓 (通过 update_balance 扣除现金，从而使总资产保持不变，盈亏从 0 开始)
    for pos in sync_positions:
        # delta_cash = -(数量 * 现价)，这样操作后：
        # 现金减少，市值增加，总资产 = calculated_initial_cash 保持不变
        await manager.update_balance(
            user_id=uid,
            tenant_id=auth.tenant_id,
            symbol=pos["symbol"],
            delta_cash=-(pos["quantity"] * pos["price"]),
            delta_volume=pos["quantity"],
            price=pos["price"]
        )

    # 5. 捕获快照
    await _capture_simulation_snapshot(redis)

    return {"success": True, "message": f"持仓同步成功，初始资产已对齐至 {calculated_initial_cash:,.2f}"}
