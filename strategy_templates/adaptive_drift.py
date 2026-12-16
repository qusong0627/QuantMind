"""
自适应动态调仓策略 (Adaptive Concept Drift)
[Native] 核心逻辑：模型信号 Top-K 选股（默认不限制每期换仓数量）。
"""
STRATEGY_CONFIG = {
    "class": "RedisRecordingStrategy",
    "kwargs": {
        "signal": "<PRED>",
        "topk": 10,
        "n_drop": 2
    }
}
