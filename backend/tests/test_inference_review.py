import asyncio
from datetime import datetime, timezone

import pytest

from backend.services.api.services import inference_review as review
from backend.services.stream.market_app.services import remote_redis_source

_REAL_FETCH_BENCHMARK = review._fetch_benchmark_quote


@pytest.fixture(autouse=True)
def no_external_benchmark(monkeypatch):
    async def unavailable(*args):
        return None
    monkeypatch.setattr(review, '_fetch_benchmark_quote', unavailable)


class NoQuotes:
    _client = None

    async def fetch_quotes(self, symbols, **kwargs):
        return []


def test_online_quantdb_enrichment_fills_missing_recent_daily_bars(monkeypatch):
    from datetime import date

    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}]
    history = {}
    index = {}

    def fake_day_map(dataset, day):
        if dataset == 'daily_forward':
            return {
                '600036.SH': {'open': 40.0, 'close': 41.0},
                '600519.SH': {'open': 1400.0, 'close': 1410.0},
            }
        if dataset == 'index_daily':
            return {'000300.SH': {'open': 4500.0, 'close': 4520.0}}
        return {}

    monkeypatch.setattr(review, '_online_day_map', fake_day_map)
    review._enrich_history_from_online(
        stocks,
        history,
        index,
        '000300.SH',
        date(2026, 12, 28),
        date(2026, 12, 31),
        '2026-12-28',
        False,
    )
    assert sorted(history['600036.SH']) == [
        '2026-12-28', '2026-12-29', '2026-12-30', '2026-12-31',
    ]
    assert history['600519.SH']['2026-12-31']['close'] == 1410.0
    assert sorted(index) == [
        '2026-12-28', '2026-12-29', '2026-12-30', '2026-12-31',
    ]
    assert index['2026-12-28']['open'] == 4500.0


def test_historical_equal_weights_and_missing_quotes(monkeypatch):
    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}]
    history = {
        '600036.SH': {'2026-01-02': {'open': 10, 'close': 11}, '2026-01-05': {'open': 11, 'close': 12}},
        '600519.SH': {'2026-01-02': {'open': 20, 'close': 18}},
    }
    index = {'2026-01-02': {'open': 100, 'close': 102}, '2026-01-05': {'open': 102, 'close': 103}}
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, index, 2))
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-01-02'}}, 10, True, '000300.SH'))
    assert data['days'][0]['cumulative'] == pytest.approx(0)
    assert data['days'][1]['cumulative'] is None
    assert data['days'][1]['coverage'] == 1
    assert data['days'][1]['benchmark'] == pytest.approx(3)
    assert data['benchmark_start'] == 100
    assert data['unknown_st'] == 2


def test_live_target_day_uses_open_and_never_renormalizes_partial(monkeypatch):
    today = datetime.now(review._TZ).date().isoformat()
    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}]
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, {}, {}, 0))
    class PartialQuotes:
        _client = None
        async def fetch_quotes(self, symbols, **kwargs):
            return [{'symbol': '600036.SH', 'timestamp': datetime.now(timezone.utc),
                     'is_stale': False, 'open_price': 10, 'current_price': 11, 'close_price': 9}]
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', PartialQuotes)
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {'600036.SH': 4.5})
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': today}}, 10, True, '000300.SH'))
    assert data['stocks'][0]['cumulative'] == pytest.approx(10)
    assert data['stocks'][0]['start'] == pytest.approx(5)
    assert data['stocks'][0]['latest'] == pytest.approx(5.5)
    assert data['days'][0]['cumulative'] is None
    assert data['days'][0]['coverage'] == 1


