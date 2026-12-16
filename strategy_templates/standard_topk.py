"""
默认 Top-K 选股策略 (Standard Top-K Strategy)
[Native] 核心逻辑：Top-K 选股 + 默认每日平滑换仓（10 只持仓，每日最多替换 2 只 / 20%）
"""
STRATEGY_CONFIG = {
    "class": "RedisTopkStrategy",
    "kwargs": {
        "signal": "<PRED>",
        "topk": 10,
        "n_drop": 2,
        "rebalance_days": 1,
    }
}
