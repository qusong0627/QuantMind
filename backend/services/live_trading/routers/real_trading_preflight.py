import asyncio
import logging
import os
import time
from datetime import datetime, timezone

from fastapi import APIRouter
from .real_trading_utils import *
from .real_trading_utils import (
    _check_inference_model_exists,
    _fetch_latest_real_account_snapshot,
    _get_stream_series_redis_client,
    _normalize_identity,
    _parse_bridge_report_ts,
    _parse_user_id,
    _resolve_preflight_symbols,
    _resolve_runner_image_for_mode,
    _upsert_preflight_snapshot,
)
from backend.services.live_trading.services.k8s_manager import orchestration_disabled
from backend.services.live_trading.services.signal_readiness_service import (
    signal_readiness_service,
)
from backend.shared.trade_redis_keys import build_trade_agent_heartbeat_key
from backend.shared.live_trading_gate import ensure_real_trading_allowed

router = APIRouter()
logger = logging.getLogger(__name__)


def _parse_snapshot_timestamp(raw: Any) -> float | None:
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc).timestamp()
        return raw.timestamp()
    if isinstance(raw, str):
        text_raw = raw.strip()
        if not text_raw:
            return None
        try:
            parsed = datetime.fromisoformat(text_raw.replace("Z", "+00:00"))
        except Exception:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _is_cn_trading_hours() -> bool:
    try:
        from zoneinfo import ZoneInfo

        now = datetime.now(ZoneInfo("Asia/Shanghai"))
    except Exception:
        now = datetime.now()
    return now.weekday() < 5 and (
        (now.hour == 9 and now.minute >= 15) or (10 <= now.hour < 15)
    )