def test_series_quotes_retains_last_quote_but_rejects_future():
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo('Asia/Shanghai')
    now = datetime(2026, 11, 6, 16, 30, tzinfo=tz)
    tail = datetime(2026, 11, 6, 14, 59, tzinfo=tz).timestamp()
    early = datetime(2026, 11, 6, 14, 0, tzinfo=tz).timestamp()
    future = datetime(2026, 11, 6, 16, 31, tzinfo=tz).timestamp()

    class Pipe:
        def __init__(self):
            self.keys = []
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        def zrevrange(self, key, *args, **kwargs):
            self.keys.append(key)
        async def execute(self):
            values = {'600036.SH': tail, '600519.SH': early, '300750.SZ': future}
            return [[(json.dumps({'price': 10, 'open': 9}), values[code])]
                    if (code := next((k for k in values if k in key), None)) else []
                    for key in self.keys]
    class Client:
        def pipeline(self, **kwargs):
            return Pipe()
    class Source:
        def _get_client(self):
            return Client()
    result = asyncio.run(review._series_quotes(Source(), ['600036.SH', '600519.SH', '300750.SZ'], now))
    assert set(result) == {'600036.SH', '600519.SH'}
    assert result['600036.SH']['kind'] == '最近行情估算'


def test_daily_change_available_without_start_price(monkeypatch):
    today = datetime.now(review._TZ).date().isoformat()
    monkeypatch.setattr(review, '_historical', lambda *args: ([{'code': '600036.SH'}], {}, {}, 0))
    class QuoteWithoutOpen:
        _client = None
        async def fetch_quotes(self, symbols, **kwargs):
            return [{'symbol': '600036.SH', 'timestamp': datetime.now(timezone.utc),
                     'is_stale': False, 'open_price': None, 'current_price': 11, 'close_price': 10}]
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', QuoteWithoutOpen)
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {'600036.SH': 5})
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': today}}, 10, True, '000300.SH'))
    assert data['stocks'][0]['daily'] == pytest.approx(10)
    assert data['stocks'][0]['cumulative'] is None


def test_today_partial_daily_uses_redis_only_for_missing_stocks(monkeypatch):
    from datetime import datetime, timezone
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 6, 14, 0, tzinfo=review._TZ).astimezone(tz or timezone.utc)
    now = FixedDateTime.now(timezone.utc)
    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}]
    history = {
        '600036.SH': {'2026-11-05': {'open': 10, 'close': 10}, '2026-11-06': {'open': 10, 'close': 12}},
        '600519.SH': {'2026-11-05': {'open': 20, 'close': 20}},
    }
    index = {'2026-11-05': {'open': 100, 'close': 101}, '2026-11-06': {'open': 101, 'close': 102}}
    monkeypatch.setattr(review, 'datetime', FixedDateTime)
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, index, 0))
    class Quotes:
        _client = None
        async def fetch_quotes(self, symbols, **kwargs):
            return [
                {'symbol':'600036.SH', 'timestamp':now, 'is_stale':False, 'open_price':10, 'current_price':99, 'close_price':10},
                {'symbol':'600519.SH', 'timestamp':now, 'is_stale':False, 'open_price':20, 'current_price':22, 'close_price':20},
            ]
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', Quotes)
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {'600036.SH':10, '600519.SH':20})
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, True, '000300.SH'))
    latest = data['days'][-1]
    assert latest['date'] == '2026-11-06'
    assert latest['cumulative'] == pytest.approx(15)
    assert latest['coverage'] == 2
    assert latest['benchmark'] == pytest.approx(2)
    assert latest['source'] == '日线+实时'
    assert data['stocks'][0]['latest'] == 12
    assert data['stocks'][0]['source'] == '日线'
    assert data['stocks'][1]['latest'] == 22
    assert data['stocks'][1]['source'] == '实时'


