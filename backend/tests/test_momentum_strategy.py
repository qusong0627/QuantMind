"""趋势动量策略（RedisMomentumStrategy）执行链路与量纲对齐回归测试。"""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest


def _make_strategy(monkeypatch, *, momentum_period=3, momentum_weight=0.3, n_drop=2, rebalance_days=1):
    qlib = pytest.importorskip("qlib")
    assert qlib is not None

    from backend.services.engine.qlib_app.utils import extended_strategies as es

    monkeypatch.setattr(es.RedisLoggerMixin, "init_redis", lambda self, kwargs: None)
    monkeypatch.setattr(es.DynamicRiskMixin, "init_dynamic_risk", lambda self, kwargs: None)
    monkeypatch.setattr(es.RankedTopkStrategy, "__init__", lambda self, *a, **k: None)

    strategy = es.RedisMomentumStrategy(
        signal="<PRED>",
        topk=2,
        n_drop=n_drop,
        rebalance_days=rebalance_days,
        momentum_period=momentum_period,
        momentum_weight=momentum_weight,
    )
    return es, strategy


def _make_price_df(dates, close_map):
    rows = []
    for sym, values in close_map.items():
        for dt, price in zip(dates, values, strict=True):
            rows.append((sym, dt, price))
    df = pd.DataFrame(rows, columns=["instrument", "datetime", "$close"])
    return df.set_index(["instrument", "datetime"])


def test_strategy_factory_routes_momentum_to_redis_momentum_strategy():
    pytest.importorskip("qlib")
    from backend.services.engine.qlib_app.services.strategy_builder import (
        MomentumBuilder,
        StrategyFactory,
    )

    for key in ("momentum", "Momentum"):
        builder, is_fallback, _ = StrategyFactory.resolve_builder(key)
        assert not is_fallback
        assert isinstance(builder, MomentumBuilder)

        req = QlibBacktestRequest(
            strategy_type=key,
            strategy_params={
                "topk": 15,
                "n_drop": 3,
                "rebalance_days": 5,
                "momentum_period": 10,
                "momentum_weight": 0.4,
            },
            user_id="test",
        )
        cfg = builder.build(req, {}, None, "bt-1")
        assert cfg["class"] == "RedisMomentumStrategy"
        assert cfg["module_path"] == "backend.services.engine.qlib_app.utils.extended_strategies"
        assert cfg["kwargs"]["momentum_period"] == 10
        assert cfg["kwargs"]["momentum_weight"] == 0.4
        assert cfg["kwargs"]["topk"] == 15
        assert cfg["kwargs"]["n_drop"] == 3


def test_zscore_clip_handles_edge_cases(monkeypatch):
    es, _ = _make_strategy(monkeypatch)

    assert es.RedisMomentumStrategy._zscore_clip(pd.Series(dtype=float)) is None
    assert es.RedisMomentumStrategy._zscore_clip(pd.Series([1.0], index=["A"])) is None
    assert es.RedisMomentumStrategy._zscore_clip(pd.Series([2.0, 2.0, 2.0], index=["A", "B", "C"])) is None
    assert es.RedisMomentumStrategy._zscore_clip(pd.Series([1.0, np.nan], index=["A", "B"])) is None

    extreme = pd.Series([0.0] * 20 + [100.0], index=[f"S{i}" for i in range(21)])
    norm = es.RedisMomentumStrategy._zscore_clip(extreme, limit=3.0)
    assert norm is not None
    assert norm.max() == pytest.approx(3.0)
    assert norm.min() >= -3.0

    with_inf = pd.Series([1.0, 2.0, np.inf], index=["A", "B", "C"])
    norm_inf = es.RedisMomentumStrategy._zscore_clip(with_inf, limit=3.0)
    assert norm_inf is not None
    assert pd.isna(norm_inf["C"])


def test_blend_momentum_is_scale_invariant(monkeypatch):
    es, strategy = _make_strategy(monkeypatch, momentum_period=3, momentum_weight=0.3)

    dates = pd.date_range("2026-05-04", periods=5, freq="D")
    t_day = dates[-1]
    # T 日（dates[-1]）人为制造极端反向暴涨/暴跌，验证无前视不会混入
    price_df = _make_price_df(
        dates,
        {
            "A": [10.0, 10.0, 10.0, 10.0, 999.0],  # T-1 前涨幅 0%
            "B": [10.0, 11.0, 12.0, 13.0, 1.0],    # T-1 前涨幅 +30%
            "C": [10.0, 9.0, 8.0, 7.0, 999.0],     # T-1 前涨幅 -30%
        },
    )
    monkeypatch.setattr(es, "D", SimpleNamespace(features=lambda *a, **k: price_df))

    base_score = pd.Series({"A": 0.1, "B": 0.2, "C": 0.3})
    r_small = strategy._blend_momentum(base_score * 1e-3, t_day)
    r_mid = strategy._blend_momentum(base_score, t_day)
    r_large = strategy._blend_momentum(base_score * 1e3, t_day)

    pd.testing.assert_series_equal(r_small, r_mid)
    pd.testing.assert_series_equal(r_mid, r_large)
    # 精确校验：base z分 = [-1, 0, +1]，无前视 pre-T 动量 z分 = [0, +1, -1]，权重 0.3
    # 若混入 T 日价格（A/C 暴涨、B 暴跌），B 会跌至最低
    assert r_mid["A"] == pytest.approx(-1.0)
    assert r_mid["B"] == pytest.approx(0.3)
    assert r_mid["C"] == pytest.approx(0.7)


