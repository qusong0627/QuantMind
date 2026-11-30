"""QMT 策略看门狗：交易查询通道卡死 → 尝试 reload_deployment → 告警。

背景（2026-11-06 两次实盘复现）
--------------------------------
策略把 **trade-context 方法**（``get_asset`` / ``get_positions`` /
``query_orders`` …）推迟到 adjust 主线程执行——``get_trade_detail_data`` 只能在
主线程拿到数据，后台线程返回空（见 ``LISTENER_DEFERRED_METHODS``）。主线程一旦
被某个 QMT C++ 调用挂住，adjust 不再 tick，这些查询全部超时；而 ``ping`` 与
行情方法跑在后台 listener 线程，仍然 25ms 正常应答——**"QMT 在线·账户滞后"
的假活**就是这么来的。

两次现场：09:37:46 与 10:14:23，策略日志（``XtClient_FormulaOutput``）在
``adjust cadence`` 之后同时断掉，pos_age 与 tap_age 冻结在同一秒。

看门狗做什么
------------
每 ``interval`` 探一次：

1. ``ping``（后台线程）—— 失败说明整条管道/策略进程没了，不是本工具的恢复范围；
2. ``get_asset``（主线程）—— 超时即判定"交易查询通道卡死"；
3. 连续 ``fail_threshold`` 次失败 → 发 ``reload_deployment``（同样走 adjust
   drain）：主线程还活着时能把运行态 reset 掉，是彻底挂死前最后的自愈机会；
4. reload 也超时 → 写 Redis 告警键 + CRITICAL 日志：**只有人工在 QMT 策略编辑器
   里重启策略能恢复**（GUI 是本机唯一手段，QMT 不暴露策略启停 API）。

保护
----
* 队列里有订单/撤单类 RPC 时不 reload——不能打断在途委托；
* 冷却窗内不重复 reload；每日次数上限，超限只告警；
* 只在交易时段自动 reload（其余时段只记录，不动手）。

部署
----
``register_strategy_watchdog.ps1`` 注册计划任务，每分钟跑一次本脚本。
全部依赖在 ``main()`` 里惰性导入，单测可在 Linux 上跑（见 tests/）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import threading
import os
import sys
import time
from dataclasses import dataclass, field

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
import bridge_stability as stability  # noqa: E402

# 订单请求载荷解码（b64s）；包不可用时降级为只归档原始载荷（不丢审计链）。
try:  # pragma: no cover - Windows QMT 环境才装包
    from bigqmt_signal_trader.redis_rpc import (  # noqa: PLC0415
        decode_rpc_request_payload,
    )
except Exception:  # noqa: BLE001
    decode_rpc_request_payload = None  # type: ignore[assignment]

CONFIG_PATH = os.path.join(BASE, 'bridge_config.json')
STATE_KEY = 'qm:qmt:strategy:watchdog'
METRICS_KEY = 'qm:qmt:pipe:metrics'
QUEUE_KEY_TMPL = 'bigqmt:rpc:queue:%s'
PROCESSING_KEY_TMPL = 'bigqmt:rpc:processing:%s'
INFLIGHT_KEY_TMPL = 'qm:qmt:pipe:inflight:%s'
#: 超时在途记录的审计归档（受控豁免：订单请求绝不"删除"只"归档"）。
STALE_INFLIGHT_KEY_TMPL = 'qm:qmt:watchdog:stale_inflight:%s'

#: 订单/撤单类方法：出现即禁止 reload/重启（在途委托不能被 reset 打断）。
#: 与 bridge_gates.ORDER_LIKE_METHODS 同源；这里保留一份独立常量，避免
#: 看门狗在极小部署里因导入失败而失去保护。
ORDER_METHODS = frozenset({
    'order_stock', 'order_stock_async', 'order_stock_batch', 'passorder',
    'submit_order', 'submit_orders_batch',
    'cancel_order_stock', 'cancel_order_stock_sysid',
    'cancel_order_stock_batch', 'cancel_order', 'cancel_orders_batch',
})

DEFAULT_CONFIG = {
    'enabled': True,
    'account_id': '',
    'pipe_name': 'bigqmt_rpc',
    'redis_host': '127.0.0.1',
    'redis_port': 6379,
    'redis_db': 5,
    'ping_timeout_s': 5.0,
    'asset_timeout_s': 10.0,
    'fail_threshold': 2,
    # 在途订单记录超时（秒）：超过后不再无限 defer（2026-11-30 实盘：16 笔超时
    # 单把看门狗锁死在 observe，账户通道瘫 20 分钟）。超时 → 归档审计键后清记录
    # 并强制重启伴生桥；未超时的在途单一律照旧 defer（防丢单优先）。
    'order_inflight_stale_s': 300,
    'reload_timeout_s': 25.0,
    'reload_cooldown_s': 600,
    'reload_max_per_day': 3,
    'state_ttl_s': 86400,
    'post_reload_wait_s': 8.0,
    # reload 也救不回来时，重启伴生桥（实测：断管道连接能解锁策略主线程，
    # 2026-11-06 两次现场 11:28:40 / 11:32:45）。
    'bridge_restart_after_s': 60,
    'bridge_restart_max_per_hour': 6,
    # 重启风暴护栏（2026-11-27 加固）：指数退避 + 30 分钟 ≥4 次判风暴停止自动
    # 重启，交人工在 QMT 编辑器里恢复；时间戳只留最近 50 条/24h（旧实现无限增长）。
    'bridge_restart_backoff_base_s': 60,
    'bridge_restart_backoff_max_s': 1800,
    'bridge_restart_storm_threshold': 4,
    'bridge_restart_storm_window_s': 1800,
    'bridge_restart_stamp_keep': 50,
    'bridge_start_cmd': r'C:\new_tdx_mock\PYPlugins\bridge-windows\qmt-tools\start_pipe_bridge.cmd',
    'bridge_pid_file': r'C:\new_tdx_mock\PYPlugins\bridge-windows\qmt-tools\data\pipe_bridge.pid',
    'bridge_script': r'C:\new_tdx_mock\PYPlugins\bridge-windows\qmt-tools\qmt-external-bridge\pipe_redis_bridge.py',
    'bridge_restart_wait_s': 15.0,
    # 自愈顺序：首选重启伴生桥（断管道解锁主线程），reload_deployment 降为兜底。
    # 2026-11-10 实测：reload 只重载 deployment、不重跑 init，行情 Tap 注册随之丢失
    #（日志里 `[v2] quote tap installed` 不再出现），之后只能人工在 QMT 编辑器里
    # 停止/运行策略才能装回——"每次都要重启"就是这条自愈路径造成的。
    'prefer_bridge_restart': True,
}


# ---------------------------------------------------------------------------
# 纯函数（可单测）
# ---------------------------------------------------------------------------
@dataclass
class Probe:
    """一次探测的结果。reachable=ping 通；account_ok=get_asset 通。"""

    reachable: bool
    account_ok: bool
    error: str = ''
    asset_ms: float = 0.0
    #: ping 返回的全推行情订阅服务装配状态；None = 旧版 ping 没这个字段。
    quote_push_ready: bool | None = None


@dataclass
class Decision:
    action: str          # ok | observe | reload | alert
    reason: str
    failures: int = 0
    state: dict = field(default_factory=dict)


def in_trading_window(now_ts: float) -> bool:
    """A 股交易时段（本地墙钟，北京时区）：09:15–11:35 / 12:55–15:10，工作日。"""
    lt = time.localtime(now_ts)
    if lt.tm_wday >= 5:
        return False
    hm = lt.tm_hour * 60 + lt.tm_min
    return (9 * 60 + 15 <= hm <= 11 * 60 + 35) or (12 * 60 + 55 <= hm <= 15 * 60 + 10)


def queue_has_order_requests(items, decode_payload=None) -> bool:
    """队列里是否有订单/撤单请求。

    ``items`` 是 Redis list 原始元素（bytes/str，``b64s:`` 编码）。解码失败按
    "有订单" 处理（fail-closed：宁可不 reload，也不冒打断委托的风险）。
    """
    if not items:
        return False
    if decode_payload is None:
        from bigqmt_signal_trader.redis_rpc import (  # noqa: PLC0415
            decode_rpc_request_payload,
        )

        decode_payload = decode_rpc_request_payload
    for item in items:
        try:
            raw = item.decode('utf-8', 'replace') if isinstance(item, bytes) else str(item)
            req = json.loads(decode_payload(raw))
            method = str((req or {}).get('method') or '').strip().lower()
        except Exception:  # noqa: BLE001 - 解不开就当有在途委托
            return True
        if method in ORDER_METHODS:
            return True
    return False


def inflight_records_have_orders(values) -> bool:
    """inflight hash 的原始值里是否有 inflight/unknown 订单。"""
    for raw in values or ():
        try:
            doc = json.loads(raw.decode('utf-8') if isinstance(raw, bytes) else raw)
        except Exception:  # noqa: BLE001 - 解不开按有单处理
            return True
        state = str((doc or {}).get('state') or '')
        if state in ('inflight', 'unknown'):
            return True
    return False


def redis_has_order_intent(redis_client, account_id: str, decode_payload=None) -> bool:
    """队列 + processing + inflight 三处任一有单/未知，都算"在途"。

    旧实现只看 queue：BLPOP 已取走、进程随后崩溃的那一笔在队列里已经消失，
    看门狗却会重启桥并再次拉起，结果未知的单因此无人核对（审计 High）。
    """
    if not account_id:
        return False
    try:
        records = redis_client.hvals(INFLIGHT_KEY_TMPL % account_id) or []
    except Exception:  # noqa: BLE001 - 读不到按有单处理
        return True
    if inflight_records_have_orders(records):
        return True
    try:
        items = redis_client.lrange(PROCESSING_KEY_TMPL % account_id, 0, -1) or []
    except Exception:  # noqa: BLE001
        return True
    return queue_has_order_requests(items, decode_payload=decode_payload)


def archive_inflight_records(redis_client, account_id: str,
                             *, now_ts: float | None = None) -> int:
    """超时在途记录 → 审计 hash 后清除；返回归档条数，-1=归档失败（不删）。

    「订单类请求永不删除」护栏的本质是**不丢核对依据**。记录已随进程卡死、
    响应不可能再回来时，把它们整体搬进 ``stale_inflight`` 审计键
    （request_id → 解码后的方法/参数 + 原始载荷）再清除——核对面从
    「看不见的 in-flight」变成「可查询的审计」，且自动重启得以解锁。
    """
    if redis_client is None:
        return -1
    now_ts = time.time() if now_ts is None else float(now_ts)
    try:
        items = list(
            redis_client.lrange(PROCESSING_KEY_TMPL % account_id, 0, -1) or []
        )
        inflight = dict(redis_client.hgetall(INFLIGHT_KEY_TMPL % account_id) or {})
    except Exception:  # noqa: BLE001 - 读失败不动任何记录
        return -1
    mapping: dict[str, str] = {}
    for raw in [*items, *inflight.values()]:
        text = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else str(raw)
        entry: dict = {
            'ts': now_ts,
            'source': 'watchdog_stale_inflight',
            'raw': text,
        }
        try:
            if decode_rpc_request_payload is not None:
                req = json.loads(decode_rpc_request_payload(text))
                if isinstance(req, dict):
                    entry['request_id'] = req.get('request_id')
                    entry['method'] = req.get('method')
                    entry['params'] = req.get('params')
        except Exception:  # noqa: BLE001 - 解不开保留原始载荷，不丢审计
            pass
        field = str(
            entry.get('request_id')
            or hashlib.sha1(text.encode('utf-8', 'replace')).hexdigest()[:16]
        )
        mapping[field] = json.dumps(entry, ensure_ascii=False, default=str)
    if not mapping:
        return 0
    try:
        redis_client.hset(STALE_INFLIGHT_KEY_TMPL % account_id, mapping=mapping)
        redis_client.delete(
            PROCESSING_KEY_TMPL % account_id,
            INFLIGHT_KEY_TMPL % account_id,
        )
    except Exception:  # noqa: BLE001
        return -1
    return len(mapping)


def evaluate(
    prev: dict,
    probe: Probe,
    *,
    now_ts: float,
    queue_has_orders: bool,
    cfg: dict | None = None,
    inflight_age_s: float = 0.0,
) -> Decision:
    """根据上一次状态 + 本次探测 → 该做什么（纯函数，无 I/O）。

    state 里维护：``failures`` / ``last_reload_ts`` / ``reload_count`` / ``day``。
    """
    cfg = {**DEFAULT_CONFIG, **(cfg or {})}
    day = time.strftime('%Y%m%d', time.localtime(now_ts))
    reload_count = int(prev.get('reload_count') or 0)
    if str(prev.get('day') or '') != day:
        reload_count = 0
    restart_cfg = stability.RestartConfig(
        base_backoff_s=float(cfg['bridge_restart_backoff_base_s']),
        max_backoff_s=float(cfg['bridge_restart_backoff_max_s']),
        hourly_max=int(cfg['bridge_restart_max_per_hour']),
        storm_threshold=int(cfg['bridge_restart_storm_threshold']),
        storm_window_s=float(cfg['bridge_restart_storm_window_s']),
        stamp_keep=int(cfg['bridge_restart_stamp_keep']),
        stamp_max_age_s=float(cfg['state_ttl_s']),
    )
    capped_stamps = stability.cap_stamps(
        stability.parse_stamps(prev.get('bridge_restart_ts')), now_ts, restart_cfg)
    state = {
        'day': day,
        'failures': int(prev.get('failures') or 0),
        'last_reload_ts': float(prev.get('last_reload_ts') or 0.0),
        'reload_count': reload_count,
        # 本次 unresponsive 的起始时间（桥重启判定用）：成功即刻清零。
        'unresponsive_since': float(prev.get('unresponsive_since') or 0.0),
        # 重启时间戳在**写侧就裁剪**（最近 50 条/24h），不再无限增长。
        'bridge_restart_ts': ','.join(str(int(x)) for x in capped_stamps),
    }

    if not probe.reachable:
        # ping 都不通：策略进程/管道整体不在，reload 无从谈起。
        # 但**必须记下 unresponsive_since**：管道 BUSY（err=231）时策略主线程卡死、
        # 后台线程仍活着，重连也一样失败——只有「重启伴生桥断开管道」能解锁。
        # 2026-11-06 现场：16:34 起 err=231，旧逻辑只报 alert、永不重启桥，
        # 两小时无人能恢复；main 里的 alert 分支正是靠这个时间戳才动手。
        # 交易时段外不记：QMT 关了就别拿桥当开关，免得整夜重启风暴。
        state['failures'] = 0
        if in_trading_window(now_ts) and not state['unresponsive_since']:
            state['unresponsive_since'] = now_ts
        return Decision('alert', 'strategy unreachable (ping timeout)', 0, state)

    if probe.account_ok:
        state['failures'] = 0
        state['unresponsive_since'] = 0.0
        return Decision('ok', 'account query ok', 0, state)

    state['failures'] += 1
    failures = state['failures']
    if failures >= int(cfg['fail_threshold']) and not state['unresponsive_since']:
        state['unresponsive_since'] = now_ts
    if failures < int(cfg['fail_threshold']):
        return Decision('observe', f'account timeout ({failures}/'
                         f'{int(cfg["fail_threshold"])})', failures, state)

    if not in_trading_window(now_ts):
        return Decision('observe', 'account timeout outside trading hours',
                        failures, state)
    if queue_has_orders:
        stale_s = float(cfg.get('order_inflight_stale_s') or 0)
        if stale_s > 0 and inflight_age_s >= stale_s:
            # 在途记录持续超时：请求在 QMT 侧已死（响应不可能再回来），
            # 继续 defer 等于把自愈锁死。归档不丢审计，然后强制重启。
            return Decision(
                'restart_bridge_stale',
                'order rpc in flight stale %.0fs >= %ds; archive records and '
                'force bridge restart' % (inflight_age_s, int(stale_s)),
                failures,
                state,
            )
        return Decision('observe', 'order rpc in flight; reload deferred',
                        failures, state)

    # 自愈首选：重启伴生桥（断管道解锁主线程，不碰策略运行态 → Tap 不丢）。
    # 2026-11-10 实测：reload_deployment 只重载 deployment、不重跑 init，策略的
    # 行情 Tap 注册丢失（`[v2] quote tap installed` 不再出现），之后只能人工在
    # QMT 编辑器里停止/运行策略——"每次都要重启"就是先 reload 造成的。
    if bool(cfg.get('prefer_bridge_restart', True)):
        allowed, why, storm = should_restart_bridge(state, now_ts, cfg)
        if storm:
            return Decision(
                'alert',
                'restart storm（%s）；自动重启已停止，请在 QMT 策略编辑器里'
                '停止→运行策略' % why,
                failures,
                state,
            )
        if allowed:
            return Decision('restart_bridge', f'account hung; {why}',
                            failures, state)
        since = float(state.get('unresponsive_since') or 0.0)
        if since > 0 and now_ts - since < float(cfg['bridge_restart_after_s']):
            # 先等满 bridge_restart_after_s，别急着 reload（reload 会丢 Tap）。
            return Decision('observe', f'bridge restart window ({why})',
                            failures, state)
        if now_ts - state['last_reload_ts'] < float(cfg['reload_cooldown_s']):
            return Decision('observe', f'reload cooldown ({why})', failures, state)
        if reload_count >= int(cfg['reload_max_per_day']):
            return Decision('alert', 'reload budget exhausted; manual restart needed',
                            failures, state)
        state['reload_count'] = reload_count + 1
        state['last_reload_ts'] = now_ts
        return Decision('reload', 'account query hung; bridge restart unavailable; '
                        'scheduling reload_deployment', failures, state)

    # 旧顺序（先 reload）：仅当显式配置 prefer_bridge_restart=false 时使用。
    if now_ts - state['last_reload_ts'] < float(cfg['reload_cooldown_s']):
        # reload 冷却中也不该干等：桥重启（断管道）是更轻、更快的恢复手段。
        allowed, why, storm = should_restart_bridge(state, now_ts, cfg)
        if storm:
            return Decision(
                'alert',
                'restart storm（%s）；自动重启已停止，请在 QMT 策略编辑器里'
                '停止→运行策略' % why,
                failures,
                state,
            )
        if allowed:
            return Decision('restart_bridge', f'account hung; {why}',
                            failures, state)
        return Decision('observe', f'reload cooldown ({why})', failures, state)
    if reload_count >= int(cfg['reload_max_per_day']):
        return Decision('alert', 'reload budget exhausted; manual restart needed',
                        failures, state)

    state['reload_count'] = reload_count + 1
    state['last_reload_ts'] = now_ts
    return Decision('reload', 'account query hung; scheduling reload_deployment',
                    failures, state)


def should_restart_bridge(prev: dict, now_ts: float,
                          cfg: dict | None = None) -> tuple[bool, str, bool]:
    """reload 救不回来时，是否该重启伴生桥（纯函数）。

    返回 ``(allowed, reason, storm)``。``storm=True`` 表示 30 分钟内已重启太多次，
    **自动重启已经救不回来**：调用方必须停止重启并告警，交人工在 QMT 策略编辑器
    里停止/运行策略（再自动重启只会拉长账户空窗，并让状态键越积越大）。
    """
    cfg = {**DEFAULT_CONFIG, **(cfg or {})}
    since = float(prev.get('unresponsive_since') or 0.0)
    if since <= 0:
        return False, 'not unresponsive', False
    waited = now_ts - since
    threshold = float(cfg['bridge_restart_after_s'])
    if waited < threshold:
        return False, 'unresponsive %.0fs < %ds' % (waited, int(threshold)), False
    stamps = stability.parse_stamps(prev.get('bridge_restart_ts'))
    restart_cfg = stability.RestartConfig(
        base_backoff_s=float(cfg['bridge_restart_backoff_base_s']),
        max_backoff_s=float(cfg['bridge_restart_backoff_max_s']),
        hourly_max=int(cfg['bridge_restart_max_per_hour']),
        storm_threshold=int(cfg['bridge_restart_storm_threshold']),
        storm_window_s=float(cfg['bridge_restart_storm_window_s']),
        stamp_keep=int(cfg['bridge_restart_stamp_keep']),
        stamp_max_age_s=float(cfg['state_ttl_s']),
    )
    decision = stability.restart_decision(stamps, now_ts, restart_cfg)
    if not decision.allowed:
        return False, decision.reason, bool(decision.storm)
    return True, 'unresponsive %.0fs' % waited, False


# ---------------------------------------------------------------------------
# I/O（Windows）
# ---------------------------------------------------------------------------
def load_config(path: str = CONFIG_PATH) -> dict:
    """读 bridge_config.json（与伴生桥同一份）：账户/管道名/Redis 地址单一来源。"""
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(path, encoding='utf-8') as fh:
            user = json.load(fh)
    except (OSError, ValueError):
        return cfg
    redis_cfg = user.get('redis') or {}
    if isinstance(redis_cfg, dict):
        cfg['redis_host'] = redis_cfg.get('host') or cfg['redis_host']
        cfg['redis_port'] = redis_cfg.get('port') or cfg['redis_port']
        db = redis_cfg.get('db')
        cfg['redis_db'] = cfg['redis_db'] if db is None else db
    pipe_cfg = user.get('pipe') or {}
    if isinstance(pipe_cfg, dict) and pipe_cfg.get('name'):
        cfg['pipe_name'] = str(pipe_cfg['name'])
    wd_cfg = user.get('watchdog') or {}
    if isinstance(wd_cfg, dict):
        cfg.update({k: v for k, v in wd_cfg.items() if k in DEFAULT_CONFIG})
    cfg['account_id'] = str(user.get('account_id') or cfg['account_id'])
    return cfg


def _connect_redis(cfg: dict):
    import redis  # noqa: PLC0415

    return redis.Redis(
        host=cfg.get('redis_host') or '127.0.0.1',
        port=int(cfg.get('redis_port') or 6379),
        db=int(cfg.get('redis_db') or 5),
        socket_timeout=5,
        socket_connect_timeout=5,
    )


def _build_transport(cfg: dict):
    sys.path.insert(0, os.environ.get(
        'QMT_VENV_SITE_PACKAGES', r'C:\xmt\venv\Lib\site-packages'))
    from bigqmt_signal_trader.transports.pipe_transport import (  # noqa: PLC0415
        NamedPipeTransport,
    )

    return NamedPipeTransport(
        account_id=str(cfg['account_id']),
        pipe_name=str(cfg.get('pipe_name') or 'bigqmt_rpc'),
        connect_timeout_seconds=3.0,
    )


def _call(transport, method: str, params: dict | None, timeout_s: float):
    """发一个 RPC；成功返回 data，失败返回 (None, 错误文本)。"""
    req_id = f'wd-{int(time.time() * 1000)}-{os.getpid()}'
    try:
        resp = transport.send_request(
            {'request_id': req_id, 'method': method, 'params': params or {}},
            timeout_seconds=float(timeout_s),
        )
    except Exception as exc:  # noqa: BLE001 - 超时/断管都按失败处理
        return None, f'{type(exc).__name__}: {exc}'
    if not isinstance(resp, dict) or not resp.get('ok', False):
        return None, str((resp or {}).get('error') or 'rpc_failed')
    return resp.get('data'), ''


def probe_once(transport, cfg: dict) -> Probe:
    ping, ping_err = _call(transport, 'ping', {}, cfg['ping_timeout_s'])
    if ping is None:
        return Probe(reachable=False, account_ok=False, error=ping_err)
    quote_ready = (
        ping.get('quote_push_ready') if isinstance(ping, dict) else None
    )
    t0 = time.perf_counter()
    asset, asset_err = _call(transport, 'get_asset', {}, cfg['asset_timeout_s'])
    ms = (time.perf_counter() - t0) * 1000.0
    return Probe(reachable=True, account_ok=asset is not None,
                 error=asset_err, asset_ms=round(ms, 1),
                 quote_push_ready=quote_ready)


def _tap_state(redis_client) -> str:
    """读伴生桥的行情 Tap 状态（``qm:qmt:pipe:metrics.tap_state``）。

    reload_deployment 之后即使账户查询恢复，策略的 Tap 注册也可能已经丢了
    （2026-11-10 实测：`quote_tap_subscribe: rpc method is not allowed`）。
    这种情况不能判「已恢复」，否则下游看到的就是「账户正常但行情无推送」。
    """
    if redis_client is None:
        return ''
    try:
        raw = redis_client.hget(METRICS_KEY, 'tap_state')
    except Exception:  # noqa: BLE001 - 读不到不阻塞恢复判定
        return ''
    return raw.decode() if isinstance(raw, bytes) else str(raw or '')


def _load_state(redis_client) -> dict:
    try:
        raw = redis_client.hgetall(STATE_KEY) or {}
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for key, value in raw.items():
        k = key.decode() if isinstance(key, bytes) else key
        v = value.decode() if isinstance(value, bytes) else value
        out[k] = v
    for numeric in ('failures', 'last_reload_ts', 'reload_count'):
        try:
            out[numeric] = int(float(out.get(numeric) or 0))
        except (TypeError, ValueError):
            out[numeric] = 0
    out['last_reload_ts'] = float(out.get('last_reload_ts') or 0.0)
    return out


def _save_state(redis_client, decision: Decision, probe: Probe, cfg: dict) -> None:
    payload = {
        **{k: str(v) for k, v in decision.state.items()},
        'ts': str(int(time.time())),
        'action': decision.action,
        'reason': decision.reason,
        'reachable': '1' if probe.reachable else '0',
        'account_ok': '1' if probe.account_ok else '0',
        'asset_ms': str(probe.asset_ms),
        'quote_push_ready': (
            '' if probe.quote_push_ready is None
            else ('1' if probe.quote_push_ready else '0')),
        'last_error': probe.error[:200],
    }
    try:
        redis_client.hset(STATE_KEY, mapping=payload)
        redis_client.expire(STATE_KEY, int(cfg['state_ttl_s']))
    except Exception:  # noqa: BLE001
        pass


def _read_bridge_pid(cfg: dict) -> int:
    """读桥写出的精确 PID 文件，并校验命令行确实是同一脚本。"""
    path = str(cfg.get('bridge_pid_file') or '')
    if not path:
        return 0
    try:
        with open(path, encoding='utf-8') as fh:
            doc = json.load(fh)
        pid = int((doc or {}).get('pid') or 0)
    except (OSError, ValueError, TypeError):
        return 0
    if pid <= 0:
        return 0
    try:
        import psutil  # noqa: PLC0415

        proc = psutil.Process(pid)
        cmdline = ' '.join(proc.cmdline())
    except Exception:  # noqa: BLE001 - 进程不在/无 psutil
        return 0
    expected = os.path.normcase(os.path.abspath(
        str(cfg.get('bridge_script') or '')))
    actual = os.path.normcase(cmdline)
    if expected and expected not in actual and 'pipe_redis_bridge' not in actual:
        return 0
    return pid


def _kill_pid(pid: int) -> bool:
    try:
        import psutil  # noqa: PLC0415

        psutil.Process(pid).kill()
        return True
    except Exception:  # noqa: BLE001 - 没有 psutil 走 taskkill
        try:
            import subprocess  # noqa: PLC0415

            subprocess.run(['taskkill', '/F', '/PID', str(pid)],
                           capture_output=True, timeout=10)
            return True
        except Exception:  # noqa: BLE001
            return False


def _restart_bridge(cfg: dict) -> bool:
    """杀掉伴生桥并脱离本会话重新拉起。成功返回 True。

    只动 **PID 文件指向的那个进程**（并校验命令行是同一脚本）；PID 文件缺失
    时才退回精确脚本路径扫描。绝不按 ``pipe_redis_bridge`` 子串扫杀——容器/
    桌面里同名的 python.exe 不止一个，子串匹配会误杀别的进程。
    """
    import subprocess  # noqa: PLC0415

    killed = False
    pid = _read_bridge_pid(cfg)
    if pid:
        killed = _kill_pid(pid)
    if not killed:
        try:
            import psutil  # noqa: PLC0415

            expected = os.path.normcase(os.path.abspath(
                str(cfg.get('bridge_script') or '')))
            for proc in psutil.process_iter(['pid', 'cmdline']):
                try:
                    cmdline = proc.info.get('cmdline') or []
                except Exception:  # noqa: BLE001
                    continue
                if any(
                    expected
                    and os.path.normcase(os.path.abspath(str(part))) == expected
                    for part in cmdline
                ):
                    proc.kill()
                    killed = True
        except Exception:  # noqa: BLE001 - 没有 psutil 就退回 wmic/taskkill
            expected = str(cfg.get('bridge_script') or '')
            if not expected:
                return False
            try:
                out = subprocess.run(
                    ['wmic', 'process', 'where', "name='python.exe'", 'get',
                     'ProcessId,CommandLine', '/format:csv'],
                    capture_output=True, text=True, timeout=15).stdout
                for line in out.splitlines():
                    if not expected or expected.lower() not in line.lower():
                        continue
                    pid_text = line.rstrip().split(',')[-1].strip()
                    if pid_text.isdigit():
                        subprocess.run(['taskkill', '/F', '/PID', pid_text],
                                       capture_output=True, timeout=10)
                        killed = True
            except Exception:  # noqa: BLE001
                return False
    if not killed:
        # 桥本来就没在跑：等价于需要拉起，继续。
        pass
    time.sleep(2)
    flags = 0
    for name in ('DETACHED_PROCESS', 'CREATE_NEW_PROCESS_GROUP'):
        flags |= getattr(subprocess, name, 0)
    try:
        subprocess.Popen(
            ['cmd.exe', '/c', str(cfg['bridge_start_cmd'])],
            creationflags=flags, close_fds=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        return False
    return True


def _with_timeout(fn, seconds: float):
    """在守护线程里跑 fn，超时返回 (None, True)。

    管道的同步 ReadFile 在句柄楔死时，transport 自带的 watchdog 定时器可能
    取消不掉（2026-11-06 现场：看门狗进程卡在 reload 调用上 8 分钟，计划任务
    一直是 Running，后续每分钟触发全被 IgnoreNew 吞掉——自愈彻底失效）。
    线程超时后主流程继续走「重启桥」，卡住的线程随进程退出。
    """
    result: dict = {}

    def _run():
        try:
            result["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(float(seconds))
    if thread.is_alive():
        return None, True
    return result.get("value"), False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='QMT 策略交易查询看门狗')
    parser.add_argument('--config', default=CONFIG_PATH)
    parser.add_argument('--dry-run', action='store_true', help='只探测不动作')
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if not cfg.get('enabled', True):
        print('watchdog disabled')
        return 0
    if not cfg['account_id']:
        print('watchdog: account_id missing', file=sys.stderr)
        return 2

    transport = _build_transport(cfg)
    probe, probe_hung = _with_timeout(lambda: probe_once(transport, cfg), 20.0)
    if probe_hung or probe is None:
        # 探测都卡住：进程多半还活着，是管道楔死——按「账户不可用」推进重启。
        probe = Probe(reachable=True, account_ok=False,
                      error='probe timeout (pipe wedged)')

    queue_has_orders = False
    redis_client = None
    sig_items: list = []
    try:
        redis_client = _connect_redis(cfg)
        items = list(
            redis_client.lrange(QUEUE_KEY_TMPL % cfg['account_id'], 0, -1) or []
        )
        try:
            inflight_items = [
                *redis_client.hgetall(
                    INFLIGHT_KEY_TMPL % cfg['account_id']).values(),
                *redis_client.lrange(
                    PROCESSING_KEY_TMPL % cfg['account_id'], 0, -1),
            ]
        except Exception:  # noqa: BLE001 - 单独读失败不影响主判定
            inflight_items = []
        sig_items = [*items, *inflight_items]
        queue_has_orders = (
            queue_has_order_requests(items)
            or redis_has_order_intent(redis_client, cfg['account_id'])
        )
    except Exception as exc:  # noqa: BLE001 - 读不到队列按有单处理（fail-closed）
        queue_has_orders = True
        print(f'watchdog: queue check failed ({exc}); treating as order-in-flight',
              file=sys.stderr)

    prev = _load_state(redis_client) if redis_client is not None else {}
    now_ts = time.time()
    # 在途记录签名计时：同一批卡死记录已持续多久（stale 兜底用）。
    sig = (
        hashlib.sha1(
            '\n'.join(sorted(str(x) for x in sig_items)).encode(
                'utf-8', 'replace')
        ).hexdigest()
        if sig_items
        else ''
    )
    if sig and prev.get('inflight_sig') == sig:
        first_seen_ts = float(prev.get('inflight_first_seen_ts') or now_ts)
    elif sig:
        first_seen_ts = now_ts
    else:
        first_seen_ts = 0.0
    inflight_age_s = (now_ts - first_seen_ts) if sig else 0.0
    decision = evaluate(prev, probe, now_ts=now_ts,
                        queue_has_orders=queue_has_orders, cfg=cfg,
                        inflight_age_s=inflight_age_s)
    decision.state['inflight_sig'] = sig
    decision.state['inflight_first_seen_ts'] = first_seen_ts

    stamp = time.strftime('%Y-%m-%d %H:%M:%S')
    print(f'{stamp} action={decision.action} reason={decision.reason} '
          f'reachable={probe.reachable} account_ok={probe.account_ok} '
          f'asset_ms={probe.asset_ms} quote_push={probe.quote_push_ready} '
          f'err={probe.error[:120]}')

    def _restart_or_alert(dec: Decision, why: str) -> Decision:
        """先尝试重启伴生桥（断管道解锁策略），失败才降级为人工告警。"""
        if args.dry_run:
            return Decision('alert', f'{why}; dry-run, no action',
                            dec.failures, dec.state)
        if queue_has_orders:
            return Decision('alert', f'{why}; order rpc in flight, bridge restart '
                            'deferred - check manually', dec.failures, dec.state)
        allowed, reason, storm = should_restart_bridge(
            dec.state, time.time(), cfg)
        if storm:
            return Decision(
                'alert',
                f'{why}; {reason} - restart the strategy in QMT strategy editor',
                dec.failures,
                dec.state,
            )
        if not allowed:
            return Decision('alert', f'{why}; bridge restart skipped ({reason}) - '
                            'restart the strategy in QMT strategy editor',
                            dec.failures, dec.state)
        restart_cfg = stability.RestartConfig(
            base_backoff_s=float(cfg['bridge_restart_backoff_base_s']),
            max_backoff_s=float(cfg['bridge_restart_backoff_max_s']),
            hourly_max=int(cfg['bridge_restart_max_per_hour']),
            storm_threshold=int(cfg['bridge_restart_storm_threshold']),
            storm_window_s=float(cfg['bridge_restart_storm_window_s']),
            stamp_keep=int(cfg['bridge_restart_stamp_keep']),
            stamp_max_age_s=float(cfg['state_ttl_s']),
        )
        stamps = stability.append_stamp(
            stability.parse_stamps(dec.state.get('bridge_restart_ts')),
            time.time(),
            restart_cfg,
        )
        dec.state['bridge_restart_ts'] = ','.join(str(int(x)) for x in stamps)
        started = _restart_bridge(cfg)
        print(f'{stamp} BRIDGE RESTART started={started}')
        if not started:
            return Decision('alert', f'{why}; bridge restart failed to start',
                            dec.failures, dec.state)
        time.sleep(float(cfg['bridge_restart_wait_s']))
        after = probe_once(transport, cfg)
        print(f'{stamp} after bridge restart: account_ok={after.account_ok} '
              f'ms={after.asset_ms} err={after.error[:120]}')
        if after.account_ok:
            tap = _tap_state(redis_client)
            dec.state['tap_state'] = tap
            dec.state['unresponsive_since'] = 0.0
            dec.state['failures'] = 0
            if tap and tap != 'on':
                return Decision(
                    'alert', 'account recovered but quote tap is down '
                    f'(tap_state={tap}); restart the strategy in QMT strategy '
                    'editor to reinstall the tap', 0, dec.state)
            return Decision('ok', 'account query ok after bridge restart', 0,
                            dec.state)
        return Decision('alert', f'{why}; bridge restarted but account still hung '
                        f'({after.error}) - restart the strategy in QMT strategy '
                        'editor', dec.failures, dec.state)

    if decision.action == 'restart_bridge_stale' and not args.dry_run:
        archived = archive_inflight_records(
            redis_client, cfg['account_id'], now_ts=now_ts)
        print(f'{stamp} STALE IN-FLIGHT archived={archived}')
        if archived < 0:
            decision = Decision(
                'alert',
                'stale in-flight archive failed; manual cleanup required',
                decision.failures, decision.state)
        else:
            # 记录已归档：队列层面视为无在途单，解锁重启路径。
            queue_has_orders = False
            decision.state['inflight_sig'] = ''
            decision.state['inflight_first_seen_ts'] = 0.0
            decision = _restart_or_alert(decision, decision.reason)
        print(f'{stamp} {decision.action.upper()} {decision.reason}')
    elif decision.action == 'reload' and not args.dry_run:
        data, err = _with_timeout(
            lambda: _call(transport, 'reload_deployment', {},
                          cfg['reload_timeout_s']),
            float(cfg['reload_timeout_s']) + 10.0)
        if data is None and err is None:
            err = 'reload_deployment timed out (pipe wedged)'
        if data is None:
            # 主线程已经连 reload 都处理不了：先试重启桥，再降级人工。
            decision = _restart_or_alert(
                decision, f'reload_deployment failed ({err})')
            print(f'{stamp} {decision.action.upper()} {decision.reason}')
        else:
            time.sleep(float(cfg['post_reload_wait_s']))
            after = probe_once(transport, cfg)
            print(f'{stamp} reload scheduled={data} after_ok={after.account_ok} '
                  f'after_ms={after.asset_ms}')
            if not after.account_ok:
                decision = _restart_or_alert(
                    decision, f'reload did not recover account queries ({after.error})')
                print(f'{stamp} {decision.action.upper()} {decision.reason}')
            else:
                tap = _tap_state(redis_client)
                decision.state['tap_state'] = tap
                if tap and tap != 'on':
                    # reload 换掉了策略运行态但没重跑 init：账户回来了、Tap 没了。
                    # 这一步只有 QMT 编辑器里的「停止 → 运行」能补，继续自动
                    # reload 只会多丢一次，直接告警收口。
                    decision = Decision(
                        'alert', 'reload recovered account queries but lost the '
                        f'quote tap (tap_state={tap}); restart the strategy in '
                        'QMT strategy editor', decision.failures, decision.state)
                    print(f'{stamp} {decision.action.upper()} {decision.reason}')
    elif decision.action == 'restart_bridge' and not args.dry_run:
        decision = _restart_or_alert(decision, decision.reason)
        print(f'{stamp} {decision.action.upper()} {decision.reason}')
    elif decision.action == 'alert' and float(decision.state.get('unresponsive_since') or 0):
        # reload 预算耗尽等场景：桥重启仍是可用的恢复手段。
        decision = _restart_or_alert(decision, decision.reason)
        print(f'{stamp} {decision.action.upper()} {decision.reason}')

    if redis_client is not None:
        _save_state(redis_client, decision, probe, cfg)
    return 0 if decision.action in ('ok', 'observe') else 3


if __name__ == '__main__':
    sys.exit(main())