def test_today_partial_daily_does_not_fill_missing_with_wrong_date(monkeypatch):
    from datetime import datetime, timezone, timedelta
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 6, 14, 0, tzinfo=review._TZ).astimezone(tz or timezone.utc)
    now = FixedDateTime.now(timezone.utc)
    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}]
    history = {
        '600036.SH': {'2026-11-05': {'open':10, 'close':10}, '2026-11-06': {'open':10, 'close':12}},
        '600519.SH': {'2026-11-05': {'open':20, 'close':20}},
    }
    monkeypatch.setattr(review, 'datetime', FixedDateTime)
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    class YesterdayQuote:
        _client = None
        async def fetch_quotes(self, symbols, **kwargs):
            return [{'symbol':'600519.SH','timestamp':now-timedelta(days=1),'is_stale':False,'open_price':20,'current_price':22,'close_price':20}]
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', YesterdayQuote)
    monkeypatch.setattr(review, '_series_quotes', lambda *args: asyncio.sleep(0, result={}))
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, True, '000300.SH'))
    assert data['days'][-1]['cumulative'] is None
    assert data['days'][-1]['coverage'] == 1
    assert data['stocks'][1]['source'] == '缺失'


def test_missing_adjustment_basis_does_not_mix_raw_redis_with_qfq(monkeypatch):
    from datetime import datetime, timezone
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 6, 14, 0, tzinfo=review._TZ).astimezone(tz or timezone.utc)
    now = FixedDateTime.now(timezone.utc)
    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}]
    history = {
        '600036.SH': {'2026-11-05': {'open':10, 'close':10}, '2026-11-06': {'open':10, 'close':12}},
        '600519.SH': {'2026-11-05': {'open':20, 'close':20}},
    }
    monkeypatch.setattr(review, 'datetime', FixedDateTime)
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    class CurrentQuote:
        _client = None
        async def fetch_quotes(self, symbols, **kwargs):
            return [{'symbol':'600519.SH','timestamp':now,'is_stale':False,'open_price':20,'current_price':22,'close_price':20}]
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', CurrentQuote)
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(review, '_series_quotes', lambda *args: asyncio.sleep(0, result={}))
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, True, '000300.SH'))
    assert data['days'][-1]['cumulative'] is None
    assert data['days'][-1]['coverage'] == 1
    assert data['stocks'][1]['cumulative'] is None


def test_historical_daily_uses_previous_session_not_previous_available_quote(monkeypatch):
    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}]
    history = {
        '600036.SH': {'2026-11-05': {'open': 10, 'close': 10}, '2026-11-06': {'open': 10, 'close': 12}},
        '600519.SH': {'2026-11-04': {'open': 20, 'close': 20}, '2026-11-06': {'open': 20, 'close': 22}},
    }
    calls = []
    def previous(symbols, day, adjust):
        calls.append((symbols, day, adjust))
        return {}
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', previous)
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-04'}}, 10, False, '000300.SH'))
    assert data['stocks'][0]['daily'] == pytest.approx(20)
    assert data['stocks'][1]['daily'] is None
    # 最新日（11-06）的昨收必须取真实前一交易日 11-05，而不是行情里最近可用的 11-04。
    latest_fills = [call for call in calls if call[1] == '2026-11-05']
    assert latest_fills == [(['600519.SH'], '2026-11-05', 'qfq')]
    # 目标日（11-04）同样只补它的前一交易日 11-03；补不到就记缺失，不猜。
    assert data['target_breadth'] == {'rising': 0, 'falling': 0, 'flat': 0, 'coverage': 0, 'missing': 2}