@router.get("/preflight")
async def preflight_check(
    trading_mode: str = "REAL",
    user_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db: AsyncSession = Depends(get_db),
):
    """
    启动前自检：
    - K8s 客户端（REAL/SHADOW 必需）
    - Redis 连通性（必需）
    - DB 连通性（必需）
    - Runner 镜像配置（REAL/SHADOW 必需）
    - INTERNAL_CALL_SECRET 配置（必需）
    """
    resolved_user_id, resolved_tenant_id = _normalize_identity(
        auth, user_id=user_id, tenant_id=tenant_id
    )
    mode = str(trading_mode or "REAL").strip().upper()
    if mode not in {"REAL", "SHADOW", "SIMULATION"}:
        raise HTTPException(status_code=400, detail=f"unsupported trading_mode: {mode}")
    # 模拟盘部署同样要过 preflight（REAL 只是入参默认值），所以不能按路径拦。
    # 实盘关闭时 REAL/SHADOW 直接 403，SIMULATION 照常走完自检。
    ensure_real_trading_allowed(mode)

    checks = []

    def add_check(
        key: str,
        label: str,
        ok: bool,
        required: bool,
        message: str,
        details: Optional[dict] = None,
    ):
        checks.append(
            {
                "key": key,
                "label": label,
                "ok": ok,
                "required": required,
                "message": message,
                "details": details or {},
            }
        )

    # 1) Redis
    try:
        redis_ok = bool(redis.client.ping())
        add_check(
            "redis",
            "Redis",
            redis_ok,
            True,
            "Redis 已连接" if redis_ok else "Redis 不可达",
        )
    except Exception as e:
        add_check("redis", "Redis", False, True, f"Redis 自检失败: {e}")

    # 2) DB
    try:
        await db.execute(text("SELECT 1"))
        add_check("db", "PostgreSQL", True, True, "数据库连接正常")
    except Exception as e:
        add_check("db", "PostgreSQL", False, True, f"数据库自检失败: {e}")
        await db.rollback()

    # 3) Internal Secret
    from backend.shared.auth import get_internal_call_secret

    internal_secret = get_internal_call_secret()
    if internal_secret:
        add_check(
            "internal_secret", "内部密钥", True, True, "INTERNAL_CALL_SECRET 已配置"
        )
    else:
        add_check(
            "internal_secret", "内部密钥", False, True, "缺少 INTERNAL_CALL_SECRET 配置"
        )

    # 4) User ID 格式（执行链路要求可转 int）
    try:
        _parse_user_id(resolved_user_id)
        add_check("user_id", "用户标识", True, True, "用户标识格式合法")
    except HTTPException:
        add_check(
            "user_id",
            "用户标识",
            False,
            True,
            "当前用户ID不是数字，实盘执行链路可能失败",
        )

    try:
        signal_readiness = await signal_readiness_service.evaluate(
            db,
            redis_client=redis.client,
            tenant_id=resolved_tenant_id,
            user_id=resolved_user_id,
            mode=mode,
        )
    except Exception as exc:
        signal_readiness = {
            "available": False,
            "blocking": mode == "REAL",
            "trading_permission": "blocked" if mode == "REAL" else "observe_only",
            "message": f"读取默认模型托管状态失败: {exc}",
        }
        await db.rollback()
    add_check(
        "signal_readiness",
        "默认模型信号可交易",
        not bool(signal_readiness.get("blocking")),
        bool(signal_readiness.get("blocking")),
        (
            str(signal_readiness.get("message") or "默认模型信号状态正常")
            if signal_readiness.get("available")
            else (
                f"[阻断] {signal_readiness.get('message')}"
                if signal_readiness.get("blocking")
                else f"[观察态] {signal_readiness.get('message')}"
            )
        ),
        signal_readiness,
    )
    add_check(
        "latest_signal_run",
        "最新推理批次",
        bool(signal_readiness.get("latest_run_id")),
        False,
        (
            f"latest_run_id={signal_readiness.get('latest_run_id')}"
            if signal_readiness.get("latest_run_id")
            else str(
                signal_readiness.get("message")
                or "[WARNING] 未检测到当前用户默认模型的最新完成推理"
            )
        ),
    )

    # 5) Runner 镜像
    image, image_source = _resolve_runner_image_for_mode()
    image_required = mode in {"REAL", "SHADOW"}
    image_ok = bool(image)
    if image_required:
        add_check(
            "strategy_runner_image",
            "Runner 镜像",
            image_ok,
            image_required,
            (
                "已配置 STRATEGY_RUNNER_IMAGE"
                if image_source == "configured"
                else f"未配置 STRATEGY_RUNNER_IMAGE，已回退默认镜像: {image}"
            ),
            {"image": image, "image_source": image_source},
        )

    # 6) 容器编排客户端 (Docker)
    # 免容器节点（QM_ORCHESTRATION_MODE=none）如实判通过并说明影响面：
    # 实盘执行走本机进程内沙箱，不需要容器；缺的是 AI-IDE / minibt / 训练。
    if orchestration_disabled():
        add_check(
            "orchestration",
            "容器编排（本机不使用）",
            True,
            False,
            "QM_ORCHESTRATION_MODE=none：本机不做容器编排，"
            "AI-IDE 代码执行 / minibt 回测 / 模型训练不可用",
        )
    elif mode in {"REAL", "SHADOW"}:
        orchestration_ok = bool(k8s_manager.api and k8s_manager.core_api)
        orchestration_label = (
            "Docker 引擎" if k8s_manager.mode == "docker" else "K8s 集群"
        )
        add_check(
            "orchestration",
            orchestration_label,
            orchestration_ok,
            True,
            f"{orchestration_label} 客户端已就绪"
            if orchestration_ok
            else f"{orchestration_label} 客户端未初始化",
        )

    # 7) QMT Agent 在线状态（PG 账户快照 + Redis 心跳）; 无 QMT 时回退通达信桥
    bridge_required = mode == "REAL"
    account_report: dict | None = None
    if bridge_required:
        heartbeat_key = build_trade_agent_heartbeat_key(
            resolved_tenant_id, resolved_user_id
        )
        qmt_failed_detail: str | None = None
        try:
            account_snapshot = await _fetch_latest_real_account_snapshot(
                db,
                tenant_id=resolved_tenant_id,
                user_id=resolved_user_id,
            )
            heartbeat_raw = redis.client.get(heartbeat_key)
            if not account_snapshot:
                qmt_failed_detail = (
                    "未检测到 PostgreSQL 实盘账户快照，请先等待 QMT Agent 上报并落库"
                )
            elif not heartbeat_raw:
                qmt_failed_detail = f"未检测到 QMT Agent 心跳上报({heartbeat_key})，请确认 QMT Agent 已连接"
            else:
                account_report = account_snapshot.get("payload_json") or {}
                if not isinstance(account_report, dict):
                    account_report = {}
                try:
                    heartbeat_report = json.loads(heartbeat_raw)
                except Exception as e:
                    qmt_failed_detail = f"检测到 QMT Agent 心跳无法解析为 JSON: {e}"
                    heartbeat_report = None

                if not isinstance(heartbeat_report, dict):
                    qmt_failed_detail = "检测到 QMT Agent 心跳格式异常（非 JSON 对象）"
                else:
                    account_ts = _parse_snapshot_timestamp(
                        account_snapshot.get("snapshot_at")
                    )
                    heartbeat_ts = _parse_bridge_report_ts(heartbeat_report)
                    if account_ts is None or heartbeat_ts is None:
                        qmt_failed_detail = (
                            "QMT Agent 上报缺少有效时间戳（PG 账户快照或心跳）"
                        )
                    else:
                        account_age_sec = max(0, int(time.time() - account_ts))
                        heartbeat_age_sec = max(0, int(time.time() - heartbeat_ts))
                        account_threshold_sec = int(
                            os.getenv("QMT_AGENT_ACCOUNT_STALE_THRESHOLD_SEC", "120")
                        )
                        heartbeat_threshold_sec = int(
                            os.getenv("QMT_AGENT_HEARTBEAT_STALE_THRESHOLD_SEC", "60")
                        )
                        if (
                            account_age_sec <= account_threshold_sec
                            and heartbeat_age_sec <= heartbeat_threshold_sec
                        ):
                            add_check(
                                "qmt_agent_online",
                                "QMT Agent 在线状态",
                                True,
                                bridge_required,
                                f"账户快照 {account_age_sec} 秒前，心跳 {heartbeat_age_sec} 秒前",
                            )
                        else:
                            qmt_failed_detail = (
                                f"QMT Agent 上报已过期：账户快照 {account_age_sec}/{account_threshold_sec} 秒，"
                                f"心跳 {heartbeat_age_sec}/{heartbeat_threshold_sec} 秒"
                            )
        except Exception as e:
            qmt_failed_detail = f"QMT Agent 检测失败: {e}"
            # 回滚事务以清除 aborted 状态，避免后续查询失败
            await db.rollback()

        # QMT 未就绪时回退通达信桥（用户使用 TDX 通道，无 QMT Agent）
        if qmt_failed_detail:
            from backend.services.live_trading.routers.real_trading_utils import (
                check_bridge_account_channel,
                check_tdx_bridge_online,
            )

            tdx_online, tdx_detail = check_tdx_bridge_online()
            # 判据取**账户通道**（真查一次）而非行情半边的 health：health 里的
            # `tdx_connected` 来自行情类查询，交易端掉线时照样为真。账户通道才是
            # 「行情通 ≠ 账户通」的判据（见 real_trading_utils 该函数 docstring）。
            account_ok, account_detail, account_details = check_bridge_account_channel()
            if account_ok:
                add_check(
                    "qmt_agent_online",
                    "交易通道（通达信桥）",
                    True,
                    bridge_required,
                    f"{account_detail}（QMT Agent 未接入: {qmt_failed_detail}）；{tdx_detail}",
                    {
                        "channel": "tdx_bridge",
                        "qmt_detail": qmt_failed_detail,
                        **account_details,
                    },
                )
            else:
                add_check(
                    "qmt_agent_online",
                    "交易通道（QMT/通达信）",
                    False,
                    bridge_required,
                    f"{account_detail}；行情半边：{tdx_detail}",
                    {"qmt_detail": qmt_failed_detail, **account_details},
                )
            # 行情通 ≠ 账户通（P0.3 核出的那个 ⚠️）。上面那条只读桥的 health，
            # 而 health 里的 tdx_connected 来自 health_check_fast —— 一个**行情类**
            # 查询；交易端掉线时它照样返回 True，账户查询却超时。隔壁
            # 2026-09-24 09:12 的 preflight.json 正是此形态（account.ok=false 而
            # 桥进程活着），它的判词是「盘中分析/调仓/哨兵条件位会静默停摆」。
            # 故账户通道单独一行，失败时界面能看出断的是哪一半。
            add_check(
                "bridge_account_channel",
                "账户通道（通达信桥）",
                account_ok,
                bridge_required,
                account_detail,
                account_details,
            )

    # 7) 桥侧自带止损 daemon 必须未 arm（P0.6）
    # 桥的 StopLossDaemon 与 QuantMind 的 sltp_executor 是**两个独立卖出者**、
    # 同一账户同一持仓：同时触发 = 超卖。桥侧恒应为空。
    # 仅在实盘模式下列入（模拟盘不经过桥）。armed 时 required=True 阻断启动——
    # 这不是「提醒」，是「另一个东西正在替你卖」。
    if mode == "REAL":
        from backend.services.live_trading.routers.real_trading_utils import (
            check_bridge_sltp_disarmed,
        )

        sltp_ok, sltp_detail, sltp_armed = check_bridge_sltp_disarmed()
        add_check(
            "bridge_sltp_disarmed",
            "桥侧止损 daemon 未启用",
            sltp_ok,
            sltp_armed,  # 只有「确实 arm 了」才阻断；不可达属在线检查的职责
            sltp_detail,
            {"armed": sltp_armed},
        )

    # 7.1~7.4) 双向交易专属预检
    margin_enabled = bool(getattr(settings, "ENABLE_MARGIN_TRADING", False))
    add_check(
        "margin_trading_feature",
        "双向交易功能开关",
        True,  # 警告：不阻断启动
        False,  # 不阻断
        "ENABLE_MARGIN_TRADING 已开启"
        if margin_enabled
        else "[WARNING] ENABLE_MARGIN_TRADING 未开启(部分双向策略可能无法下单)",
    )

    if margin_enabled:
        try:
            pool = get_margin_stock_pool_service(settings.MARGIN_STOCK_POOL_PATH)
            snapshot = pool.snapshot()
            is_sim_margin = mode == "SIMULATION"
            add_check(
                "margin_stock_pool_loaded",
                "融资融券股票池",
                True if is_sim_margin else snapshot.record_count > 0,
                False if is_sim_margin else True,
                (
                    f"融资融券股票池已加载，共 {snapshot.record_count} 只股票"
                    if snapshot.record_count > 0
                    else (
                        "[WARNING] 融资融券股票池为空（模拟盘不阻断）"
                        if is_sim_margin
                        else "融资融券股票池为空"
                    )
                ),
                {
                    "source_path": snapshot.source_path,
                    "record_count": snapshot.record_count,
                },
            )
        except Exception as e:
            is_sim_margin2 = mode == "SIMULATION"
            add_check(
                "margin_stock_pool_loaded",
                "融资融券股票池",
                True if is_sim_margin2 else False,
                False if is_sim_margin2 else True,
                f"[WARNING] 融资融券股票池加载失败: {e}（模拟盘不阻断）"
                if is_sim_margin2
                else f"融资融券股票池加载失败: {e}",
            )

        real_short_required = mode == "REAL"
        # TDX 桥通道在线时，多空灰度检查自动放行（通达信股票账户无信用数据）。
        # 这里问的是**行情/进程这一半**（通达信账户有无信用数据只看通道类型，
        # 与账户能否查询无关）——故用轻量的 health 探针，不搬账户通道那记重查。
        tdx_channel_ready = False
        if real_short_required:
            from backend.services.live_trading.routers.real_trading_utils import (
                check_tdx_bridge_online,
            )

            tdx_channel_ready, _tdx_detail_now = check_tdx_bridge_online()

        short_skip = real_short_required and tdx_channel_ready
        long_short_enabled = bool(getattr(settings, "ENABLE_LONG_SHORT_REAL", False))
        add_check(
            "long_short_real_feature",
            "实盘多空灰度开关",
            long_short_enabled or not real_short_required or short_skip,
            real_short_required,
            (
                "ENABLE_LONG_SHORT_REAL 已开启"
                if long_short_enabled
                else (
                    "通达信桥通道，跳过实盘多空灰度"
                    if short_skip
                    else "ENABLE_LONG_SHORT_REAL 未开启"
                )
            ),
        )
        whitelist_users = {
            item.strip()
            for item in str(getattr(settings, "LONG_SHORT_WHITELIST_USERS", "")).split(
                ","
            )
            if item and item.strip()
        }
        in_whitelist = str(resolved_user_id) in whitelist_users
        add_check(
            "long_short_whitelist",
            "实盘多空白名单",
            in_whitelist or not real_short_required or short_skip,
            real_short_required,
            "当前用户在 LONG_SHORT_WHITELIST_USERS 白名单内"
            if in_whitelist
            else (
                "通达信桥通道，跳过实盘多空白名单"
                if short_skip
                else "当前用户不在 LONG_SHORT_WHITELIST_USERS 白名单"
            ),
        )

        short_real_ok = bool(getattr(settings, "ENABLE_SHORT_SELLING_REAL", False))
        add_check(
            "broker_margin_trade_support",
            "信用交易动作支持",
            short_real_ok or not real_short_required or short_skip,
            real_short_required,
            (
                "实盘信用交易动作已开启"
                if short_real_ok
                else (
                    "通达信桥通道，跳过实盘信用交易检查"
                    if short_skip
                    else "未开启 ENABLE_SHORT_SELLING_REAL，实盘不会发送融券交易动作"
                )
            ),
        )

        account_has_credit_fields = isinstance(account_report, dict) and any(
            key in account_report
            for key in ("liabilities", "credit_limit", "short_market_value")
        )
        add_check(
            "margin_account_state",
            "信用账户状态",
            account_has_credit_fields or mode != "REAL" or short_skip,
            mode == "REAL",
            (
                "账户快照已包含信用账户字段"
                if account_has_credit_fields
                else (
                    "通达信桥通道，无需信用账户字段"
                    if short_skip
                    else "当前账户快照未包含 liabilities/short_market_value 等信用字段"
                )
            ),
            account_report if account_has_credit_fields else {},
        )
        short_admission_ready = (
            isinstance(account_report, dict)
            and bool(account_report.get("credit_enabled", False))
            and (int(account_report.get("shortable_symbols_count") or 0) > 0)
        )
        add_check(
            "short_admission_capability",
            "做空准入能力可用",
            short_admission_ready or mode != "REAL" or short_skip,
            mode == "REAL",
            (
                f"credit_enabled={bool(account_report.get('credit_enabled'))}, "
                f"shortable_symbols_count={int(account_report.get('shortable_symbols_count') or 0)}, "
                f"last_short_check_at={account_report.get('last_short_check_at')}"
            )
            if isinstance(account_report, dict) and account_report
            else (
                "通达信桥通道，无需做空准入检查" if short_skip else "未检测到账户快照"
            ),
        )

    # 8~10) Stream 探针：REAL/SHADOW/SIMULATION 均检测行情质量
    if mode in {"REAL", "SHADOW", "SIMULATION"}:
        # 1. Stream时序序列 (SIMULATION 可回退日线开盘价撮合，不阻断)
        try:
            # 同步 Redis + 本地日线探测，放线程里跑，避免阻塞事件循环
            res = await asyncio.to_thread(
                check_stream_series_freshness,
                redis_client=redis.client,
                allow_quantdb_fallback=(mode in {"SIMULATION", "REAL"}),
            )
            is_sim = mode == "SIMULATION"
            add_check(
                "stream_series_freshness",
                "Stream时序序列",
                True if is_sim else res["ok"],
                False if is_sim else True,
                res["message"]
                if res["ok"]
                else (
                    f"[WARNING] {res['message']}（已回退日线开盘价撮合，不阻断模拟盘）"
                    if is_sim
                    else res["message"]
                ),
                res["details"],
            )
        except Exception as e:
            add_check(
                "stream_series_freshness",
                "Stream时序序列",
                mode == "SIMULATION",
                mode != "SIMULATION",
                f"[WARNING] 行情检测异常: {e}（已回退日线开盘价撮合）"
                if mode == "SIMULATION"
                else f"行情检测异常: {e}",
            )

        # 2. Stream行情落库 (SIMULATION 回退日线，不阻断)
        try:
            res = await asyncio.to_thread(
                check_stream_quote_persist_rate,
                redis_client=redis.client,
                allow_quantdb_fallback=(mode in {"SIMULATION", "REAL"}),
            )
            is_sim2 = mode == "SIMULATION"
            add_check(
                "stream_quote_persist_rate",
                "Stream行情落库",
                True if is_sim2 else res["ok"],
                False if is_sim2 else True,
                res["message"]
                if res["ok"]
                else (
                    f"[WARNING] {res['message']}（已回退日线，不阻断模拟盘）"
                    if is_sim2
                    else res["message"]
                ),
                res["details"],
            )
        except Exception as e:
            add_check(
                "stream_quote_persist_rate",
                "Stream行情落库",
                mode == "SIMULATION",
                mode != "SIMULATION",
                f"[WARNING] 行情落库检测失败: {e}（已回退日线）"
                if mode == "SIMULATION"
                else f"行情落库检测失败: {e}",
            )
            await db.rollback()

        # 10) Stream K线拉取可用性（只做可用性探针，默认非阻断）
        kline_required = False
        kline_symbol = _resolve_preflight_symbols()[0]
        stream_base_url = str(
            settings.MARKET_DATA_SERVICE_URL or "http://quantmind-stream:8003"
        ).rstrip("/")
        kline_url = f"{stream_base_url}/api/v1/klines/{kline_symbol}"
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(5.0, connect=2.0)
            ) as client:
                resp = await client.get(
                    kline_url,
                    params={"interval": "1d", "limit": 3, "use_cache": False},
                )
            if resp.status_code != 200:
                add_check(
                    "stream_kline_fetch",
                    "Stream K线抓取",
                    False,
                    kline_required,
                    f"K线接口返回异常: HTTP {resp.status_code}",
                    {"endpoint": kline_url, "status_code": resp.status_code},
                )
            else:
                payload = resp.json() if resp.content else {}
                kline_total = int(payload.get("total", 0) or 0)
                kline_ok = kline_total > 0
                add_check(
                    "stream_kline_fetch",
                    "Stream K线抓取",
                    kline_ok,
                    kline_required,
                    "K线接口可用" if kline_ok else "K线接口可达，但未返回有效数据",
                    {
                        "endpoint": kline_url,
                        "symbol": kline_symbol,
                        "kline_total": kline_total,
                    },
                )
        except Exception as e:
            add_check(
                "stream_kline_fetch",
                "Stream K线抓取",
                False,
                kline_required,
                f"K线探针失败: {e}",
                {"endpoint": kline_url, "symbol": kline_symbol},
            )

    # 11) 模拟盘专用：沙箱进程池与关键表可用性
    simulation_required = mode == "SIMULATION"
    if simulation_required:
        # 11.0 默认模型检测：单模型/多模型均必须有默认模型（阻断项），未设置时自动尝试分配
        try:
            from backend.shared.model_registry import model_registry_service

            default_model = await model_registry_service.get_default_model(
                tenant_id=resolved_tenant_id,
                user_id=resolved_user_id,
            )
            if not default_model:
                try:
                    candidates = await model_registry_service.list_models(
                        tenant_id=resolved_tenant_id,
                        user_id=resolved_user_id,
                        include_archived=False,
                    )
                    avail = [
                        m
                        for m in candidates
                        if str(m.get("status") or "").lower() in {"ready", "active"}
                    ]
                    chosen = (avail or candidates[:1] or [None])[0]
                    if chosen and chosen.get("model_id"):
                        try:
                            default_model = (
                                await model_registry_service.set_default_model(
                                    tenant_id=resolved_tenant_id,
                                    user_id=resolved_user_id,
                                    model_id=str(chosen.get("model_id")),
                                    # 前置兜底：用户没显式选默认时补一个；
                                    # 不套 B3 契约闸门（可用性由推理/数据检查兜底）
                                    enforce_contract=False,
                                )
                            )
                        except Exception:
                            default_model = chosen
                except Exception:
                    pass
            model_configured = bool(default_model)
            add_check(
                "default_model_configured",
                "默认模型已配置",
                model_configured,
                True,
                (
                    f"默认模型已配置 (model_id={default_model.get('model_id')})"
                    if model_configured
                    else "未配置默认模型（单模型/多模型均需设置默认模型），请先在模型管理中设置默认模型后再启动模拟盘"
                ),
                {
                    "model_id": default_model.get("model_id")
                    if model_configured
                    else None,
                    "model_name": default_model.get("model_name")
                    if model_configured
                    else None,
                },
            )
        except Exception as e:
            add_check(
                "default_model_configured",
                "默认模型已配置",
                False,
                True,
                f"默认模型检测失败: {e}",
            )

        # 11.1 推理模型就绪度（检查生产模型目录是否有模型文件）
        try:
            model_ok, model_detail = _check_inference_model_exists()
            add_check(
                "inference_database_ready",
                "推理模型已就绪",
                model_ok,
                True,
                model_detail,
            )
        except Exception as e:
            add_check(
                "inference_database_ready",
                "推理模型已就绪",
                False,
                True,
                f"推理模型检测失败: {e}",
            )

        # 11.2 沙箱进程池
        try:
            from backend.services.trade.sandbox.manager import sandbox_manager

            workers = list(getattr(sandbox_manager, "_workers", {}).values())
            worker_total = len(workers)
            alive_total = sum(1 for proc in workers if bool(proc and proc.is_alive()))
            pool_ok = alive_total > 0
            add_check(
                "simulation_sandbox_pool",
                "模拟盘沙箱池",
                pool_ok,
                True,
                (
                    f"沙箱进程池可用（alive={alive_total}/{worker_total}）"
                    if pool_ok
                    else "沙箱进程池不可用（无存活 worker）"
                ),
                {"worker_total": worker_total, "alive_total": alive_total},
            )
        except Exception as e:
            add_check(
                "simulation_sandbox_pool",
                "模拟盘沙箱池",
                False,
                True,
                f"沙箱进程池检测失败: {e}",
            )

        # 11.3 模拟盘关键表（防止库被清空后启动才报错）
        try:
            table_probe_sql = text("""
                SELECT
                    to_regclass('public.sim_orders') IS NOT NULL AS sim_orders,
                    to_regclass('public.sim_trades') IS NOT NULL AS sim_trades,
                    to_regclass('public.simulation_fund_snapshots') IS NOT NULL AS simulation_fund_snapshots
                """)
            table_probe_row = (await db.execute(table_probe_sql)).mappings().one()
            missing_tables = [
                name
                for name in (
                    "sim_orders",
                    "sim_trades",
                    "simulation_fund_snapshots",
                )
                if not bool(table_probe_row.get(name))
            ]
            tables_ok = len(missing_tables) == 0
            add_check(
                "simulation_tables",
                "模拟盘数据表",
                tables_ok,
                True,
                "模拟盘关键表已就绪"
                if tables_ok
                else f"缺少模拟盘关键表: {', '.join(missing_tables)}",
                {
                    "required_tables": [
                        "sim_orders",
                        "sim_trades",
                        "simulation_fund_snapshots",
                    ],
                    "missing_tables": missing_tables,
                },
            )
        except Exception as e:
            add_check(
                "simulation_tables",
                "模拟盘数据表",
                False,
                True,
                f"模拟盘关键表检测失败: {e}",
            )
            # 回滚事务以清除 aborted 状态
            await db.rollback()

        # 11.4 权益结算任务配置（非阻断，便于排障）
        settle_enabled = str(
            os.getenv("SIM_EQUITY_SETTLE_ENABLED", "true")
        ).strip().lower() not in {"0", "false", "no", "off"}
        interval_raw = str(
            os.getenv("SIM_EQUITY_SETTLE_INTERVAL_SECONDS", "30")
        ).strip()
        try:
            interval_seconds = int(interval_raw)
        except Exception:
            interval_seconds = 30
        settle_config_ok = (not settle_enabled) or interval_seconds > 0
        add_check(
            "simulation_snapshot_worker_config",
            "模拟盘权益结算任务",
            settle_config_ok,
            False,
            (
                f"已启用（interval={interval_seconds}s）"
                if settle_enabled and settle_config_ok
                else (
                    "已关闭（SIM_EQUITY_SETTLE_ENABLED=false）"
                    if not settle_enabled
                    else "配置异常（SIM_EQUITY_SETTLE_INTERVAL_SECONDS 应大于 0）"
                )
            ),
            {
                "enabled": settle_enabled,
                "interval_seconds": interval_seconds,
            },
        )

        try:
            # SIMULATION/REAL(TDX通道) 均回退 QuantDB 日线兜底：
            # 无实时行情流时，模拟盘以开盘价撮合，不阻断
            res = check_stream_series_freshness(
                redis_client=redis.client,
                allow_quantdb_fallback=(mode in {"SIMULATION", "REAL"}),
            )
            stream_ok = bool(res["ok"])
            # 模拟盘该项仅警告，不阻断
            if mode == "SIMULATION":
                stream_ok = True
                stream_required = False
                res_msg = (
                    res["message"]
                    if res.get("ok")
                    else f"[WARNING] {res['message']}（已回退日线开盘价撮合，不阻断模拟盘）"
                )
            else:
                is_trading_hours = _is_cn_trading_hours()
                stream_required = is_trading_hours
                res_msg = res["message"]
            details = dict(res.get("details") or {})
            details["is_trading_hours"] = (
                _is_cn_trading_hours() if mode != "SIMULATION" else False
            )
            add_check(
                "stream_series_freshness",
                "实时行情服务",
                stream_ok,
                stream_required,
                res_msg,
                details,
            )
        except Exception as e:
            add_check(
                "stream_series_freshness",
                "实时行情服务",
                True,
                False,
                f"[WARNING] 行情检测失败: {e}（已回退日线开盘价撮合，不阻断模拟盘）",
            )

    check_order: list[str] = []
    checks_by_key: dict[str, dict] = {}
    for item in checks:
        key = str(item.get("key") or "")
        if key and key not in checks_by_key:
            check_order.append(key)
        checks_by_key[key] = item
    checks = [checks_by_key[key] for key in check_order]

    ready = all(item["ok"] for item in checks if item["required"])

    try:
        await _upsert_preflight_snapshot(
            db,
            tenant_id=resolved_tenant_id,
            user_id=resolved_user_id,
            trading_mode=mode,
            ready=ready,
            checks=checks,
        )
    except Exception as e:
        logger.warning("Failed to persist preflight snapshot: %s", e)
        await db.rollback()

    return {
        "ready": ready,
        "mode": mode,
        "user_id": resolved_user_id,
        "tenant_id": resolved_tenant_id,
        "trading_permission": signal_readiness.get("trading_permission"),
        "signal_readiness": signal_readiness,
        "checks": checks,
    }


