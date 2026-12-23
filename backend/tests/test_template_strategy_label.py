"""非内置模板策略回测应保留原始模板 ID（历史列表不再显示 CustomStrategy）。"""

from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest
from backend.services.engine.qlib_app.services.backtest_service import QlibBacktestService
from backend.services.engine.qlib_app.services.strategy_builder import (
    CustomStrategyBuilder,
)


def test_template_fallback_preserves_strategy_type():
    req = QlibBacktestRequest(
        strategy_type="dynamic_position_topk",
        user_id="test",
    )
    builder = QlibBacktestService._resolve_strategy_builder(req)
    assert isinstance(builder, CustomStrategyBuilder)
    assert req.strategy_type == "dynamic_position_topk"
    assert req.template_mode is True
    assert req.strategy_content
