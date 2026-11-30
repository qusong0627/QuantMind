"""2026-11-30 稳定性修复单测（异步受理进待核对 + 撤单 remark 反查 + 台账 broker）。

背景（盘中实测）：
* ``submit_order`` 默认异步受理（``QMT_ASYNC_ORDERS``），不等柜台号就回包；
  回填链（order_events/poller）一旦断供，单会无声悬空。修复：无柜台号的
  受理单进 ``qm:qmt:unverified`` 待核对清单，超时由 pipe_guard 告警。
* 异步受理未回填时调用方只有 remark，旧 ``cancel_order`` 空 order_id 直接
  抛错。修复：空号 + remark 时先在途委托按备注反查再撤。
* 压测单台账 ``broker`` 为空 → poller 的「未平 QMT 委托」查询（broker='qmt_exec'）
  永远命中不了 → 台账从不追平。修复：直连台账显式写 broker。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from backend.services.live_trading.services.qmt_exec_client import (
    QmtExecClient,
    QmtExecError,
)


class _FakeBackend:
    def __init__(
        self,
        *,
        submit_result: dict[str, Any] | None = None,
        orders: list[dict[str, Any]] | None = None,
    ) -> None:
        self.submit_calls: list[dict[str, Any]] = []
        self.cancel_calls: list[tuple[str, str]] = []
        self._submit_result = submit_result or {}
        self._orders = orders or []

    def submit_order(self, **kwargs: Any) -> dict[str, Any]:
        self.submit_calls.append(dict(kwargs))
        return dict(self._submit_result)

    def cancel_order(self, *, order_id: str, symbol: str = "") -> dict[str, Any]:
        self.cancel_calls.append((order_id, symbol))
        return {"success": True, "order_id": order_id}

    def query_orders(self, cancelable_only: bool = False) -> list[dict[str, Any]]:
        return [dict(o) for o in self._orders]


def _client(backend: _FakeBackend) -> QmtExecClient:
    client = QmtExecClient(enabled=True, account_id="10000001", timeout=1.0)
    client._get_backend = lambda cfg: backend  # type: ignore[method-assign]

    async def _noop_remember(*_a: Any, **_kw: Any) -> None:
        return None

    client._remember_remark = _noop_remember  # type: ignore[method-assign]
    client._remember_order_id = _noop_remember  # type: ignore[method-assign]
    client._record_order_row = _noop_remember  # type: ignore[method-assign]
    return client


def test_async_accept_without_order_id_goes_to_unverified():
    """受理成功但无柜台号 → 进待核对清单（防回填链断供时悬空）。"""
    backend = _FakeBackend(
        submit_result={"order_id": "", "accepted": True, "async": True}
    )
    client = _client(backend)
    recorded: dict[str, Any] = {}

    async def _remember_unverified(cid: str, **kw: Any) -> None:
        recorded["cid"] = cid
        recorded.update(kw)

    client._remember_unverified = _remember_unverified  # type: ignore[method-assign]

    result = asyncio.run(
        client.submit_order(
            symbol="002851.SZ",
            side="SELL",
            quantity=100,
            order_type="MARKET",
            price=0,
            client_order_id="cid-async-1",
        )
    )
    assert result.get("order_id") == ""
    assert recorded["cid"] == "cid-async-1"
    assert recorded["symbol"] == "002851.SZ"
    assert recorded["side"] == "SELL"
    assert recorded["quantity"] == 100


def test_async_accept_with_order_id_skips_unverified():
    """有柜台号 → 正常回填映射，不进待核对清单。"""
    backend = _FakeBackend(submit_result={"order_id": "14500", "async": True})
    client = _client(backend)

    async def _boom(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("有号时不应写待核对清单")

    client._remember_unverified = _boom  # type: ignore[method-assign]

    result = asyncio.run(
        client.submit_order(
            symbol="002851.SZ",
            side="SELL",
            quantity=100,
            order_type="MARKET",
            price=0,
            client_order_id="cid-async-2",
        )
    )
    assert result.get("order_id") == "14500"


def test_cancel_with_empty_id_and_remark_resolves_counter_id():
    """空 order_id + remark → 按备注反查在途委托号再撤。"""
    backend = _FakeBackend(
        orders=[
            {
                "order_remark": "qmabc123",
                "status": "SUBMITTED",
                "order_sysid": "14500",
                "order_id": "",
            },
        ]
    )
    client = _client(backend)
    out = asyncio.run(
        client.cancel_order(order_id="", symbol="002851.SZ", remark="qmabc123")
    )
    assert out["success"] is True
    assert backend.cancel_calls == [("14500", "002851.SZ")]


def test_cancel_with_empty_id_and_unknown_remark_raises():
    client = _client(_FakeBackend(orders=[]))
    with pytest.raises(QmtExecError) as excinfo:
        asyncio.run(
            client.cancel_order(order_id="", symbol="002851.SZ", remark="qm-none")
        )
    assert excinfo.value.code == "INVALID_ORDER_ID"
