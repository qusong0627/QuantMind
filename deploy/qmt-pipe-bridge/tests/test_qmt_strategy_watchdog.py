"""qmt_strategy_watchdog 单测（纯函数 + 假 transport，无 Windows 依赖）。

背景：QMT 策略主线程被交易查询挂住时，ping/行情仍正常（后台线程），
只有 get_asset/query_orders 这类 adjust 线程方法超时。看门狗的判定逻辑
必须能区分「整体不可达」与「假活」，并且绝不在有在途委托时 reload。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / 'qmt_strategy_watchdog.py'
_spec = importlib.util.spec_from_file_location('qmt_strategy_watchdog', _MODULE_PATH)
wd = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = wd  # dataclass 解析注解需要模块已注册
_spec.loader.exec_module(wd)


def _ts(hour: int, minute: int, *, day: int = 6) -> float:
    """2026-11-06 是周五；用本地墙钟构造时间戳（函数本身按 localtime 判断）。"""
    return time.mktime((2026, 11, day, hour, minute, 0, 0, 0, -1))


def _probe(reachable=True, account_ok=True, error=''):
    return wd.Probe(reachable=reachable, account_ok=account_ok, error=error)


class FakeTransport:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def send_request(self, req, timeout_seconds):
        self.calls.append((req.get('method'), timeout_seconds))
        result = self.responses.get(req.get('method'))
        if isinstance(result, Exception):
            raise result
        return result


# --------------------------------------------------------------------------
# 判定：什么时候 reload / 什么时候只观察
# --------------------------------------------------------------------------
def test_ok_resets_failures():
    prev = {'failures': 3, 'reload_count': 1, 'day': time.strftime('%Y%m%d')}
    d = wd.evaluate(prev, _probe(), now_ts=_ts(10, 0), queue_has_orders=False)
    assert d.action == 'ok'
    assert d.failures == 0


def test_first_timeout_only_observes():
    d = wd.evaluate({}, _probe(account_ok=False), now_ts=_ts(10, 0),
                    queue_has_orders=False)
    assert d.action == 'observe'
    assert d.failures == 1


def test_threshold_timeouts_wait_for_bridge_restart_window():
    """默认自愈顺序：先等满 bridge_restart_after_s，优先重启伴生桥（不丢 Tap）。"""
    prev = {'failures': 1, 'day': time.strftime('%Y%m%d')}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=_ts(10, 0),
                    queue_has_orders=False)
    assert d.action == 'observe'
    assert 'bridge restart window' in d.reason
    assert d.failures == 2


def test_bridge_restart_preferred_after_window():
    now = _ts(10, 2)
    prev = {'failures': 3, 'day': time.strftime('%Y%m%d'),
            'unresponsive_since': now - 61}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=now,
                    queue_has_orders=False)
    assert d.action == 'restart_bridge'


def test_reload_used_when_bridge_budget_exhausted():
    now = _ts(10, 2)
    stamps = ','.join(str(int(now - 60 * i)) for i in range(1, 7))
    prev = {'failures': 3, 'day': time.strftime('%Y%m%d'),
            'unresponsive_since': now - 120, 'bridge_restart_ts': stamps}
    # 关掉风暴判定，单独验证「小时预算耗尽 → 退回 reload」这条旧路径
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=now,
                    queue_has_orders=False,
                    cfg={'bridge_restart_storm_threshold': 99})
    assert d.action == 'reload'


def test_threshold_timeouts_schedule_reload_in_legacy_order():
    prev = {'failures': 1, 'day': time.strftime('%Y%m%d')}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=_ts(10, 0),
                    queue_has_orders=False, cfg={'prefer_bridge_restart': False})
    assert d.action == 'reload'
    assert d.failures == 2
    assert d.state['reload_count'] == 1
    assert d.state['last_reload_ts'] == _ts(10, 0)


def test_order_in_flight_blocks_reload():
    prev = {'failures': 1, 'day': time.strftime('%Y%m%d')}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=_ts(10, 0),
                    queue_has_orders=True)
    assert d.action == 'observe'
    assert 'order' in d.reason


def test_cooldown_blocks_second_reload():
    now = _ts(10, 30)
    prev = {'failures': 3, 'day': time.strftime('%Y%m%d'),
            'last_reload_ts': now - 60, 'reload_count': 1}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=now,
                    queue_has_orders=False,
                    cfg={'prefer_bridge_restart': False})
    assert d.action == 'observe'
    assert 'cooldown' in d.reason


def test_daily_budget_exhausted_alerts():
    prev = {'failures': 3, 'day': '20261106',
            'last_reload_ts': 0, 'reload_count': 3}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=_ts(10, 0),
                    queue_has_orders=False,
                    cfg={'prefer_bridge_restart': False})
    assert d.action == 'alert'
    assert 'manual restart' in d.reason


def test_no_reload_outside_trading_hours():
    d = wd.evaluate({'failures': 1, 'day': time.strftime('%Y%m%d')},
                    _probe(account_ok=False), now_ts=_ts(8, 0),
                    queue_has_orders=False)
    assert d.action == 'observe'


def test_ping_failure_is_unreachable_alert_not_reload():
    now = _ts(10, 0)
    d = wd.evaluate({}, _probe(reachable=False, account_ok=False),
                    now_ts=now, queue_has_orders=False)
    assert d.action == 'alert'
    assert 'unreachable' in d.reason
    # 交易时段内 ping 不通也要记时间戳：main 的 alert 分支靠它触发桥重启
    assert d.state['unresponsive_since'] == now
    ok, why, storm = wd.should_restart_bridge(
        {**d.state, 'bridge_restart_ts': ''}, now + 61)
    assert ok, why
    assert storm is False


def test_ping_failure_outside_hours_does_not_arm_bridge_restart():
    d = wd.evaluate({}, _probe(reachable=False, account_ok=False),
                    now_ts=_ts(20, 0), queue_has_orders=False)
    assert d.action == 'alert'
    assert d.state['unresponsive_since'] == 0.0


def test_new_day_resets_reload_budget():
    prev = {'failures': 3, 'day': '20261105', 'last_reload_ts': 0,
            'reload_count': 3}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=_ts(10, 0),
                    queue_has_orders=False,
                    cfg={'prefer_bridge_restart': False})
    assert d.action == 'reload'
    assert d.state['reload_count'] == 1


# --------------------------------------------------------------------------
# 交易时段边界
# --------------------------------------------------------------------------
@pytest.mark.parametrize('hour,minute,expected', [
    (9, 14, False), (9, 15, True), (11, 35, True), (11, 36, False),
    (12, 55, True), (15, 10, True), (15, 11, False),
])
def test_trading_window_boundaries(hour, minute, expected):
    assert wd.in_trading_window(_ts(hour, minute)) is expected


def test_trading_window_closed_on_weekend():
    # 2026-11-07 是周六
    assert wd.in_trading_window(_ts(10, 0, day=7)) is False


# --------------------------------------------------------------------------
# 队列解码（fail-closed）
# --------------------------------------------------------------------------
def test_queue_without_orders():
    assert wd.queue_has_order_requests(
        [], decode_payload=lambda raw: raw) is False


def test_queue_detects_order_method():
    payload = '{"method":"order_stock","params":{}}'
    assert wd.queue_has_order_requests([payload], decode_payload=lambda raw: raw)


def test_queue_ignores_read_only_methods():
    payload = '{"method":"query_stock_positions","params":{}}'
    assert not wd.queue_has_order_requests([payload], decode_payload=lambda raw: raw)


def test_queue_detects_write_aliases():
    for method in ('order_stock_async', 'order_stock_batch',
                   'cancel_order_stock_sysid'):
        payload = json.dumps({'method': method, 'params': {}})
        assert wd.queue_has_order_requests([payload], decode_payload=lambda raw: raw)


def test_inflight_records_detect_unresolved_only():
    assert wd.inflight_records_have_orders(
        [json.dumps({'state': 'unknown'})]
    ) is True
    assert wd.inflight_records_have_orders(
        [json.dumps({'state': 'inflight'})]
    ) is True
    assert wd.inflight_records_have_orders(
        [json.dumps({'state': 'done'})]
    ) is False


class _IntentRedis:
    def __init__(self, *, inflight=None, processing=None):
        self._inflight = list(inflight or [])
        self._processing = list(processing or [])

    def hvals(self, key):
        return self._inflight

    def lrange(self, key, start, end):
        return self._processing


def test_redis_order_intent_checks_processing_and_inflight():
    order = json.dumps({'method': 'order_stock', 'params': {}})
    identity = lambda raw: raw  # noqa: E731
    assert wd.redis_has_order_intent(
        _IntentRedis(processing=[order]), '40327478', decode_payload=identity
    ) is True
    assert wd.redis_has_order_intent(
        _IntentRedis(inflight=[json.dumps({'state': 'unknown'})]), '40327478',
        decode_payload=identity,
    ) is True
    read = json.dumps({'method': 'get_asset', 'params': {}})
    assert wd.redis_has_order_intent(
        _IntentRedis(processing=[read]), '40327478', decode_payload=identity
    ) is False


def test_undecodable_item_counts_as_order():
    assert wd.queue_has_order_requests(['not-json'], decode_payload=lambda raw: raw)


# --------------------------------------------------------------------------
# 探测：区分「整体不可达」与「假活」
# --------------------------------------------------------------------------
def test_probe_ping_timeout_marks_unreachable():
    transport = FakeTransport({'ping': TimeoutError('pipe timeout')})
    probe = wd.probe_once(transport, {**wd.DEFAULT_CONFIG})
    assert probe.reachable is False
    assert probe.account_ok is False


def test_probe_ping_ok_asset_timeout_is_fake_alive():
    transport = FakeTransport({
        'ping': {'ok': True, 'data': {'pong': True}},
        'get_asset': TimeoutError('named pipe rpc timeout'),
    })
    probe = wd.probe_once(transport, {**wd.DEFAULT_CONFIG})
    assert probe.reachable is True
    assert probe.account_ok is False
    assert 'timeout' in probe.error.lower()


def test_probe_account_ok():
    transport = FakeTransport({
        'ping': {'ok': True, 'data': {'pong': True}},
        'get_asset': {'ok': True, 'data': {'cash': 1.0}},
    })
    probe = wd.probe_once(transport, {**wd.DEFAULT_CONFIG})
    assert probe.reachable and probe.account_ok


# --------------------------------------------------------------------------
# 配置：与伴生桥共用同一份 bridge_config.json
# --------------------------------------------------------------------------
def test_load_config_maps_bridge_config(tmp_path):
    path = tmp_path / 'bridge_config.json'
    path.write_text(json.dumps({
        'account_id': '40327478',
        'redis': {'host': '192.168.31.68', 'port': 6390, 'db': 5},
        'pipe': {'name': 'bigqmt_rpc'},
        'watchdog': {'fail_threshold': 3, 'reload_max_per_day': 5},
    }), encoding='utf-8')
    cfg = wd.load_config(str(path))
    assert cfg['account_id'] == '40327478'
    assert cfg['redis_host'] == '192.168.31.68'
    assert cfg['redis_port'] == 6390
    assert cfg['redis_db'] == 5
    assert cfg['fail_threshold'] == 3
    assert cfg['reload_max_per_day'] == 5


def test_load_config_missing_file_uses_defaults(tmp_path):
    cfg = wd.load_config(str(tmp_path / 'nope.json'))
    assert cfg['fail_threshold'] == wd.DEFAULT_CONFIG['fail_threshold']
    assert cfg['enabled'] is True
    assert cfg['prefer_bridge_restart'] is True


class _FakeRedis:
    def __init__(self, mapping):
        self.mapping = mapping

    def hget(self, key, field):
        return self.mapping.get((key, field))


def test_tap_state_reads_pipe_metrics():
    assert wd._tap_state(None) == ''
    assert wd._tap_state(
        _FakeRedis({(wd.METRICS_KEY, 'tap_state'): b'on'})) == 'on'
    assert wd._tap_state(_FakeRedis({})) == ''



# --------------------------------------------------------------------------
# 桥重启判定（reload 救不回来时的最后自愈手段）
# --------------------------------------------------------------------------
def test_should_restart_bridge_requires_threshold():
    cfg = {'bridge_restart_after_s': 180, 'bridge_restart_max_per_hour': 2}
    now = 1000.0
    ok, _, _ = wd.should_restart_bridge({'unresponsive_since': now - 60}, now, cfg)
    assert ok is False
    ok, _, _ = wd.should_restart_bridge({'unresponsive_since': now - 200}, now, cfg)
    assert ok is True


def test_should_restart_bridge_hourly_budget():
    cfg = {'bridge_restart_after_s': 60, 'bridge_restart_max_per_hour': 2}
    now = 10000.0
    stamps = f'{int(now - 100)},{int(now - 200)}'
    ok, reason, _ = wd.should_restart_bridge(
        {'unresponsive_since': now - 300, 'bridge_restart_ts': stamps}, now, cfg)
    assert ok is False
    assert 'budget' in reason
    # 一小时以前的记录不计入
    ok, _, _ = wd.should_restart_bridge(
        {'unresponsive_since': now - 300, 'bridge_restart_ts': str(int(now - 4000))},
        now, cfg)
    assert ok is True


def test_should_restart_bridge_storm_stops_auto_restart():
    """30 分钟内多次重启 = 自动重启已救不回来，必须停下来交人工。"""
    now = 10000.0
    stamps = ','.join(str(int(now - 60 * i)) for i in range(1, 5))
    ok, reason, storm = wd.should_restart_bridge(
        {'unresponsive_since': now - 300, 'bridge_restart_ts': stamps}, now)
    assert ok is False
    assert storm is True
    assert 'storm' in reason


def test_evaluate_restart_storm_returns_manual_alert():
    now = _ts(10, 2)
    stamps = ','.join(str(int(now - 60 * i)) for i in range(1, 5))
    d = wd.evaluate(
        {'failures': 3, 'day': time.strftime('%Y%m%d'),
         'unresponsive_since': now - 120, 'bridge_restart_ts': stamps},
        _probe(account_ok=False), now_ts=now, queue_has_orders=False)
    assert d.action == 'alert'
    assert 'storm' in d.reason


def test_evaluate_caps_restart_stamps_in_state():
    now = _ts(10, 2)
    stamps = ','.join(str(int(now - i)) for i in range(1, 101))
    d = wd.evaluate(
        {'failures': 3, 'day': time.strftime('%Y%m%d'),
         'unresponsive_since': now - 120, 'bridge_restart_ts': stamps},
        _probe(account_ok=False), now_ts=now, queue_has_orders=False)
    assert len(str(d.state['bridge_restart_ts']).split(',')) <= 50


def test_should_restart_bridge_not_when_healthy():
    ok, reason, storm = wd.should_restart_bridge({}, 1000.0)
    assert ok is False
    assert 'not unresponsive' in reason
    assert storm is False


def test_evaluate_tracks_unresponsive_since():
    now = _ts(10, 0)
    d = wd.evaluate({'failures': 1, 'day': time.strftime('%Y%m%d')},
                    _probe(account_ok=False), now_ts=now, queue_has_orders=False)
    assert d.state['unresponsive_since'] == now
    d2 = wd.evaluate(
        {'failures': 3, 'unresponsive_since': now, 'day': time.strftime('%Y%m%d')},
        _probe(account_ok=True), now_ts=now + 10, queue_has_orders=False)
    assert d2.state['unresponsive_since'] == 0.0


def test_probe_once_records_quote_push_ready():
    class _Transport:
        def __init__(self, ping_data):
            self.ping_data = ping_data

        def send_request(self, req, timeout_seconds):
            if req['method'] == 'ping':
                return {'ok': True, 'data': self.ping_data}
            return {'ok': True, 'data': {'cash': 1}}

    cfg = dict(wd.DEFAULT_CONFIG)
    p = wd.probe_once(_Transport({'pong': True, 'quote_push_ready': False}), cfg)
    assert p.reachable is True and p.account_ok is True
    assert p.quote_push_ready is False
    p2 = wd.probe_once(_Transport({'pong': True}), cfg)
    assert p2.quote_push_ready is None  # 旧版 ping 没这个字段


# --------------------------------------------------------------------------
# 管道调用线程超时（2026-11-06：看门狗自己卡死 8 分钟，任务被 IgnoreNew 吞掉）
# --------------------------------------------------------------------------
def test_with_timeout_returns_value():
    value, hung = wd._with_timeout(lambda: 42, 1.0)
    assert value == 42 and hung is False


def test_with_timeout_gives_up_on_hang():
    import time as _time

    start = _time.time()
    value, hung = wd._with_timeout(lambda: _time.sleep(5), 0.2)
    assert hung is True and value is None
    assert _time.time() - start < 2.0


# --------------------------------------------------------------------------
# 在途订单超时兜底（2026-11-30 实盘：16 笔超时单把看门狗锁进永久 defer）
# --------------------------------------------------------------------------
def test_stale_inflight_forces_restart_instead_of_eternal_defer():
    """在途记录持续超过 order_inflight_stale_s → 归档并强制重启，不再无限 defer。

    2026-11-30 现场：压测 16 笔委托超时（ORDER_RESULT_UNKNOWN），processing/
    inflight 记录永不消失 → queue_has_orders 恒真 → 看门狗 20 分钟只 observe，
    账户查询通道瘫死无法自愈（最后人工清记录才恢复）。"""
    now = _ts(10, 10)
    prev = {'failures': 3, 'day': time.strftime('%Y%m%d'),
            'unresponsive_since': now - 400}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=now,
                    queue_has_orders=True, inflight_age_s=400)
    assert d.action == 'restart_bridge_stale'
    assert 'stale' in d.reason


def test_fresh_inflight_still_defers():
    """未超时的在途单照旧 defer（防丢单优先，护栏不放松）。"""
    now = _ts(10, 10)
    prev = {'failures': 3, 'day': time.strftime('%Y%m%d'),
            'unresponsive_since': now - 400}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=now,
                    queue_has_orders=True, inflight_age_s=30)
    assert d.action == 'observe'
    assert 'reload deferred' in d.reason


def test_stale_threshold_configurable():
    now = _ts(10, 10)
    prev = {'failures': 3, 'day': time.strftime('%Y%m%d'),
            'unresponsive_since': now - 400}
    d = wd.evaluate(prev, _probe(account_ok=False), now_ts=now,
                    queue_has_orders=True, inflight_age_s=100,
                    cfg={'order_inflight_stale_s': 90})
    assert d.action == 'restart_bridge_stale'


class _StaleFakeRedis:
    def __init__(self):
        self.processing = ['b64s:p1', 'b64s:p2']
        self.inflight = {'req-1': 'b64s:i1'}
        self.hashed = {}
        self.deleted = []

    def lrange(self, key, start, end):
        return list(self.processing)

    def hgetall(self, key):
        return dict(self.inflight)

    def hset(self, key, mapping=None, **kw):
        self.hashed.setdefault(key, {}).update(mapping or {})

    def delete(self, *keys):
        self.deleted.extend(keys)


def test_archive_stale_inflight_moves_to_audit_and_clears(monkeypatch):
    """归档 = 受控豁免：记录进审计 hash 后清除，不丢审计链。"""
    fake = _StaleFakeRedis()
    monkeypatch.setattr(wd, 'decode_rpc_request_payload',
                        lambda raw: json.dumps(
                            {'request_id': 'r-' + raw[-2:], 'method': 'order',
                             'params': {'remark': 'x'}}), raising=False)
    n = wd.archive_inflight_records(fake, '40327478', now_ts=_ts(10, 10))
    assert n == 3
    audit = fake.hashed['qm:qmt:watchdog:stale_inflight:40327478']
    assert len(audit) == 3
    assert set(fake.deleted) == {
        'bigqmt:rpc:processing:40327478',
        'qm:qmt:pipe:inflight:40327478',
    }