def test_first_historical_day_fetches_previous_close(monkeypatch):
    stocks = [{'code': '600036.SH'}]
    history = {'600036.SH': {'2026-11-06': {'open': 10, 'close': 11}}}
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda symbols, day, adjust: {'600036.SH': 10} if day == '2026-11-05' and adjust == 'qfq' else {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-06'}}, 10, False, '000300.SH'))
    assert data['stocks'][0]['daily'] == pytest.approx(10)


def test_last_quote_is_kept_across_midnight_until_a_newer_day(monkeypatch):
    from datetime import timedelta
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 7, 0, 1, tzinfo=review._TZ).astimezone(tz or timezone.utc)
    stamp = FixedDateTime.now(timezone.utc) - timedelta(hours=9)
    monkeypatch.setattr(review, 'datetime', FixedDateTime)
    monkeypatch.setattr(review, '_historical', lambda *args: ([{'code': '600036.SH'}], {}, {}, 0))
    class OldQuote:
        _client = None
        async def fetch_quotes(self, symbols, **kwargs):
            return [{'symbol':'600036.SH', 'timestamp':stamp, 'is_stale':True, 'open_price':10, 'current_price':11, 'close_price':10}]
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', OldQuote)
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {'600036.SH': 10})
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-06'}}, 10, False, '000300.SH'))
    assert data['days'][0]['date'] == '2026-11-06'
    assert data['stocks'][0]['daily'] == pytest.approx(10)
    assert data['quote_time'] == stamp
    assert data['stocks'][0]['source'] == '最近行情'


def test_benchmark_falls_back_to_matching_tencent_quote(monkeypatch):
    stocks = [{'code': '600036.SH'}]
    history = {'600036.SH': {'2026-11-06': {'open': 10, 'close': 11}}}
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    async def quote(*args):
        return {'timestamp': datetime(2026, 11, 6, 15, tzinfo=review._TZ), 'price': 110, 'open': 100}
    monkeypatch.setattr(review, '_fetch_benchmark_quote', quote)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-06'}}, 10, False, '000300.SH'))
    assert data['days'][-1]['benchmark'] == pytest.approx(10)
    assert data['days'][-1]['benchmark_source'] == '腾讯财经'
    assert data['days'][-1]['benchmark_time'] == '2026-11-06T15:00:00+08:00'


def test_benchmark_does_not_use_wrong_date_or_missing_target_open(monkeypatch):
    stocks = [{'code': '600036.SH'}]
    history = {'600036.SH': {'2026-11-06': {'open': 10, 'close': 11}}}
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    async def wrong_date(*args):
        return {'timestamp': datetime(2026, 11, 5, 15, tzinfo=review._TZ), 'price': 110, 'open': 100}
    monkeypatch.setattr(review, '_fetch_benchmark_quote', wrong_date)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, False, '000300.SH'))
    assert data['days'][-1]['benchmark'] is None
    assert data['benchmark_unavailable_reason'] == '指数与组合行情日期不一致'
    async def matching(*args):
        return {'timestamp': datetime(2026, 11, 6, 15, tzinfo=review._TZ), 'price': 110, 'open': 100}
    monkeypatch.setattr(review, '_fetch_benchmark_quote', matching)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, False, '000300.SH'))
    assert data['days'][-1]['benchmark'] is None
    assert data['benchmark_unavailable_reason'] == '目标日指数开盘价缺失'


def test_benchmark_prefers_quantdb_and_skips_tencent(monkeypatch):
    stocks = [{'code': '600036.SH'}]
    history = {'600036.SH': {'2026-11-06': {'open': 10, 'close': 11}}}
    index = {'2026-11-06': {'open': 100, 'close': 102}}
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, index, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    async def fail(*args):
        raise AssertionError('QuantDB should take precedence')
    monkeypatch.setattr(review, '_fetch_benchmark_quote', fail)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-06'}}, 10, False, '000300.SH'))
    assert data['days'][-1]['benchmark'] == pytest.approx(2)
    assert data['days'][-1]['benchmark_source'] == 'QuantDB 日线'


def test_tencent_quote_fetch_keeps_last_valid_on_failure(monkeypatch):
    import aiohttp
    review._benchmark_cache.clear()
    stamp = datetime(2026, 11, 9, 12, 30, tzinfo=review._TZ)
    fields = [''] * 31
    fields[3], fields[5], fields[30] = '110', '100', '20261109113000'
    class Response:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def raise_for_status(self): pass
        async def read(self): return ('v_sh000300="' + '~'.join(fields) + '";').encode('gb18030')
    class Session:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def get(self, url): return Response()
    monkeypatch.setattr(aiohttp, 'ClientSession', Session)
    original = _REAL_FETCH_BENCHMARK
    first = asyncio.run(original('000300.SH', stamp))
    assert first['price'] == 110 and first['open'] == 100
    class FailedSession(Session):
        def get(self, url): raise aiohttp.ClientConnectionError()
    monkeypatch.setattr(aiohttp, 'ClientSession', FailedSession)
    assert asyncio.run(original('000300.SH', stamp)) == first
    review._benchmark_cache.clear()


