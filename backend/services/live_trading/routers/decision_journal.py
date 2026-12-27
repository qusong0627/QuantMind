from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from backend.services.live_trading.services.smart_decision_persistence import (
    smart_decision_persistence,
)
from backend.services.trade_shared.deps import AuthContext, get_auth_context

router = APIRouter(prefix="/decision-journal", tags=["Smart Decision Journal"])

_KIND_LABEL = {
    "decision": "决策判定",
    "auto_execute": "自动执行",
    "manual_execute": "手动提交",
}
_DECISION_LABEL = {"EXECUTE": "执行", "REVIEW": "需确认", "HOLD": "暂缓"}
_REGIME_LABEL = {"attack": "进攻", "shock": "震荡", "defense": "防守", "crisis": "危机"}


class DecisionJournalEntryRequest(BaseModel):
    id: str = Field(..., min_length=1, max_length=128)
    at: datetime
    kind: str = Field(..., description="decision / auto_execute / manual_execute")
    decision: str = Field(..., description="EXECUTE / REVIEW / HOLD")
    regime: str = Field(..., description="attack / shock / defense / crisis")
    prediction_date: str = ""
    preview_hash: str = ""
    strategy_name: str = ""
    buy_count: int = 0
    sell_count: int = 0
    skipped_count: int = 0
    buy_amount: float = 0.0
    sell_amount: float = 0.0
    task_id: str | None = None
    error: str | None = None
    note: str | None = None


@router.get("")
async def list_decision_journal(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    filter: str | None = Query(None, description="all / auto / manual / hold / decision / executed"),
    decision: str | None = Query(None, description="EXECUTE / REVIEW / HOLD"),
    start: str | None = Query(None, description="起始日期 YYYY-MM-DD（含）"),
    end: str | None = Query(None, description="截止日期 YYYY-MM-DD（含）"),
    auth: AuthContext = Depends(get_auth_context),
):
    items, total = await smart_decision_persistence.list_entries(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        limit=limit,
        offset=offset,
        filter_key=filter,
        decision=decision,
        start=start,
        end=end,
        with_total=True,
    )
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
    }


@router.get("/export")
async def export_decision_journal(
    filter: str | None = Query(None),
    decision: str | None = Query(None),
    start: str | None = Query(None),
    end: str | None = Query(None),
    auth: AuthContext = Depends(get_auth_context),
):
    items = await smart_decision_persistence.list_entries(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        limit=2000,
        offset=0,
        filter_key=filter,
        decision=decision,
        start=start,
        end=end,
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "时间",
            "类型",
            "决策",
            "环境",
            "预测日",
            "买入笔数",
            "卖出笔数",
            "未生成笔数",
            "买入金额",
            "卖出金额",
            "任务ID",
            "任务状态",
            "结果说明",
        ]
    )
    for item in items:
        at_text = str(item.get("at") or "")
        if at_text:
            try:
                at_text = (
                    datetime.fromisoformat(at_text.replace("Z", "+00:00"))
                    .astimezone(timezone.utc)
                    .strftime("%Y-%m-%d %H:%M:%S")
                )
            except Exception:  # noqa: BLE001
                pass
        result_text = ""
        if item.get("error"):
            result_text = f"失败：{item['error']}"
        elif item.get("task_id"):
            result_text = (
                f"{item['task_id']} 状态 {item.get('task_status') or '-'}"
                + (f" 错误 {item['task_error_message']}" if item.get("task_error_message") else "")
            )
        else:
            result_text = str(item.get("note") or "")
        writer.writerow(
            [
                at_text,
                _KIND_LABEL.get(str(item.get("kind") or ""), str(item.get("kind") or "")),
                _DECISION_LABEL.get(str(item.get("decision") or ""), str(item.get("decision") or "")),
                _REGIME_LABEL.get(str(item.get("regime") or ""), str(item.get("regime") or "")),
                item.get("prediction_date") or "",
                item.get("buy_count") or 0,
                item.get("sell_count") or 0,
                item.get("skipped_count") or 0,
                f"{float(item.get('buy_amount') or 0):.2f}",
                f"{float(item.get('sell_amount') or 0):.2f}",
                item.get("task_id") or "",
                item.get("task_status") or "",
                result_text,
            ]
        )
    filename = f"decision_journal_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    # utf-8-sig 便于 Excel 直接识别中文
    content = ("\ufeff" + buffer.getvalue()).encode("utf-8")
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("")
async def create_decision_journal_entry(
    payload: DecisionJournalEntryRequest,
    auth: AuthContext = Depends(get_auth_context),
):
    entry = payload.model_dump()
    if entry.get("at") is None:
        entry["at"] = datetime.now(timezone.utc)
    saved = await smart_decision_persistence.upsert_entry(
        tenant_id=auth.tenant_id,
        user_id=auth.user_id,
        entry=entry,
    )
    return {"status": "success", "item": saved}
