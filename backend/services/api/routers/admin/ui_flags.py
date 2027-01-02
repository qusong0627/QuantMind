"""管理员 - 全局 UI 功能开关（多市场切换等）。

GET  /api/v1/admin/system/multi-market  读取开关状态
POST /api/v1/admin/system/multi-market  保存开关 {enabled}
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from backend.services.api.user_app.middleware.auth import require_admin
from backend.shared import ui_flags

router = APIRouter(dependencies=[Depends(require_admin)])


class MultiMarketRequest(BaseModel):
    enabled: bool


@router.get("/multi-market")
async def get_multi_market() -> dict[str, Any]:
    flags = ui_flags.get_ui_flags()
    return {
        "success": True,
        "data": {"enabled": bool(flags.get("multi_market_enabled", True))},
    }


@router.post("/multi-market")
async def set_multi_market(req: MultiMarketRequest) -> dict[str, Any]:
    flags = ui_flags.save_ui_flags({"multi_market_enabled": req.enabled})
    return {
        "success": True,
        "data": {"enabled": bool(flags.get("multi_market_enabled", True))},
    }