def test_quantdb_close_wins_when_tencent_supplies_target_open(monkeypatch):
    stocks = [{'code': '600036.SH'}]
    history = {'600036.SH': {'2026-11-06': {'open': 10, 'close': 11}}}
    index = {'2026-11-06': {'open': None, 'close': 105}}
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, index, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    async def quote(*args):
        return {'timestamp': datetime(2026, 11, 6, 15, tzinfo=review._TZ), 'price': 110, 'open': 100}
    monkeypatch.setattr(review, '_fetch_benchmark_quote', quote)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-06'}}, 10, False, '000300.SH'))
    assert data['days'][-1]['benchmark'] == pytest.approx(5)
    assert data['days'][-1]['benchmark_source'] == 'QuantDB 日线，腾讯开盘价'


def test_target_breadth_uses_target_day_not_latest_day(monkeypatch):
    """涨跌家数必须按目标日统计：最新日横截面每天前移，不是复盘结论。"""
    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}, {'code': '300750.SZ'}]
    history = {
        '600036.SH': {'2026-11-04': {'open': 10, 'close': 10}, '2026-11-05': {'open': 10, 'close': 9}, '2026-11-06': {'open': 9, 'close': 12}},
        '600519.SH': {'2026-11-04': {'open': 20, 'close': 20}, '2026-11-05': {'open': 20, 'close': 19}, '2026-11-06': {'open': 19, 'close': 20}},
        '300750.SZ': {'2026-11-04': {'open': 30, 'close': 30}, '2026-11-05': {'open': 30, 'close': 30}, '2026-11-06': {'open': 30, 'close': 33}},
    }
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, True, '000300.SH'))
    # 目标日 11-05：2 跌 1 平；最新日 11-06：2 涨 1 平。
    assert data['target_date'] == '2026-11-05'
    assert data['target_breadth'] == {'rising': 0, 'falling': 2, 'flat': 1, 'coverage': 3, 'missing': 0}
    assert data['stocks'][0]['daily'] == pytest.approx(100 / 3)


def test_target_breadth_fetches_previous_close_for_target(monkeypatch):
    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}]
    history = {
        '600036.SH': {'2026-11-05': {'open': 10, 'close': 11}},
        '600519.SH': {'2026-11-05': {'open': 20, 'close': 18}},
    }
    calls = []
    def previous(symbols, day, adjust):
        calls.append((symbols, day, adjust))
        if day == '2026-11-04' and adjust == 'qfq':
            return {'600036.SH': 10, '600519.SH': 20}
        return {}
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', previous)
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, False, '000300.SH'))
    assert data['target_breadth'] == {'rising': 1, 'falling': 1, 'flat': 0, 'coverage': 2, 'missing': 0}
    assert (['600036.SH', '600519.SH'], '2026-11-04', 'qfq') in calls


def test_target_breadth_missing_previous_close_stays_missing(monkeypatch):
    """昨收缺失时 fail-closed：记入缺失，不得用当日收盘冒充涨跌为 0。"""
    stocks = [{'code': '600036.SH'}]
    history = {'600036.SH': {'2026-11-05': {'open': 10, 'close': 11}}}
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, False, '000300.SH'))
    assert data['target_breadth'] == {'rising': 0, 'falling': 0, 'flat': 0, 'coverage': 0, 'missing': 1}


