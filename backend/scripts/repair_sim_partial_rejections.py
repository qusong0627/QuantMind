#!/usr/bin/env python3
"""对账修复：已有成交却被标成 rejected 的模拟盘订单。

背景
----
旧撮合在部分成交后重试失败时，`mark_rejected()` 无条件把整单改成
`rejected`，导致 `sim_orders.filled_quantity`、`sim_trades` 和订单状态三处
互相矛盾（典型：成交 100 股，订单却显示 rejected）。

新撮合已改为「报价驱动、全额成交」，不再产生新的部分成交。本脚本只修历史
数据，规则如下：

- 以 `sim_trades` 汇总的实际成交为唯一真相；
- 实际成交 > 0 且状态为 rejected/cancelled -> `cancelled`（剩余量撤销），
  保留全部成交记录；
- 实际成交 >= 委托量且状态仍为 pending/rejected -> `filled`；
- 实际成交为 0 的 rejected 订单不动；
- 同时用成交汇总回填 filled_quantity/filled_value/average_price/order_value/
  commission/total_fee，并同步 `simulation_orders` 投影状态。

用法
----
    python backend/scripts/repair_sim_partial_rejections.py            # dry-run
    python backend/scripts/repair_sim_partial_rejections.py --apply    # 备份后落库

幂等：重复执行结果一致；`--apply` 会先把受影响行备份到
`qm_backup_<ts>_sim_orders` / `qm_backup_<ts>_simulation_orders`。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import bindparam, select, text  # noqa: E402

from backend.services.simulation.models.order import (  # noqa: E402
    OrderStatus,
    SimOrder,
)
from backend.services.simulation.models.order_v2 import (  # noqa: E402
    SimulationOrderV2,
)
from backend.services.simulation.models.trade import SimTrade  # noqa: E402
from backend.shared.database_manager_v2 import get_session  # noqa: E402
from backend.shared.utc_datetime import utc_now  # noqa: E402

_EPS = 1e-6
_MONEY_EPS = 0.01
_SUSPECT_STATUSES = (
    OrderStatus.REJECTED,
    OrderStatus.PENDING,
    OrderStatus.CANCELLED,
)


def _as_float(value) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


async def _load_trades(session, order_id) -> list[SimTrade]:
    rows = await session.execute(select(SimTrade).where(SimTrade.order_id == order_id))
    return list(rows.scalars().all())


def _build_plan(order: SimOrder, trades: list[SimTrade]) -> dict | None:
    trade_qty = sum(_as_float(t.quantity) for t in trades)
    if trade_qty <= _EPS:
        return None

    trade_value = sum(_as_float(t.trade_value) for t in trades)
    commission = sum(_as_float(t.commission) for t in trades)
    stamp_duty = sum(_as_float(t.stamp_duty) for t in trades)
    transfer_fee = sum(_as_float(t.transfer_fee) for t in trades)
    total_fee = sum(_as_float(t.total_fee) for t in trades)
    if total_fee <= _EPS:
        total_fee = commission + stamp_duty + transfer_fee

    quantity = _as_float(order.quantity)
    old_filled = _as_float(order.filled_quantity)
    old_filled_value = _as_float(order.filled_value)
    old_order_value = _as_float(order.order_value)
    old_commission = _as_float(order.commission)
    old_total_fee = _as_float(order.total_fee)
    old_status = str(getattr(order.status, "value", order.status) or "")

    # 仍处于 pending 的部分成交单可能还在重试，不能由对账脚本提前撤掉；
    # 只有「已全部成交但状态没收口」的 pending 才自动修成 filled。
    if old_status == OrderStatus.PENDING.value and trade_qty + _EPS < quantity:
        return None

    target_status = (
        OrderStatus.FILLED.value
        if trade_qty + _EPS >= quantity
        else OrderStatus.CANCELLED.value
    )
    average_price = trade_value / trade_qty if trade_qty > 0 else 0.0

    needs_update = (
        target_status != old_status
        or abs(trade_qty - old_filled) > _EPS
        or abs(trade_value - old_filled_value) > _MONEY_EPS
        or abs(trade_value - old_order_value) > _MONEY_EPS
        or abs(commission - old_commission) > _MONEY_EPS
        or abs(total_fee - old_total_fee) > _MONEY_EPS
    )
    if not needs_update:
        return None

    return {
        "order_db_id": int(order.id),
        "order_id": str(order.order_id),
        "tenant_id": order.tenant_id,
        "user_id": order.user_id,
        "symbol": order.symbol,
        "quantity": quantity,
        "old_status": old_status,
        "old_filled_quantity": old_filled,
        "trade_quantity": trade_qty,
        "target_status": target_status,
        "filled_value": trade_value,
        "average_price": average_price,
        "commission": commission,
        "total_fee": total_fee,
    }


async def _collect_plans(session) -> list[dict]:
    orders = (
        (
            await session.execute(
                select(SimOrder)
                .where(SimOrder.filled_quantity > 0)
                .where(SimOrder.status.in_(_SUSPECT_STATUSES))
                .order_by(SimOrder.id.asc())
            )
        )
        .scalars()
        .all()
    )

    plans: list[dict] = []
    for order in orders:
        plan = _build_plan(order, await _load_trades(session, order.order_id))
        if plan is not None:
            plans.append(plan)
    return plans


async def _backup(session, plans: list[dict]) -> tuple[str, str]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    orders_table = f"qm_backup_{stamp}_sim_orders"
    projections_table = f"qm_backup_{stamp}_simulation_orders"

    order_ids = [plan["order_db_id"] for plan in plans]
    public_ids = [plan["order_id"] for plan in plans]
    await session.execute(
        text(
            f"CREATE TABLE {orders_table} AS SELECT * FROM sim_orders WHERE id IN :ids"
        ).bindparams(bindparam("ids", expanding=True)),
        {"ids": order_ids},
    )
    await session.execute(
        text(
            f"CREATE TABLE {projections_table} AS "
            "SELECT * FROM simulation_orders WHERE order_id::text IN :ids"
        ).bindparams(bindparam("ids", expanding=True)),
        {"ids": public_ids},
    )
    return orders_table, projections_table


async def _apply_plans(session, plans: list[dict]) -> None:
    for plan in plans:
        order = await session.get(SimOrder, plan["order_db_id"])
        if order is None:
            continue
        target_status = OrderStatus(plan["target_status"])
        order.status = target_status
        order.filled_quantity = plan["trade_quantity"]
        order.filled_value = plan["filled_value"]
        order.average_price = plan["average_price"]
        order.order_value = plan["filled_value"]
        order.commission = plan["commission"]
        order.total_fee = plan["total_fee"]
        if target_status is OrderStatus.FILLED:
            order.filled_at = order.filled_at or utc_now()
            order.cancelled_at = None
        else:
            order.cancelled_at = order.cancelled_at or utc_now()
        note = (
            f"[repair] trades={plan['trade_quantity']:.0f} "
            f"status {plan['old_status']}->{plan['target_status']}"
        )
        order.remarks = f"{order.remarks or ''} {note}".strip()[:500]

        projection = (
            await session.execute(
                select(SimulationOrderV2)
                .where(SimulationOrderV2.order_id == order.order_id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if projection is not None:
            projection.status = plan["target_status"]
            projection.rejected_reason = (
                None
                if target_status is OrderStatus.FILLED
                else f"remainder_cancelled: legacy partial fill ({note})"[:500]
            )


async def _run(apply: bool) -> int:
    async with get_session(read_only=not apply) as session:
        plans = await _collect_plans(session)
        if not plans:
            print("no rows need repair")
            return 0

        for plan in plans:
            print(json.dumps(plan, ensure_ascii=False, default=str))

        if not apply:
            print(
                f"\n[DRY-RUN] {len(plans)} order(s) need repair; "
                "re-run with --apply to write changes."
            )
            return 0

        orders_table, projections_table = await _backup(session, plans)
        print(f"\nbackup: {orders_table}, {projections_table}")
        await _apply_plans(session, plans)
        await session.commit()
        print(f"[APPLIED] repaired {len(plans)} order(s)")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write changes (default: dry-run)",
    )
    args = parser.parse_args()
    return asyncio.run(_run(args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
