from unittest.mock import MagicMock

import pytest

from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest
from backend.services.engine.qlib_app.services.strategy_builder import (
    CustomStrategyBuilder,
    LongShortTopkBuilder,
    StrategyFactory,
    extract_backtest_dates,
)


class MockStrategy:
    def __init__(self, pool_file_key, pool_file_url, signal="<PRED>"):
        self.pool_file_key = pool_file_key
        self.pool_file_url = pool_file_url
        self.signal = signal


def test_custom_strategy_builder_proactive_repair():
    builder = CustomStrategyBuilder()

    # Mock request
    request = MagicMock(spec=QlibBacktestRequest)
    request.strategy_content = """
class MockStrategy(BaseStrategy):
    def __init__(self, pool_file_key, pool_file_url, signal="<PRED>"):
        pass

STRATEGY_CONFIG = {
    "class": "MockStrategy",
    "kwargs": {
        "signal": "test_signal"
    }
}
"""
    request.strategy_params = MagicMock()
    # Mock attributes that builder looks for in request.strategy_params
    for key in ["topk", "n_drop", "min_score", "max_weight", "stop_loss", "take_profit"]:
        setattr(request.strategy_params, key, None)

    market_state_kwargs = {"market": "cn"}
    signal_data = "some_df"
    backtest_id = "test_id"

    # We need to mock _build_strategy_from_content to return our dict and namespace
    builder._build_strategy_from_content = MagicMock(
        return_value=({"class": "MockStrategy", "kwargs": {"signal": "test_signal"}}, {"MockStrategy": MockStrategy})
    )

    # We also need to bypass _validate_strategy_content which might fail on magicmock
    builder._validate_strategy_content = MagicMock()

    result = builder.build(request, market_state_kwargs, signal_data, backtest_id)

    # result should be a dict if it hasn't been instantiated, or we can check the kwargs in the returned dict
    # In the current implementation, if module_path is empty, it attempts instantiation
    # Let's check the result
    assert isinstance(result, dict) or hasattr(result, "pool_file_key")

    if isinstance(result, dict):
        kwargs = result["kwargs"]
        assert kwargs["pool_file_key"] == ""
        assert kwargs["pool_file_url"] == ""
        assert kwargs["signal"] == "test_signal"  # preserved
    else:
        assert result.pool_file_key == ""
        assert result.pool_file_url == ""


def test_custom_strategy_builder_strict_filtering_with_kwargs():
    builder = CustomStrategyBuilder()

    # Mock class that accepts **kwargs but shouldn't receive 'topk' from system
    class KwargsStrategy:
        def __init__(self, mandatory_param, **kwargs):
            self.mandatory_param = mandatory_param
            self.extra = kwargs

    # Mock request with topk slider value
    request = MagicMock(spec=QlibBacktestRequest)
    request.strategy_content = "class KwargsStrategy(BaseStrategy): ..."
    request.strategy_params = MagicMock()
    request.strategy_params.topk = 100
    for key in ["n_drop", "min_score", "max_weight", "stop_loss", "take_profit"]:
        setattr(request.strategy_params, key, None)

    market_state_kwargs = {}
    signal_data = None
    backtest_id = "test_id"

    # Mock return values for support methods
    builder._build_strategy_from_content = MagicMock(
        return_value=(
            {"class": "KwargsStrategy", "kwargs": {"mandatory_param": "val"}},
            {"KwargsStrategy": KwargsStrategy},
        )
    )
    builder._validate_strategy_content = MagicMock()

    result = builder.build(request, market_state_kwargs, signal_data, backtest_id)

    # Check that 'topk' was NOT merged because it's not in signature or original kwargs
    if isinstance(result, dict):
        kwargs = result["kwargs"]
        assert "topk" not in kwargs
        assert kwargs["mandatory_param"] == "val"
    else:
        assert not hasattr(result, "topk")
        assert result.mandatory_param == "val"


