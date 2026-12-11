"""多空 TopK 策略逻辑回归护栏测试：
1. 两融标的池缺失 margin.txt 时回退 csi800.txt，且代码大小写无关；
2. 选股先过滤（停牌/涨跌停/非两融）后补位取满 topk / short_topk；
3. 多空敞口不做 current_equity/initial_capital 二次缩放，亏损时保持市场中性，max_short_exposure 与 max_leverage 等比缩放；
4. account_stop_loss 兼容 0.2（正回撤）、-0.2（负回撤）、0.8（剩余净值比例）。
"""

from __future__ import annotations

from types import SimpleNamespace
import pandas as pd
import pytest

from backend.services.engine.qlib_app.utils import extended_strategies as es


class _DummyExchange:
    def __init__(self, suspended: set[str] | None = None, limited: set[str] | None = None):
        self.suspended = suspended or set()
        self.limited = limited or set()

    def check_stock_suspended(self, sid, t_start, t_end):
        return sid in self.suspended

    def check_stock_limit(self, sid, t_start, t_end, direction=None):
        return sid in self.limited


def _make_strategy(**kwargs):
    # 绕过 Qlib BaseStrategy 对 signal/trade_exchange 的复杂初始化，仅构造策略实例用于单测
    strat = object.__new__(es.RedisLongShortTopkStrategy)
    strat.topk = int(kwargs.get("topk", 2))
    strat.short_topk = int(kwargs.get("short_topk", 2))
    strat.min_score = float(kwargs.get("min_score", 0.0))
    strat.max_weight = float(kwargs.get("max_weight", 1.0))
    strat.long_exposure = float(kwargs.get("long_exposure", 1.0))
    strat.short_exposure = float(kwargs.get("short_exposure", 1.0))
    strat.max_short_exposure = kwargs.get("max_short_exposure", None)
    strat.margin_stock_pool = kwargs.get("margin_stock_pool", None)
    strat.max_leverage = float(kwargs.get("max_leverage", 2.0))
    strat.account_stop_loss = float(kwargs.get("account_stop_loss", 0.0))
    strat._is_account_stopped = False
    strat._initial_account_value = None
    strat.backtest_id = "test-ls"
    return strat


def test_margin_pool_fallback_and_case_insensitive(tmp_path, monkeypatch):
    inst_dir = tmp_path / "instruments"
    inst_dir.mkdir()
    # 故意写大写 SH600000，验证小写归一化
    (inst_dir / "csi800.txt").write_text(
        "SH600000\t2020-01-01\t2026-12-31\nsz000001\t2020-01-01\t2026-12-31\n",
        encoding="utf-8",
    )
    es._MARGIN_POOL_CACHE.clear()
    monkeypatch.delenv("QLIB_MARGIN_TXT", raising=False)
    monkeypatch.setattr(es, "_resolve_instruments_dir", lambda: [str(inst_dir)])

    eligible = es.get_margin_eligible_set(pd.Timestamp("2026-06-01"))
    assert eligible == {"sh600000", "sz000001"}


def test_filter_before_topk_backfills_candidates(monkeypatch):
    strat = _make_strategy(topk=2, short_topk=2, long_exposure=0.5, short_exposure=0.5, max_leverage=1.0)
    # 仅 sh600001 / sh600002 / sh600003 可融券；最低分 st1/st2 不在两融池内，应自动补位到 sh600002/sh600003
    monkeypatch.setattr(es, "get_margin_eligible_set", lambda dt, pool_name=None: {"sh600001", "sh600002", "sh600003"})

    scores = pd.Series(
        {
            "sh600010": 0.9,  # 涨停被过滤
            "sh600011": 0.8,
            "sh600012": 0.7,
            "sh600013": 0.6,
            "sz300999": -0.95,  # 非两融被过滤
            "sz300998": -0.90,  # 非两融被过滤
            "sh600001": -0.80,  # 停牌被过滤
            "sh600002": -0.70,
            "sh600003": -0.60,
        }
    )
    ex = _DummyExchange(suspended={"sh600001"}, limited={"sh600010"})
    weights = strat.generate_target_weight_position(
        scores,
        trade_exchange=ex,
        trade_start_time=pd.Timestamp("2026-06-01"),
    )

    longs = {k: v for k, v in weights.items() if v > 0}
    shorts = {k: v for k, v in weights.items() if v < 0}
    assert set(longs.keys()) == {"sh600011", "sh600012"}
    assert set(shorts.keys()) == {"sh600002", "sh600003"}
    assert sum(longs.values()) == pytest.approx(0.5, abs=1e-6)
    assert sum(abs(v) for v in shorts.values()) == pytest.approx(0.5, abs=1e-6)