def test_compute_momentum_uses_exact_period_span(monkeypatch):
    es, strategy = _make_strategy(monkeypatch, momentum_period=2, momentum_weight=0.3)

    dates = pd.date_range("2026-05-04", periods=4, freq="D")
    t_day = dates[-1]
    # pre-T 有 3 根 K 线: dates[0], dates[1], dates[2]；2 日收益应是 dates[2]/dates[0]-1
    price_df = _make_price_df(
        dates,
        {
            "A": [10.0, 10.0, 12.0, 50.0],  # 2日 +20% (1日也是 +20%)
            "B": [10.0, 12.0, 12.0, 50.0],  # 2日 +20% (1日是 0%)
        },
    )
    monkeypatch.setattr(es, "D", SimpleNamespace(features=lambda *a, **k: price_df))

    mom = strategy._compute_momentum(["A", "B"], t_day)
    # 严格按 2 日收益，A 与 B 均为 +20%，标准差为 0 -> 回退全 0
    assert (mom == 0.0).all()


def test_blend_momentum_supports_multiindex_and_fallbacks(monkeypatch):
    es, strategy = _make_strategy(monkeypatch, momentum_period=2, momentum_weight=0.3)

    dates = pd.date_range("2026-05-04", periods=4, freq="D")
    t_day = dates[-1]
    price_df = _make_price_df(
        dates,
        {
            "A": [10.0, 10.0, 11.0, 11.0],
            "B": [10.0, 10.0, 9.0, 9.0],
        },
    )
    monkeypatch.setattr(es, "D", SimpleNamespace(features=lambda *a, **k: price_df))

    idx = pd.MultiIndex.from_tuples(
        [(dates[-2], "A"), (dates[-2], "B")],
        names=["datetime", "instrument"],
    )
    score = pd.Series([0.5, 0.5], index=idx)
    # 模型分标准差为 0 -> 回退为纯模型分
    pd.testing.assert_series_equal(strategy._blend_momentum(score, t_day), score)

    # 正常模型分 + MultiIndex -> 保留 MultiIndex 并融合动量
    score_diff = pd.Series([0.01, 0.02], index=idx)
    blended = strategy._blend_momentum(score_diff, t_day)
    assert isinstance(blended.index, pd.MultiIndex)
    assert blended.loc[(dates[-2], "A")] != score_diff.loc[(dates[-2], "A")]

    # 单只股票 -> 回退为纯模型分
    single = pd.Series([0.42], index=["A"])
    pd.testing.assert_series_equal(strategy._blend_momentum(single, t_day), single)

    # 动量权重为 0 -> 不调用行情接口，直接返回原分
    strategy.momentum_weight = 0.0
    monkeypatch.setattr(es, "D", SimpleNamespace(features=lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not fetch"))))
    pd.testing.assert_series_equal(strategy._blend_momentum(score_diff, t_day), score_diff)


@pytest.mark.parametrize("n_drop", [0, 2])
def test_generate_trade_decision_applies_momentum_and_restores_signal(monkeypatch, n_drop):
    # 两只股票时标准化分值均为 ±0.7071，取 momentum_weight=1.5 可验证动量确实翻转排序
    es, strategy = _make_strategy(monkeypatch, momentum_period=2, momentum_weight=1.5, n_drop=n_drop)

    dates = pd.date_range("2026-05-04", periods=4, freq="D")
    t_day = dates[-1]
    price_df = _make_price_df(
        dates,
        {
            "A": [10.0, 10.0, 8.0, 8.0],
            "B": [10.0, 10.0, 14.0, 14.0],
        },
    )
    monkeypatch.setattr(es, "D", SimpleNamespace(features=lambda *a, **k: price_df))

    raw_score = pd.Series({"A": 0.011, "B": 0.010})
    original_signal = SimpleNamespace(get_signal=lambda *a, **k: raw_score)
    strategy.signal = original_signal
    monkeypatch.setattr(
        es.RedisMomentumStrategy,
        "trade_calendar",
        property(
            lambda self: SimpleNamespace(
                get_trade_step=lambda: 0,
                get_step_time=lambda step, shift=0: (
                    t_day - pd.Timedelta(days=shift),
                    t_day - pd.Timedelta(days=shift),
                ),
            )
        ),
    )

    captured = {}

    def fake_safe(self, execute_result=None):
        captured["score"] = self.signal.get_signal(start_time=dates[-2], end_time=dates[-2])
        return "DECISION"

    monkeypatch.setattr(es.RedisMomentumStrategy, "_safe_generate_trade_decision", fake_safe)

    assert strategy.generate_trade_decision() == "DECISION"
    # 融合后信号必须确实被修改（且动量更强的 B 超过 A），并在退出后恢复原 signal
    assert captured["score"]["B"] > captured["score"]["A"]
    assert strategy.signal is original_signal


def test_generate_trade_decision_restores_signal_on_error(monkeypatch):
    es, strategy = _make_strategy(monkeypatch, momentum_period=2, momentum_weight=0.3, n_drop=0)
    t_day = pd.Timestamp("2026-05-07")
    original_signal = SimpleNamespace(get_signal=lambda *a, **k: pd.Series({"A": 0.1, "B": 0.2}))
    strategy.signal = original_signal
    monkeypatch.setattr(
        es.RedisMomentumStrategy,
        "trade_calendar",
        property(
            lambda self: SimpleNamespace(
                get_trade_step=lambda: 0,
                get_step_time=lambda step, shift=0: (t_day, t_day),
            )
        ),
    )
    monkeypatch.setattr(
        es.RedisMomentumStrategy,
        "_safe_generate_trade_decision",
        lambda self, execute_result=None: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with pytest.raises(RuntimeError, match="boom"):
        strategy.generate_trade_decision()
    assert strategy.signal is original_signal