def test_custom_strategy_builder_code_first_keeps_explicit_topk():
    """专家模式代码优先：代码里写 topk=10 时，前端/UI 默认 50 不得覆盖。"""
    builder = CustomStrategyBuilder()

    class TopkStrategy:
        def __init__(self, topk, n_drop=5, signal="<PRED>", **kwargs):
            self.topk = topk

    request = MagicMock(spec=QlibBacktestRequest)
    request.strategy_content = "STRATEGY_CONFIG = {... topk: 10 ...}"
    request.strategy_params = MagicMock()
    request.strategy_params.topk = 50
    request.strategy_params.n_drop = 5
    for key in ["min_score", "max_weight", "stop_loss", "take_profit"]:
        setattr(request.strategy_params, key, None)

    builder._build_strategy_from_content = MagicMock(
        return_value=(
            {"class": "TopkStrategy", "kwargs": {"topk": 10, "signal": "<PRED>"}},
            {"TopkStrategy": TopkStrategy},
        )
    )
    builder._validate_strategy_content = MagicMock()

    result = builder.build(request, {}, None, "bt_test")

    if isinstance(result, dict):
        assert result["kwargs"]["topk"] == 10
    else:
        assert result.topk == 10


def test_template_mode_ui_overrides_pinned_param():
    """模板模式：JSON 声明且代码里已存在的参数，UI 值必须覆盖模板硬编码。"""
    builder = CustomStrategyBuilder()

    class TopkStrategy:
        def __init__(self, topk, n_drop=5, signal="<PRED>", **kwargs):
            self.topk = topk
            self.n_drop = n_drop

    request = MagicMock(spec=QlibBacktestRequest)
    request.strategy_content = "STRATEGY_CONFIG template"
    request.template_mode = True
    request.template_params = {"topk": {"default": 77}, "n_drop": {"default": 7}}
    request.strategy_params = MagicMock()
    request.strategy_params.topk = 77
    request.strategy_params.n_drop = 7
    # 模拟前端快速模式：显式送出的字段（pydantic model_fields_set）
    request.strategy_params.model_fields_set = {"topk", "n_drop"}
    for key in ["min_score", "max_weight", "stop_loss", "take_profit"]:
        setattr(request.strategy_params, key, None)

    builder._build_strategy_from_content = MagicMock(
        return_value=(
            {"class": "TopkStrategy", "kwargs": {"topk": 10, "n_drop": 5, "signal": "<PRED>"}},
            {"TopkStrategy": TopkStrategy},
        )
    )
    builder._validate_strategy_content = MagicMock()

    result = builder.build(request, {}, None, "bt_test")
    kwargs = result["kwargs"] if isinstance(result, dict) else vars(result)
    assert kwargs["topk"] == 77
    assert kwargs["n_drop"] == 7


def test_template_mode_does_not_inject_undeclared_or_absent():
    """模板模式：代码 kwargs 里没有的声明参数不得注入（防类 __init__ TypeError）。"""
    builder = CustomStrategyBuilder()

    class StrictStrategy:
        def __init__(self, topk, signal="<PRED>"):
            self.topk = topk

    request = MagicMock(spec=QlibBacktestRequest)
    request.strategy_content = "STRATEGY_CONFIG template"
    request.template_mode = True
    # n_drop_ratio 声明了但代码里没有，且类不接受 → 必须被跳过
    request.template_params = {"n_drop_ratio": {"default": 0.2}, "topk": {"default": 50}}
    request.strategy_params = MagicMock()
    request.strategy_params.topk = 50
    request.strategy_params.n_drop_ratio = 0.2
    request.strategy_params.model_fields_set = {"topk", "n_drop_ratio"}
    for key in ["n_drop", "min_score", "max_weight", "stop_loss", "take_profit"]:
        setattr(request.strategy_params, key, None)

    builder._build_strategy_from_content = MagicMock(
        return_value=(
            {"class": "StrictStrategy", "kwargs": {"topk": 30, "signal": "<PRED>"}},
            {"StrictStrategy": StrictStrategy},
        )
    )
    builder._validate_strategy_content = MagicMock()

    result = builder.build(request, {}, None, "bt_test")
    kwargs = result["kwargs"] if isinstance(result, dict) else vars(result)
    assert "n_drop_ratio" not in kwargs
    assert kwargs["topk"] == 50  # 声明且在代码 kwargs → UI 覆盖生效


