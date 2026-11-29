"""手机模拟盘账户卡口径（仓位 / 浮动盈亏率 / 持仓只数）。

用户口径（2026-11-29）：模拟盘要显示 总资产/账户权益、初始权益、可用资金、冻结、
持仓市值、仓位、累计总盈亏、今日盈亏、浮动盈亏、持仓数量。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.services.simulation.routers.simulation import _account_card_fields


def test_card_fields_ratios():
    account = {
        "total_asset": 937489.70,
        "market_value": 785904.00,
        "floating_pnl": -193898.70,
    }
    rows = [
        {"cost_price": 10.0, "volume": 1000},  # 成本 10000
        {"cost_price": 20.0, "volume": 500},  # 成本 10000
        {"cost_price": None, "volume": 100},  # 缺成本：跳过，不当 0
    ]
    out = _account_card_fields(account, rows)
    assert abs(out["position_ratio"] - 785904.0 / 937489.70) < 1e-9
    assert out["position_cost"] == 20000.0
    # 浮动盈亏率分母 = 持仓市值（与桌面顶栏同口径），不是成本
    assert abs(out["floating_pnl_ratio"] - (-193898.70 / 785904.0)) < 1e-6
    assert out["position_total"] == 3


def test_card_fields_missing_not_zero():
    out = _account_card_fields(
        {"total_asset": 0, "market_value": 0, "floating_pnl": None}, []
    )
    # 缺失一律 None（界面写 —），绝不回落成 0
    assert out["position_ratio"] is None
    assert out["position_cost"] is None
    assert out["floating_pnl_ratio"] is None
    assert out["position_total"] == 0
