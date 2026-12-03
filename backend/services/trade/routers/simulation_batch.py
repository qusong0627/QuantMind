from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from backend.services.trade_shared.deps import get_db, require_admin

router = APIRouter(prefix="/api/v1/simulation/batch", tags=["Simulation Batch Operations"])


@router.post("/step")
async def trigger_simulation_step(
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    auth: Any = Depends(require_admin),  # H2 加固：原匿名可代任意用户触发日终结算
):
    """**已停用**：旧结算器绕过 PG 台账，30 秒内会被权益对账覆盖。

    旧实现只改 Redis（``update_balance``），不写 ``sim_trades`` /
    ``simulation_position_lots`` / ``simulation_cash_ledger``；权益结算 worker
    每 30s 以 PG 台账为准 reconcile 并 autofix 回写 Redis，刚「成交」的买卖会
    凭空消失（2026-12-03 复核）。返回 410 而不是假装成功。

    生产调仓请由托管调度器执行（``simulation_hosted_scheduler``，按
    live_trade_config 的 sell_time/buy_time 触发）。
    """
    raise HTTPException(
        status_code=410,
        detail=(
            "simulation batch step is disabled: the legacy settler writes Redis "
            "without PG ledger entries and is overwritten by the 30s equity "
            "reconciliation. Use the hosted simulation scheduler instead."
        ),
    )