def test_template_mode_unsent_params_keep_code_first():
    """模板模式但调用方未显式送参（如 pipeline 定时任务用 schema 默认构造）：
    保持代码优先，与改造前行为一致。"""
    builder = CustomStrategyBuilder()

    class TopkStrategy:
        def __init__(self, topk, n_drop=5, signal="<PRED>", **kwargs):
            self.topk = topk

    request = MagicMock(spec=QlibBacktestRequest)
    request.strategy_content = "STRATEGY_CONFIG template"
    request.template_mode = True
    request.template_params = {"topk": {"default": 77}}
    request.strategy_params = MagicMock()
    request.strategy_params.topk = 50  # schema 默认（并非用户调整）
    request.strategy_params.model_fields_set = set()  # 没有任何显式送字段
    for key in ["n_drop", "min_score", "max_weight", "stop_loss", "take_profit"]:
        setattr(request.strategy_params, key, None)

    builder._build_strategy_from_content = MagicMock(
        return_value=(
            {"class": "TopkStrategy", "kwargs": {"topk": 10, "signal": "<PRED>"}},
            {"TopkStrategy": TopkStrategy},
        )
    )
    builder._validate_strategy_content = MagicMock()

    result = builder.build(request, {}, None, "bt_test")
    kwargs = result["kwargs"] if isinstance(result, dict) else vars(result)
    assert kwargs["topk"] == 10  # 未送 → 代码值 10 保留


def test_custom_strategy_builder_backfills_missing_topk():
    """代码缺失 topk 时，类支持则用 UI/默认值回填。"""
    builder = CustomStrategyBuilder()

    class TopkStrategy:
        def __init__(self, topk, signal="<PRED>", **kwargs):
            self.topk = topk

    request = MagicMock(spec=QlibBacktestRequest)
    request.strategy_content = "STRATEGY_CONFIG without topk"
    request.strategy_params = MagicMock()
    request.strategy_params.topk = 50
    for key in ["n_drop", "min_score", "max_weight", "stop_loss", "take_profit"]:
        setattr(request.strategy_params, key, None)

    builder._build_strategy_from_content = MagicMock(
        return_value=(
            {"class": "TopkStrategy", "kwargs": {"signal": "<PRED>"}},
            {"TopkStrategy": TopkStrategy},
        )
    )
    builder._validate_strategy_content = MagicMock()

    result = builder.build(request, {}, None, "bt_test")

    if isinstance(result, dict):
        assert result["kwargs"]["topk"] == 50
    else:
        assert result.topk == 50


@pytest.mark.parametrize("strategy_type", ["custom", "CustomStrategy", "custom_strategy"])
def test_strategy_factory_maps_custom_aliases(strategy_type):
    builder = StrategyFactory.get_builder(strategy_type)
    assert isinstance(builder, CustomStrategyBuilder)


def test_extract_backtest_dates_from_backtest_config():
    code = 'BACKTEST_CONFIG = {"start_date": "2024-01-01", "end_date": "2024-12-31"}\n'
    assert extract_backtest_dates(code) == {
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
    }


def test_extract_backtest_dates_from_constants():
    code = 'START_DATE = "2023-06-01"\nEND_DATE = "2024-06-01"\n'
    assert extract_backtest_dates(code) == {
        "start_date": "2023-06-01",
        "end_date": "2024-06-01",
    }


def test_extract_backtest_dates_from_getter():
    code = (
        "def get_backtest_config():\n"
        '    return {"start": "2024-01-01", "end": "2024-12-31"}\n'
    )
    assert extract_backtest_dates(code) == {
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
    }