def test_target_breadth_uses_live_quote_only_when_today_bar_not_landed(monkeypatch):
    """目标日=今天且 QuantDB 当日日线未落库时，才用 Redis 在线行情补涨跌家数。"""
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 6, 14, 0, tzinfo=review._TZ).astimezone(tz or timezone.utc)

    now = FixedDateTime.now(timezone.utc)
    stocks = [{'code': '600036.SH'}]
    monkeypatch.setattr(review, 'datetime', FixedDateTime)
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, {}, {}, 0))
    class Quote:
        _client = None
        async def fetch_quotes(self, symbols, **kwargs):
            return [{'symbol': '600036.SH', 'timestamp': now, 'is_stale': False,
                     'open_price': 10, 'current_price': 11, 'close_price': 10}]
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', Quote)
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {'600036.SH': 10})
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-06'}}, 10, True, '000300.SH'))
    assert data['target_breadth'] == {'rising': 1, 'falling': 0, 'flat': 0, 'coverage': 1, 'missing': 0}


def test_target_breadth_ignores_live_quote_when_today_bar_landed(monkeypatch):
    """当日日线已落库时，即使 Redis 有新价格也按历史日线统计（严格历史口径）。"""
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 6, 16, 30, tzinfo=review._TZ).astimezone(tz or timezone.utc)

    now = FixedDateTime.now(timezone.utc)
    stocks = [{'code': '600036.SH'}, {'code': '600519.SH'}]
    history = {
        '600036.SH': {'2026-11-05': {'open': 10, 'close': 10}, '2026-11-06': {'open': 10, 'close': 12}},
        '600519.SH': {'2026-11-05': {'open': 20, 'close': 20}, '2026-11-06': {'open': 20, 'close': 19}},
    }
    monkeypatch.setattr(review, 'datetime', FixedDateTime)
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    class DivergentQuote:
        _client = None
        async def fetch_quotes(self, symbols, **kwargs):
            return [{'symbol': '600036.SH', 'timestamp': now, 'is_stale': False,
                     'open_price': 10, 'current_price': 99, 'close_price': 10}]
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', DivergentQuote)
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-06'}}, 10, True, '000300.SH'))
    # 日线口径：600036 +20%、600519 -5% → 1 涨 1 跌；Redis 的 99 元不得影响统计。
    assert data['target_breadth'] == {'rising': 1, 'falling': 1, 'flat': 0, 'coverage': 2, 'missing': 0}
    assert data['stocks'][0]['daily'] == pytest.approx(20)


def test_daily_return_uses_previous_session(monkeypatch):
    stocks = [{'code': '600036.SH'}]
    history = {
        '600036.SH': {
            '2026-11-05': {'open': 10, 'close': 11},
            '2026-11-06': {'open': 11, 'close': 12},
        }
    }
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, False, '000300.SH'))
    assert data['days'][0]['daily'] == pytest.approx(10)  # 首行：目标日开盘→收盘
    assert data['days'][1]['prev_date'] == '2026-11-05'
    assert data['days'][1]['daily'] == pytest.approx((1.2 / 1.1 - 1) * 100)


def test_daily_return_is_null_when_previous_session_missing(monkeypatch):
    """11-06（11-09 的前一交易日）缺分区时，11-09 不得把两日收益当成单日。"""
    stocks = [{'code': '600036.SH'}]
    history = {
        '600036.SH': {
            '2026-11-05': {'open': 10, 'close': 10},
            '2026-11-09': {'open': 10, 'close': 13},
        }
    }
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, False, '000300.SH'))
    assert [d['date'] for d in data['days']] == ['2026-11-05', '2026-11-09']
    assert data['days'][1]['cumulative'] == pytest.approx(30)
    assert data['days'][1]['prev_date'] == '2026-11-05'
    assert data['days'][1]['daily'] is None