@router.get("/trading-precheck", response_model=TradingPrecheckResponse)
async def trading_precheck(
    trading_mode: str = "REAL",
    market: str = "CN",
    auth: AuthContext = Depends(get_auth_context),
    redis: RedisClient = Depends(get_redis),
    db: AsyncSession = Depends(get_db),
):
    mode = str(trading_mode or "REAL").strip().upper()
    if mode not in {"REAL", "SHADOW", "SIMULATION"}:
        raise HTTPException(status_code=400, detail=f"unsupported trading_mode: {mode}")
    # 同 preflight_check：模拟盘部署也要调它（`getTradingPrecheck('SIMULATION')`），
    # 按模式判而不是按路径拦
    ensure_real_trading_allowed(mode)
    resolved_user_id, resolved_tenant_id = _normalize_identity(auth)
    return await run_trading_readiness_precheck(
        db,
        mode=mode,
        redis_client=redis.client,
        user_id=resolved_user_id,
        tenant_id=resolved_tenant_id,
        market=str(market or "CN").upper(),
    )


@router.get("/preflight/snapshots/daily")
async def list_preflight_snapshots_daily(
    days: int = Query(30, ge=1, le=3650),
    trading_mode: Optional[str] = Query(None, description="REAL/SHADOW/SIMULATION"),
    user_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    resolved_user_id, resolved_tenant_id = _normalize_identity(
        auth, user_id=user_id, tenant_id=tenant_id
    )
    query = (
        select(PreflightSnapshot)
        .where(
            PreflightSnapshot.tenant_id == resolved_tenant_id,
            PreflightSnapshot.user_id == resolved_user_id,
        )
        .order_by(desc(PreflightSnapshot.snapshot_date))
        .limit(days)
    )
    mode = str(trading_mode or "").strip().upper()
    if mode:
        query = query.where(PreflightSnapshot.trading_mode == mode)

    result = await db.execute(query)
    rows = result.scalars().all()
    return [
        {
            "snapshot_date": r.snapshot_date.isoformat() if r.snapshot_date else None,
            "tenant_id": r.tenant_id,
            "user_id": r.user_id,
            "trading_mode": r.trading_mode,
            "ready": bool(r.ready),
            "run_count": int(r.run_count or 0),
            "total_checks": int(r.total_checks or 0),
            "passed_checks": int(r.passed_checks or 0),
            "required_failed_count": int(r.required_failed_count or 0),
            "failed_required_keys": r.failed_required_keys or [],
            "last_checked_at": r.last_checked_at.isoformat()
            if r.last_checked_at
            else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            "checks": r.checks or [],
        }
        for r in rows
    ]


@router.get("/account/sources")
async def list_account_sources(
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """实盘账户「按源看」概览：各券商源的最新快照 + 新鲜度 + 当前选定源。

    多券商并行上报时（QMT 与通达信是两个真实账户，实测 50 只 / 8 只），
    页面必须能分别展示两边的总资产与持仓数，而不是把数字抖在一起。
    ``selected_source`` = 当前实盘券商对应源（下单也走它）；点其它源 = 只看不改路由。
    """
    resolved_user_id, resolved_tenant_id = _normalize_identity(
        auth, user_id=user_id, tenant_id=tenant_id
    )
    rows = await fetch_account_source_rows(
        db, tenant_id=resolved_tenant_id, user_id=resolved_user_id
    )
    selected_source = resolve_account_snapshot_source(None)
    policy = quote_policy()
    now_ts = time.time()

    sources: list[dict[str, Any]] = []
    for row in rows:
        source = str(row.get("source") or "")
        ts = _parse_snapshot_timestamp(row.get("snapshot_at"))
        age_sec = None if ts is None else max(0.0, now_ts - ts)
        payload = row.get("payload_json") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        positions = [
            p
            for p in (payload.get("positions") or [])
            if isinstance(p, dict) and float(p.get("volume") or 0) > 0
        ]
        sources.append(
            {
                "source": source,
                "label": snapshot_source_label(source),
                "account_id": row.get("account_id"),
                "snapshot_at": row["snapshot_at"].isoformat()
                if isinstance(row.get("snapshot_at"), datetime)
                else row.get("snapshot_at"),
                "age_sec": None if age_sec is None else int(age_sec),
                "freshness": policy.classify(age_sec),
                "is_usable": is_usable_account_snapshot_row(dict(row)),
                "selected": bool(selected_source) and source == selected_source,
                # 反查回可选券商（「设为交易券商」按钮用）；非 CN 实盘源为 None = 不可选
                "broker": account_snapshot_broker_key(source),
                "total_asset": float(row.get("total_asset") or 0.0),
                "cash": float(row.get("cash") or 0.0),
                "market_value": float(row.get("market_value") or 0.0),
                "position_count": len(positions),
            }
        )
    # 选定源排最前，其余按新鲜度升序（页面 chips 的顺序 = 认知优先级）
    sources.sort(
        key=lambda item: (
            not item["selected"],
            item["age_sec"] if item["age_sec"] is not None else float("inf"),
        )
    )
    # 每源补 selectable：可选券商键存在才允许「设为交易券商」，否则前端只能展示
    for item in sources:
        item["selectable"] = bool(item.get("broker"))
    return {
        "selected_source": selected_source,
        "selected_source_label": snapshot_source_label(selected_source)
        if selected_source
        else None,
        # true=用户在页面上选的；false=环境变量兜底（页面须如实区分，别让兜底看起来像选择）
        "selected_source_explicit": is_account_source_explicitly_selected(),
        "sources": sources,
        "policy": {
            "fresh_within_s": policy.fresh_within_s,
            "stale_within_s": policy.stale_within_s,
        },
        "server_time": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/account")
async def get_account(
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    source: Optional[str] = Query(
        None,
        description="快照源（qmt_exec / tdx_bridge）。留空=当前实盘券商；显式传入=按源看",
    ),
    live_overlay: bool = Query(
        True,
        description="盘中实时价覆盖。券商/桥离线时覆盖层会等到超时（实测 ~6s）；手机端只读展示可传 0 直接读 PG 快照。",
    ),
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
):
    """
    获取账户资金与持仓（**按源仲裁**：选定就用选定的，降级在字段里如实标注）。

    只读取 PostgreSQL 中最近一次持久化快照，不再用 Redis 参与展示口径。
    QMT 与通达信是两个互不相交的真实账户、两条流交错写库，故必须按源取，
    否则总资产 / 可用 / 持仓数会成对跳动（2026-09-20 修复）。
    响应含 ``account_source`` / ``source_downgraded`` 供前端标注实际口径。
    """
    try:
        resolved_user_id, resolved_tenant_id = _normalize_identity(
            auth, user_id=user_id, tenant_id=tenant_id
        )
        latest_snapshot = await _fetch_latest_real_account_snapshot(
            db,
            tenant_id=resolved_tenant_id,
            user_id=resolved_user_id,
            source=source,
        )
        if latest_snapshot is None:
            # 未绑定/尚未上报是真实交易页面的正常初始状态，而不是接口错误。
            # 返回与前端 AccountInfo 兼容的空账户，避免轮询时持续产生 404。
            return {
                "account_id": None,
                "account_source": None,
                "account_source_label": None,
                "requested_source": resolve_account_snapshot_source(source),
                "source_downgraded": False,
                "source_downgraded_reason": None,
                "total_asset": 0.0,
                "cash": 0.0,
                "available_cash": 0.0,
                "frozen_cash": 0.0,
                "frozen": 0.0,
                "market_value": 0.0,
                "today_pnl": 0.0,
                "daily_pnl": 0.0,
                "monthly_pnl": 0.0,
                "total_pnl": 0.0,
                "total_return": 0.0,
                "total_return_pct": 0.0,
                "daily_return_pct": 0.0,
                "daily_return_ratio": 0.0,
                "total_return_ratio": 0.0,
                "floating_pnl": 0.0,
                "is_online": False,
                "positions": [],
                "position_count": 0,
                "message": "账户信息尚未持久化，请等待柜台侧代理上报 PostgreSQL 快照",
                "account_unavailable_reason": "not_reported",
                "baseline": {
                    "initial_equity": 0.0,
                    "day_open_equity": 0.0,
                    "month_open_equity": 0.0,
                },
            }

        account_info = dict(latest_snapshot)
        # 盘中实时口径（tdx_bridge）：桥不回现价、落库用昨收补 → 概览浮盈整天不动。
        # 读侧按桥实时价重算（快照/账本口径不动）；失败静默回退快照值，绝不阻断读取。
        # live_overlay=0（手机只读）直接跳过：离线时覆盖层会等桥超时，拖慢首屏。
        if live_overlay:
            try:
                from backend.services.live_trading.services.account_live_overlay import (
                    overlay_account_live_prices,
                )

                account_info = await overlay_account_live_prices(account_info)
            except Exception as e:  # noqa: BLE001 - 覆盖层失败绝不阻断账户读取
                logger.warning("account live overlay failed: %s", e)
        snapshot_ts = _parse_snapshot_timestamp(account_info.get("snapshot_at"))
        stale_threshold_sec = max(
            30, int(os.getenv("QMT_AGENT_ACCOUNT_STALE_THRESHOLD_SEC", "120") or 120)
        )
        account_age_sec = (
            None if snapshot_ts is None else max(0.0, time.time() - snapshot_ts)
        )
        account_info["is_online"] = bool(
            account_age_sec is not None and account_age_sec <= stale_threshold_sec
        )
        if account_age_sec is not None:
            account_info["account_age_seconds"] = int(account_age_sec)
        if account_info["is_online"] is False:
            account_info["stale_reason"] = (
                f"account_snapshot_stale({int(account_age_sec or 0)}s)"
            )

        # ── 字段归一化 ──────────────────────────────────────────────────
        # 对外暴露语义统一来自 PostgreSQL 最新快照视图：
        #   available_cash  = 可用资金（真正可下单的自由资金）
        #   cash            = 现金总额（= available_cash + 当日委托冻结部分）
        #   frozen_cash     = 冻结资金（委托冻结 + 其他冻结）
        # ───────────────────────────────────────────────────────────────

        try:
            raw_cash = float(account_info.get("cash") or 0.0)
            raw_available = float(account_info.get("available_cash") or 0.0)
            total_asset = float(account_info.get("total_asset") or 0.0)
            market_value = float(account_info.get("market_value") or 0.0)
            reported_frozen = float(account_info.get("frozen_cash") or 0.0)

            if raw_available <= 0.0 and raw_cash > 0.0:
                effective_available = raw_cash
            else:
                effective_available = raw_available

            base_frozen = max(0.0, raw_cash - effective_available)
            gap_frozen = max(0.0, total_asset - market_value - raw_cash)
            calc_frozen = max(base_frozen, gap_frozen)
            final_frozen = max(reported_frozen, calc_frozen)

            account_info["available_cash"] = effective_available
            account_info["cash"] = effective_available
            account_info["frozen_cash"] = final_frozen
            account_info["frozen"] = final_frozen
            account_info["market_value"] = market_value
            account_info["total_asset"] = total_asset
            account_info["baseline"] = {
                "initial_equity": float(account_info.get("initial_equity") or 0.0),
                "day_open_equity": float(account_info.get("day_open_equity") or 0.0),
                "month_open_equity": float(
                    account_info.get("month_open_equity") or 0.0
                ),
            }
            # 持仓中文名：券商快照的 name 常为空 → 用本地名称索引补齐（读不到就保留空，
            # 手机/桌面列表回退显示代码，不编造名称）。
            positions = account_info.get("positions")
            if isinstance(positions, list):
                try:
                    from backend.shared.stock_name_mapper import resolve_name

                    for pos in positions:
                        if (
                            isinstance(pos, dict)
                            and not pos.get("name")
                            and pos.get("symbol")
                        ):
                            pos["name"] = resolve_name(str(pos["symbol"])) or ""
                except Exception as exc:  # noqa: BLE001 - 名称是增强层
                    logger.warning("real account position names unavailable: %s", exc)

            return account_info
        except Exception as e:
            logger.warning(
                "Failed to normalize PostgreSQL account snapshot for tenant=%s user=%s: %s",
                resolved_tenant_id,
                resolved_user_id,
                e,
                exc_info=True,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="账户快照字段格式异常，请检查 PostgreSQL 视图口径",
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get account info: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取账户信息失败",
        )