def test_extract_backtest_dates_none_when_absent():
    code = 'STRATEGY_CONFIG = {"class": "X", "kwargs": {"topk": 10}}\n'
    assert extract_backtest_dates(code) is None


def test_extract_backtest_dates_rejects_bad_format():
    with pytest.raises(ValueError):
        extract_backtest_dates('START_DATE = "2024-01-01"\nEND_DATE = "2024/12/31"\n')


def test_extract_backtest_dates_rejects_inverted_range():
    with pytest.raises(ValueError):
        extract_backtest_dates(
            'BACKTEST_CONFIG = {"start_date": "2024-12-31", "end_date": "2024-01-01"}\n'
        )


def test_extract_backtest_dates_config_beats_constants():
    code = (
        'BACKTEST_CONFIG = {"start_date": "2024-01-01", "end_date": "2024-12-31"}\n'
        'START_DATE = "2020-01-01"\nEND_DATE = "2020-12-31"\n'
    )
    assert extract_backtest_dates(code) == {
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
    }


def test_strategy_factory_maps_long_short_topk_template():
    builder = StrategyFactory.get_builder("long_short_topk")
    assert isinstance(builder, LongShortTopkBuilder)


def test_custom_strategy_builder_sets_dynamic_module_path_for_local_class():
    builder = CustomStrategyBuilder()

    request = MagicMock(spec=QlibBacktestRequest)
    request.strategy_content = "class MarginTopKLongShortStrategy(BaseStrategy): ..."
    request.strategy_params = MagicMock()
    for key in [
        "topk",
        "n_drop",
        "min_score",
        "max_weight",
        "stop_loss",
        "take_profit",
        "rebalance_days",
        "enable_short_selling",
        "margin_stock_pool",
        "financing_rate",
        "borrow_rate",
        "max_short_exposure",
        "max_leverage",
    ]:
        setattr(request.strategy_params, key, None)

    builder._build_strategy_from_content = MagicMock(
        return_value=(
            {
                "class": "MarginTopKLongShortStrategy",
                "module_path": "",
                "kwargs": {"signal": "<PRED>"},
            },
            {
                "__strategy_module_name__": "custom_strategy_test_module",
                "MarginTopKLongShortStrategy": type("MarginTopKLongShortStrategy", (), {}),
            },
        )
    )
    builder._validate_strategy_content = MagicMock()

    result = builder.build(request, {}, None, "bt_test")

    assert isinstance(result, dict)
    assert result["module_path"] == "custom_strategy_test_module"


def test_custom_strategy_builder_preserves_redis_and_risk_params_for_mixin_subclasses():
    """继承 RedisLoggerMixin / DynamicRiskMixin 的自定义类应收到 backtest_id 等系统参数。"""
    from backend.services.engine.qlib_app.utils.recording_strategy import (
        DynamicRiskMixin,
        RedisLoggerMixin,
    )

    class CustomMixinStrategy(DynamicRiskMixin, RedisLoggerMixin):
        def __init__(self, *args, **kwargs):
            self.received = dict(kwargs)

    class PlainKwargsStrategy:
        def __init__(self, *args, **kwargs):
            self.received = dict(kwargs)

    def _make_request():
        request = MagicMock(spec=QlibBacktestRequest)
        request.strategy_content = "STRATEGY_CONFIG = {}"
        request.strategy_params = MagicMock()
        for key in [
            "topk",
            "n_drop",
            "min_score",
            "max_weight",
            "stop_loss",
            "take_profit",
            "rebalance_days",
            "enable_short_selling",
            "margin_stock_pool",
            "financing_rate",
            "borrow_rate",
            "max_short_exposure",
            "max_leverage",
        ]:
            setattr(request.strategy_params, key, None)
        return request

    builder = CustomStrategyBuilder()
    builder._validate_strategy_content = MagicMock()
    builder._build_strategy_from_content = MagicMock(
        return_value=(
            {
                "class": "CustomMixinStrategy",
                "module_path": "custom_mod",
                "kwargs": {"signal": "<PRED>", "trend_bonus": 1.5},
            },
            {
                "__strategy_module_name__": "custom_mod",
                "CustomMixinStrategy": CustomMixinStrategy,
            },
        )
    )
    res_mixin = builder.build(_make_request(), {"dynamic_position": True}, None, "bt_123")
    assert res_mixin["kwargs"]["backtest_id"] == "bt_123"
    assert "redis_host" in res_mixin["kwargs"]
    assert res_mixin["kwargs"]["dynamic_position"] is True
    assert res_mixin["kwargs"]["trend_bonus"] == 1.5

    # 非 mixin 的普通自定义类仍应过滤 system_params
    builder._build_strategy_from_content = MagicMock(
        return_value=(
            {
                "class": "PlainKwargsStrategy",
                "module_path": "plain_mod",
                "kwargs": {"signal": "<PRED>"},
            },
            {
                "__strategy_module_name__": "plain_mod",
                "PlainKwargsStrategy": PlainKwargsStrategy,
            },
        )
    )
    res_plain = builder.build(_make_request(), {"dynamic_position": True}, None, "bt_123")
    assert "backtest_id" not in res_plain["kwargs"]
    assert "dynamic_position" not in res_plain["kwargs"]


