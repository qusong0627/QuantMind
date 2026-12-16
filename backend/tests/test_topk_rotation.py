"""用真实 Qlib 策略和持仓，隔离行情、下单、Redis 和基本面数据源。"""

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

pytest.importorskip("qlib")
from qlib.backtest.decision import Order
from qlib.backtest.position import Position
from qlib.backtest.signal import Signal

from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest
from backend.services.engine.qlib_app.services import strategy_templates
from backend.services.engine.qlib_app.services.backtest_service import (
    QlibBacktestService,
)
from backend.services.engine.qlib_app.utils import extended_strategies as es
from backend.services.engine.qlib_app.utils import recording_strategy as rs
from backend.services.engine.qlib_app.utils.strategy_adapter import StrategyAdapter
from backend.services.engine.qlib_app.utils.topk_rotation import (
    RotationOrderGenerator,
    select_holdings,
)

DAY = pd.Timestamp("2025-05-08")
DYNAMIC = ["dynamic_position_topk", "dynamic_universe_topk", "dynamic_risk_topk"]
TEMPLATES = [
    "standard_topk",
    "StopLoss",
    "momentum",
    "adaptive_drift",
    "deep_time_series",
    "value_growth",
    *DYNAMIC,
]


class Scores(Signal):
    def __init__(self, symbols):
        self.values = pd.Series(range(len(symbols), 0, -1), index=list(symbols))

    def get_signal(self, start_time, end_time):
        assert start_time < DAY
        return self.values


def position(symbols):
    return Position(
        cash=10000,
        position_dict={
            s: {"amount": 100 * i, "price": 10, "count_day": 2}
            for i, s in enumerate(symbols, 1)
        },
    )


class Exchange:
    def is_stock_tradable(self, stock_id, **kwargs):
        return stock_id != "X"

    def check_order(self, order):
        return True

    def deal_order(self, order, position):
        position.position.pop(order.stock_id)
        return order.amount * 10, 0, 10

    def get_deal_price(self, **kwargs):
        return 10

    def get_factor(self, **kwargs):
        return 1

    def round_amount_by_trade_unit(self, amount, factor):
        return int(amount / 100) * 100

    def get_close(self, symbol, **kwargs):
        return 10

    def check_stock_suspended(self, symbol, *args):
        return symbol == "X"

    def check_stock_limit(self, *args, **kwargs):
        return False

    def generate_order_for_target_amount_position(
        self, target_position, current_position, **times
    ):
        # 保留股若发生调量也要计入订单，不能仅比较目标名单。
        return [
            Order(
                stock_id=s,
                amount=abs(delta),
                direction=Order.BUY if delta > 0 else Order.SELL,
                **times,
            )
            for s in set(target_position) | set(current_position)
            if (delta := target_position.get(s, 0) - current_position.get(s, 0)) != 0
        ]


@pytest.fixture
def build(monkeypatch):
    monkeypatch.setenv(
        "STRATEGY_TEMPLATES_DIR",
        str(Path(__file__).resolve().parents[2] / "strategy_templates"),
    )
    loader = strategy_templates.StrategyTemplateLoader()
    monkeypatch.setattr(strategy_templates, "_loader", loader)
    monkeypatch.setattr(rs.RedisLoggerMixin, "init_redis", lambda *_: None)
    monkeypatch.setattr(
        rs.FundamentalFilterMixin,
        "apply_fundamental_filter",
        lambda _, score, date: score,
    )
    monkeypatch.setattr(es, "D", SimpleNamespace(features=lambda *a, **kw: None))

    def make(name, held, ranked, n_drop=0, step=5):
        req = QlibBacktestRequest(
            strategy_type=name,
            strategy_content=loader.get_by_id(name).code,
            strategy_params={"topk": 5, "n_drop": n_drop, "rebalance_days": 5},
            user_id="test",
        )
        builder = QlibBacktestService._resolve_strategy_builder(req)
        cfg = StrategyAdapter(Path.cwd()).adapt(builder.build(req, {}, None, "test"))
        assert cfg["kwargs"]["n_drop"] == n_drop
        assert cfg["kwargs"]["topk"] == 5
        cls = getattr(import_module(cfg["module_path"]), cfg["class"])
        cfg["kwargs"]["signal"] = Scores(ranked)
        strategy = cls(**cfg["kwargs"])
        strategy.level_infra = {
            "trade_calendar": SimpleNamespace(
                get_trade_step=lambda: step,
                get_freq=lambda: "day",
                get_step_time=lambda *args, shift=0: (
                    (DAY - pd.Timedelta(days=shift),) * 2
                ),
            )
        }
        strategy.common_infra = {
            "trade_account": SimpleNamespace(current_position=position(held)),
            "trade_exchange": Exchange(),
        }
        if name in DYNAMIC and not n_drop:
            assert isinstance(strategy.order_generator, RotationOrderGenerator)
        if name == "dynamic_risk_topk":
            monkeypatch.setattr(strategy, "_update_regime", lambda step: None)
        return strategy

    return make


