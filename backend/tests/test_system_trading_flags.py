"""系统运行时交易开关：手机端「实盘展示」只认后端闸门 ENABLE_REAL_TRADING。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.services.api.routers import system as system_mod
from backend.shared import live_trading_gate


def _flags() -> dict:
    return asyncio.run(system_mod.system_trading_flags())


def test_flags_true(monkeypatch):
    monkeypatch.setattr(live_trading_gate, "is_real_trading_enabled", lambda: True)
    out = _flags()
    assert out["data"]["real_trading_enabled"] is True
    assert out["data"]["simulation_enabled"] is True


def test_flags_false(monkeypatch):
    monkeypatch.setattr(live_trading_gate, "is_real_trading_enabled", lambda: False)
    assert _flags()["data"]["real_trading_enabled"] is False


def test_flags_fail_closed(monkeypatch):
    def boom():
        raise RuntimeError("flag read failed")

    monkeypatch.setattr(live_trading_gate, "is_real_trading_enabled", boom)
    # 读取异常按未开启，绝不误报实盘可用
    assert _flags()["data"]["real_trading_enabled"] is False