def test_price_frame_mixin_normalizes_symbols_to_qlib_and_restores_caller_format():
    """_price_frame 应将大写/后缀代码转为 Qlib 小写查数，并在返回时还原为调用方代码。"""
    import pandas as pd
    from backend.services.engine.qlib_app.utils.recording_strategy import PriceFrameMixin

    fetched_calls = []

    class DummyStrategy(PriceFrameMixin):
        def _backtest_window(self):
            return None

        @staticmethod
        def _fetch_price_frame(symbols, fields, start, end):
            fetched_calls.append(list(symbols))
            idx = pd.MultiIndex.from_product(
                [symbols, pd.to_datetime(["2025-01-02", "2025-01-03"])],
                names=["instrument", "datetime"],
            )
            return pd.DataFrame({"$close": [100.0 + i for i in range(len(idx))]}, index=idx)

    strat = DummyStrategy()
    frame = strat._price_frame(["SH000300", "600036.SH"], ["$close"], "2025-01-01", "2025-01-05")
    assert frame is not None
    # 底层拉数必须收到 Qlib 小写代码
    assert fetched_calls == [["sh000300", "sh600036"]]
    # 返回结果还原为调用方传入的代码，便于 unstack / reindex
    close = frame["$close"].unstack("instrument")
    assert set(close.columns) == {"SH000300", "600036.SH"}

    # 二次以不同写法查询同一标的，应命中缓存且不再触发 _fetch_price_frame
    frame2 = strat._price_frame(["000300.SH"], ["$close"], "2025-01-01", "2025-01-05")
    assert frame2 is not None
    assert len(fetched_calls) == 1
    assert set(frame2["$close"].unstack("instrument").columns) == {"000300.SH"}


def test_detect_custom_strategy_warnings_in_live_trading():
    """模拟盘/实盘启动应检测自定义 Qlib 策略子类并输出提示。"""
    from backend.services.live_trading.routers.real_trading_lifecycle import (
        _detect_custom_strategy_warnings,
    )

    custom_code = """
from backend.services.engine.qlib_app.utils.recording_strategy import RedisRecordingStrategy

class CompoundPlanStrategy(RedisRecordingStrategy):
    pass

STRATEGY_CONFIG = {"class": "CompoundPlanStrategy", "kwargs": {"topk": 20}}
"""
    warnings = _detect_custom_strategy_warnings(custom_code)
    assert len(warnings) == 1
    assert "CompoundPlanStrategy" in warnings[0]

    builtin_code = """
STRATEGY_CONFIG = {
    "class": "RedisTopkStrategy",
    "kwargs": {"signal": "<PRED>", "topk": 10, "n_drop": 0},
}
"""
    assert _detect_custom_strategy_warnings(builtin_code) == []

