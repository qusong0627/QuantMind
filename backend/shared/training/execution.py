"""双侧可执行远期收益（P2.1）。

标签口径：
- 信号日 t；T+1 买入（entry_price 数组已按 open/close 选好）；
- 原定 t+1+H 收盘卖出；
- 卖出日若跌停/停牌/无价，顺延，最多 max_delay 个交易日；
- 买入日涨停/停牌（blocked_long/volume<=0）→ 标签 NaN；
- 退市/停牌尾部无可卖日 → 标签 NaN。

纯函数，训练 loader 与测试共用；严格评估的逐笔路径在 strict_eval 单独实现，
但两者的价格/延迟语义由本模块的测试锁定。
"""

from __future__ import annotations

import numpy as np


def executable_forward_return(
    entry_price: np.ndarray,
    close_price: np.ndarray,
    volume: np.ndarray,
    blocked_long: np.ndarray,
    blocked_short: np.ndarray,
    *,
    lag: int = 1,
    horizon: int = 5,
    max_delay: int = 10,
) -> np.ndarray:
    """按行返回可执行远期收益；行序必须是同一 symbol 的交易日升序。"""
    n = len(close_price)
    out = np.full(n, np.nan, dtype=np.float64)
    if n == 0:
        return out
    idx = np.arange(n)
    entry_idx = idx + int(lag)
    valid = entry_idx < n
    entry_idx_c = np.clip(entry_idx, 0, max(n - 1, 0))
    entry_ok = (
        valid
        & np.isfinite(entry_price[entry_idx_c])
        & (entry_price[entry_idx_c] > 0)
        & np.isfinite(volume[entry_idx_c])
        & (volume[entry_idx_c] > 0)
        & ~blocked_long[entry_idx_c].astype(bool)
    )
    target = entry_idx + int(horizon)
    exit_idx = target.copy()
    max_exit = np.minimum(target + max(0, int(max_delay)), n - 1)
    # 顺延：从原定卖出日开始找第一个可卖日（跌停/停牌/无价都不行），
    # 硬上限 target+max_delay，不能用「循环次数」导致多顺延一天。
    for _ in range(max(0, int(max_delay)) + 1):
        exit_idx_c = np.clip(exit_idx, 0, n - 1)
        can_exit = (
            (exit_idx < n)
            & np.isfinite(close_price[exit_idx_c])
            & (close_price[exit_idx_c] > 0)
            & np.isfinite(volume[exit_idx_c])
            & (volume[exit_idx_c] > 0)
            & ~blocked_short[exit_idx_c].astype(bool)
        )
        need = entry_ok & (~can_exit) & (exit_idx < max_exit)
        if not need.any():
            break
        exit_idx[need] += 1
    exit_idx_c = np.clip(exit_idx, 0, n - 1)
    exit_ok = (
        entry_ok
        & (exit_idx < n)
        & np.isfinite(close_price[exit_idx_c])
        & (close_price[exit_idx_c] > 0)
        & np.isfinite(volume[exit_idx_c])
        & (volume[exit_idx_c] > 0)
        & ~blocked_short[exit_idx_c].astype(bool)
    )
    out[exit_ok] = close_price[exit_idx_c[exit_ok]] / entry_price[entry_idx_c[exit_ok]] - 1.0
    return out


def net_of_cost(labels: np.ndarray, cost_bps: float) -> np.ndarray:
    """净收益标签：毛收益 - 单次往返成本（bp）；NaN 保持 NaN。"""
    arr = np.asarray(labels, dtype=np.float64).copy()
    cost = float(cost_bps or 0.0) / 1e4
    if cost:
        arr = arr - cost
    return arr