def orders(strategy):
    decision = strategy.generate_trade_decision().get_decision()
    return tuple(
        "".join(sorted(o.stock_id for o in decision if o.direction == side))
        for side in (Order.SELL, Order.BUY)
    )


@pytest.mark.parametrize("name", TEMPLATES)
@pytest.mark.parametrize(
    "ranked,expected",
    [
        ("EDCBA", ("", "")),
        ("FABGCDE", ("DE", "FG")),
        ("FGHIJABCDE", ("ABCDE", "FGHIJ")),
        ("XABCDE", ("", "")),
        ("", ("", "")),
    ],
)
def test_zero_only_replaces_outsiders(build, name, ranked, expected):
    assert orders(build(name, "ABCDE", ranked)) == expected


@pytest.mark.parametrize("name", TEMPLATES)
def test_zero_fills_empty_slots(build, name):
    assert orders(build(name, "AB", "ABCDE")) == ("", "CDE")


@pytest.mark.parametrize("name", DYNAMIC)
def test_positive_limit_is_not_a_quota(build, name):
    strategy = build(name, "ABCDE", "ABCDE", n_drop=2)
    holdings = strategy.trade_position
    assert set(strategy._select_holdings(Scores("ABCDEFG").values, holdings)) == set(
        "ABCDE"
    )
    assert set(strategy._select_holdings(Scores("FGHIJABCDE").values, holdings)) == set(
        "ABCFG"
    )


def test_locked_exit_does_not_free_a_slot(build):
    assert orders(build("standard_topk", "ABCDX", "ABCDEF")) == ("", "")


@pytest.mark.parametrize("name", TEMPLATES)
def test_initial_purchase(build, name):
    assert orders(build(name, "", "ABCDE")) == ("", "ABCDE")


@pytest.mark.parametrize("name", DYNAMIC)
def test_exposure_reduction_still_trims_retained_holdings(build, name, monkeypatch):
    strategy = build(name, "ABCDE", "ABCDE")
    assert orders(strategy) == ("", "")
    monkeypatch.setattr(strategy, "get_risk_degree", lambda *_: 0.1)
    assert orders(strategy) == ("ABCDE", "")


def test_stop_loss_still_runs_between_rebalances(build, monkeypatch):
    strategy = build("StopLoss", "ABCDE", "FGHIJ", step=2)
    strategy.holding_cost = {"A": 10}
    prices = pd.DataFrame(
        {"$close": [7.0]},
        index=pd.MultiIndex.from_tuples(
            [("A", DAY - pd.Timedelta(days=1))], names=["instrument", "datetime"]
        ),
    )
    monkeypatch.setattr(es.D, "features", lambda *a, **kw: prices)
    assert orders(strategy) == ("A", "")


def test_filtered_out_holdings_cannot_reenter():
    assert select_holdings(Scores("FGHIJ").values, position("ABCDE"), 5, 0) == list(
        "FGHIJ"
    )
