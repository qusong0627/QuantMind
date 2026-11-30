"""镜像归因修复的处置分派（纯函数）测试。

2026-11-30 实况：模型镜像买/卖单桥 ACK 超时，桥按自身委托号另建 ``agent=NULL`` 行
并成交。修复脚本必须区分三种形态：

1. 买入已被自动吸收成 ``manual-buy``（11-27 旧形态）→ 先冲回 manual 桶再补记模型；
2. 买入完全未入账（11-30 新形态，自动吸收按镜像单排除正确地跳过）→ 直接补记；
3. 卖出成交已由自动吸收按 ``manual-absorb:`` 键记入模型 → **不得重记、不得改桥行
   agent**（改了会把成交变成 LLM 腿，而账本键不是成交号，C14 立刻报漏记），只退出
   在途集合。2026-11-30 的三笔卖出（603237.SH / 001312.SZ ×2）就是这一形态。
"""

from __future__ import annotations

from backend.scripts.repair_mirror_attribution import (
    ACTION_CANCEL_ONLY,
    ACTION_REBOOK,
    ACTION_REVERSE_REBOOK,
    MIRROR_CID_PREFIXES,
    plan_action,
)


def test_buy_with_manual_buy_reverses_then_rebooks() -> None:
    """旧形态：manual 桶里有买入流水，必须先冲回再记回模型。"""
    assert (
        plan_action(
            side="buy",
            manual_fill_key="manual-buy:8597f619:manual",
            already_booked=True,
        )
        == ACTION_REVERSE_REBOOK
    )


def test_buy_without_any_fill_rebooks_directly() -> None:
    """新形态：账本零行（001216.SZ / 603324.SH），补记成交即可，无桶可冲回。"""
    assert (
        plan_action(side="buy", manual_fill_key=None, already_booked=False)
        == ACTION_REBOOK
    )


def test_buy_already_booked_without_manual_does_not_double_book() -> None:
    """账本已有流水但不是 manual-buy：不猜、不双记，只退出在途。"""
    assert (
        plan_action(side="buy", manual_fill_key=None, already_booked=True)
        == ACTION_CANCEL_ONLY
    )


def test_sell_already_absorbed_cancels_only() -> None:
    """卖出成交已按 manual-absorb 键入账：重记即双记。"""
    assert (
        plan_action(side="sell", manual_fill_key=None, already_booked=True)
        == ACTION_CANCEL_ONLY
    )


def test_sell_without_fill_is_not_booked_blindly() -> None:
    """卖出账本无流水也不补记：卖出方向没有安全的补记依据。"""
    assert (
        plan_action(side="sell", manual_fill_key=None, already_booked=False)
        == ACTION_CANCEL_ONLY
    )


def test_sell_with_manual_buy_key_stays_cancel_only() -> None:
    """异常数据（卖出单上挂 manual-buy 键）不得按买入补记。"""
    assert (
        plan_action(
            side="sell",
            manual_fill_key="manual-buy:2bd6bebc:manual",
            already_booked=True,
        )
        == ACTION_CANCEL_ONLY
    )


def test_mirror_prefixes_cover_stop_loss_orders() -> None:
    """2026-11-30 的止损镜像单客户单号是 ``sltp-``：只认 ``mir-`` 会漏配（干跑实测）。"""
    assert "mir-" in MIRROR_CID_PREFIXES
    assert "sltp-" in MIRROR_CID_PREFIXES