def test_exposure_stays_market_neutral_under_drawdown(monkeypatch):
    monkeypatch.setattr(es, "get_margin_eligible_set", lambda dt, pool_name=None: None)
    strat = _make_strategy(
        topk=2,
        short_topk=2,
        long_exposure=1.0,
        short_exposure=1.0,
        max_short_exposure=0.8,
        max_leverage=1.8,
    )
    # 模拟账户已从 100 万回撤至 70 万，敞口比例不应被单边砍空头
    strat._initial_capital = 1_000_000.0
    pos = SimpleNamespace(calculate_value=lambda: 700_000.0)
    monkeypatch.setattr(es.RedisLongShortTopkStrategy, "trade_position", property(lambda self: pos))

    scores = pd.Series({"a": 0.5, "b": 0.5, "c": -0.5, "d": -0.5})
    weights = strat.generate_target_weight_position(scores, trade_start_time=pd.Timestamp("2026-06-01"))
    long_sum = sum(v for v in weights.values() if v > 0)
    short_sum = sum(-v for v in weights.values() if v < 0)
    assert long_sum == pytest.approx(1.0, abs=1e-6)
    assert short_sum == pytest.approx(0.8, abs=1e-6)


@pytest.mark.parametrize(
    "stop_loss,equity,expected",
    [
        (0.2, 850_000.0, False),
        (0.2, 790_000.0, True),   # 正回撤 0.2 -> 亏超 20% 触发（原 Bug 要亏 80% 才触发）
        (-0.2, 790_000.0, True),  # 负回撤 -0.2 -> 同样亏超 20% 触发
        (0.8, 790_000.0, True),   # 兼容旧剩余净值比例 0.8
        (0.0, 100_000.0, False),  # 禁用
    ],
)
def test_account_stop_loss_semantics(monkeypatch, stop_loss, equity, expected):
    strat = _make_strategy(account_stop_loss=stop_loss)
    strat._initial_account_value = 1_000_000.0
    pos = SimpleNamespace(calculate_value=lambda: equity)
    monkeypatch.setattr(es.RedisLongShortTopkStrategy, "trade_position", property(lambda self: pos))
    assert strat.check_account_stop_loss() is expected


def test_build_margin_instruments_loose_intervals(tmp_path):
    from backend.services.engine.qlib_data_builder import QlibDataBuilder

    # 构造 4 个交易日的 margin_trading 分区：000001.SZ 在第 1、2、4 天出现（第 3 天调出），应拆成两段区间
    data_dir = tmp_path / "quantdb"
    for dt_str, syms in [
        ("2026-01-05", ["000001.SZ", "600000.SH"]),
        ("2026-01-06", ["000001.SZ", "600000.SH"]),
        ("2026-01-07", ["600000.SH"]),
        ("2026-01-08", ["000001.SZ", "600000.SH"]),
    ]:
        part = data_dir / "2_base_sector" / "margin_trading" / f"dt={dt_str.replace('-', '')}"
        part.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"symbol": syms, "time": [dt_str] * len(syms)}).to_parquet(part / "data.parquet")

    builder = object.__new__(QlibDataBuilder)
    builder._market = "CN"
    builder._hub = SimpleNamespace(data_dir=data_dir)
    inst_dir = tmp_path / "qlib" / "instruments"
    inst_dir.mkdir(parents=True, exist_ok=True)

    cal_dates = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
    cnt = builder._build_margin_instruments(inst_dir, cal_dates, {"sz000001", "sh600000"})
    assert cnt == 2

    lines = (inst_dir / "margin.txt").read_text(encoding="utf-8").strip().splitlines()
    assert lines == [
        "sh600000\t2026-01-05\t2026-01-08",
        "sz000001\t2026-01-05\t2026-01-06",
        "sz000001\t2026-01-08\t2026-01-08",
    ]