def test_partial_coverage_keeps_series_with_flag(monkeypatch):
    codes = ['600036.SH', '600519.SH', '000001.SZ', '300750.SZ', '601318.SH']
    stocks = [{'code': code} for code in codes]
    history = {
        code: {
            '2026-11-05': {'open': 10, 'close': 11},
            '2026-11-06': {'open': 11, 'close': 12},
        }
        for code in codes
    }
    history['300750.SZ'].pop('2026-11-06')  # 一只停牌不能让整条曲线塌成 None
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, False, '000300.SH'))
    latest = data['days'][-1]
    assert latest['date'] == '2026-11-06'
    assert latest['coverage'] == 4
    assert latest['partial'] is True
    assert latest['cumulative'] == pytest.approx(20)
    assert latest['daily'] == pytest.approx((1.2 / 1.1 - 1) * 100)


def test_coverage_below_threshold_reports_missing(monkeypatch):
    codes = ['600036.SH', '600519.SH', '000001.SZ', '300750.SZ', '601318.SH']
    stocks = [{'code': code} for code in codes]
    history = {
        code: {
            '2026-11-05': {'open': 10, 'close': 11},
            '2026-11-06': {'open': 11, 'close': 12},
        }
        for code in codes
    }
    for code in codes[2:]:
        history[code].pop('2026-11-06')  # 3/5 可用，低于阈值
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', NoQuotes)
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, False, '000300.SH'))
    latest = data['days'][-1]
    assert latest['coverage'] == 2
    assert latest['cumulative'] is None
    assert latest['daily'] is None


def test_quotes_outside_same_day_window_are_dropped(monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 6, 15, 30, tzinfo=review._TZ).astimezone(tz or timezone.utc)

    close_ts = datetime(2026, 11, 6, 14, 59, 6, tzinfo=review._TZ)
    early_ts = datetime(2026, 11, 6, 9, 31, tzinfo=review._TZ)
    codes = ['600036.SH', '600519.SH', '000001.SZ', '300750.SZ', '601318.SH']
    stocks = [{'code': code} for code in codes]
    history = {
        code: {
            '2026-11-05': {'open': 10, 'close': 10},
            '2026-11-06': {'open': 10, 'close': 11},
        }
        for code in codes
    }
    history['601318.SH'].pop('2026-11-06')  # 该股只有 09:31 的旧报价

    class Quotes:
        _client = None
        async def fetch_quotes(self, symbols, **kwargs):
            return [
                {'symbol': code, 'timestamp': early_ts if code == '601318.SH' else close_ts,
                 'is_stale': False, 'open_price': 10, 'current_price': 11, 'close_price': 10}
                for code in codes
            ]

    monkeypatch.setattr(review, 'datetime', FixedDateTime)
    monkeypatch.setattr(review, '_historical', lambda *args: (stocks, history, {}, 0))
    monkeypatch.setattr(review, '_previous_closes', lambda *args: {'601318.SH': 10})
    monkeypatch.setattr(remote_redis_source, 'RemoteRedisDataSource', Quotes)
    monkeypatch.setattr(review, '_series_quotes', lambda *args: asyncio.sleep(0, result={}))
    data = asyncio.run(review.calculate_review({'summary': {'prediction_trade_date': '2026-11-05'}}, 10, False, '000300.SH'))
    latest = data['days'][-1]
    # 09:31 的报价与 14:59 属不同时点，不得拼进同一横截面。
    assert data['quote_coverage'] == 4
    assert data['quote_time'] == close_ts
    assert latest['coverage'] == 4
    assert latest['partial'] is True
    assert latest['cumulative'] == pytest.approx(10)


def test_parse_pred_review_run_id():
    from backend.services.api.routers import model_training as mt

    assert mt._parse_pred_review_run_id('pred:mdl_cn_hub_demo:2026-12-22') == (
        'mdl_cn_hub_demo',
        '2026-12-22',
    )
    assert mt._parse_pred_review_run_id('inf_20261222_abc123') is None
    assert mt._parse_pred_review_run_id('pred::2026-12-22') is None
    assert mt._parse_pred_review_run_id('pred:mdl_1:bad-date') is None


