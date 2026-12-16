"""
趋势动量策略 (Momentum Strategy)
[Native] 核心逻辑：基于过去 20-60 天的累计收益率进行排名。
"""
STRATEGY_CONFIG = {
    "class": "RedisMomentumStrategy",
    "module_path": "backend.services.engine.qlib_app.utils.extended_strategies",
    "kwargs": {
        "signal": "<PRED>",
        "topk": 10,
        "n_drop": 2,
        "momentum_period": 20,
        "momentum_weight": 0.3,
    }
}