def test_list_review_runs_merges_pred_parquet_dates(monkeypatch):
    from contextlib import asynccontextmanager
    from backend.services.api.routers import model_training as mt
    from backend.services.api.routers import research_service as rs

    class _Mappings:
        def all(self):
            return [
                {
                    'run_id': 'inf_real_1222',
                    'model_id': 'mdl_hub_1',
                    'data_trade_date': '2026-12-22',
                    'prediction_trade_date': '2026-12-23',
                    'created_at': '2026-12-22T18:00:00+00:00',
                    'updated_at': '2026-12-22T18:00:00+00:00',
                }
            ]

    class _ExecResult:
        def mappings(self):
            return _Mappings()

    class _Session:
        async def execute(self, *args, **kwargs):
            return _ExecResult()

    @asynccontextmanager
    async def _fake_session(*args, **kwargs):
        yield _Session()

    async def _fake_get_model(**kwargs):
        return {'model_id': kwargs['model_id'], 'storage_path': '/tmp/fake_model'}

    monkeypatch.setattr(mt, 'get_session', _fake_session)
    monkeypatch.setattr(mt.model_registry_service, 'get_model', _fake_get_model)
    monkeypatch.setattr(
        rs, '_read_model_pred_dates', lambda path: ['2026-12-18', '2026-12-21', '2026-12-22']
    )

    resp = asyncio.run(
        mt.list_review_runs(
            model_id='mdl_hub_1',
            page=1,
            page_size=2,
            current_user={'tenant_id': 'default', 'user_id': '10000001'},
        )
    )
    assert resp['has_more'] is True
    assert len(resp['items']) == 2
    # 2026-12-22 优先保留数据库真实批次
    assert resp['items'][0]['run_id'] == 'inf_real_1222'
    # 2026-12-21 由 pred.parquet 补齐虚拟批次，且自动算出下一交易日
    assert resp['items'][1]['run_id'] == 'pred:mdl_hub_1:2026-12-21'
    assert resp['items'][1]['data_trade_date'] == '2026-12-21'
    assert resp['items'][1]['prediction_trade_date'] == '2026-12-22'


def test_review_inference_run_reads_pred_parquet_virtual_batch(monkeypatch):
    from backend.services.api.routers import model_training as mt
    from backend.services.api.routers import research_service as rs

    async def _fake_get_model(**kwargs):
        return {'model_id': kwargs['model_id'], 'storage_path': '/tmp/fake_model'}

    monkeypatch.setattr(mt.model_registry_service, 'get_model', _fake_get_model)
    monkeypatch.setattr(
        rs,
        '_read_model_pred_day',
        lambda path, d: [
            {'symbol': '600519.SH', 'score': 0.88, 'rank': 1},
            {'symbol': '000001.SZ', 'score': 0.52, 'rank': 2},
        ],
    )
    monkeypatch.setattr(mt, '_load_quantdb_stock_names', lambda: {'600519.SH': '贵州茅台'})

    captured = {}

    async def _fake_calc(detail, top_k, exclude_st, benchmark, buy_close):
        captured['detail'] = detail
        return {'ok': True, 'count': len(detail['items'])}

    monkeypatch.setattr(review, 'calculate_review', _fake_calc)

    out = asyncio.run(
        mt.review_inference_run(
            run_id='pred:mdl_hub_1:2026-12-21',
            top_k=30,
            exclude_st=True,
            benchmark='000300.SH',
            buy_close=False,
            current_user={'tenant_id': 'default', 'user_id': '10000001'},
        )
    )
    assert out == {'ok': True, 'count': 2}
    assert captured['detail']['summary']['data_trade_date'] == '2026-12-21'
    assert captured['detail']['summary']['prediction_trade_date'] == '2026-12-22'
    assert captured['detail']['items'][0]['stock_name'] == '贵州茅台'
