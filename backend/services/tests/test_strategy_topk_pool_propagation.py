"""回归测试：策略 TOPK 与股票池修改在保存、模板同步与模拟盘全链路生效。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.services.simulation.engine import SimulationEngine
from backend.shared.strategy_config_parser import (
    extract_strategy_config_kwargs,
    resolve_strategy_pool_ref,
    strip_system_sync_tag,
)
from backend.shared.strategy_template_sync import (
    _template_metadata,
    sync_builtin_templates,
)


def test_extract_kwargs_supports_module_constants_and_stock_pool():
    code = """
TOPK = 12
N_DROP = 3
POOL = "pool:csi1000"

STRATEGY_CONFIG = {
    "class": "TopkDropoutStrategy",
    "kwargs": {
        "signal": "<PRED>",
        "topk": TOPK,
        "n_drop": N_DROP,
        "stock_pool": POOL,
        "dynamic_expr": some_func(),
    },
}
"""
    kwargs = extract_strategy_config_kwargs(code)
    assert kwargs["topk"] == 12
    assert kwargs["n_drop"] == 3
    assert kwargs["pool_id"] == "pool:csi1000"
    assert kwargs["stock_pool"] == "pool:csi1000"


def test_extract_kwargs_supports_ctx_stock_pool():
    code = """
def on_init(ctx):
    ctx.stock_pool = "pool:csi500"
"""
    kwargs = extract_strategy_config_kwargs(code)
    assert kwargs["pool_id"] == "pool:csi500"
    assert kwargs["stock_pool"] == "pool:csi500"
    assert resolve_strategy_pool_ref(code_str=code) == "pool:csi500"


def test_template_metadata_uses_real_topk_from_code_not_hardcoded_50():
    tpl = SimpleNamespace(
        id="momentum",
        name="动量策略",
        description="desc",
        category="basic",
        difficulty="beginner",
        sort=10,
        code='STRATEGY_CONFIG = {"kwargs": {"topk": 30, "n_drop": 5}}',
    )
    meta = _template_metadata(tpl)
    assert meta["parameters"]["topk"] == 30
    assert meta["parameters"]["n_drop"] == 5


@pytest.mark.anyio
async def test_edited_strategy_with_stripped_system_sync_not_overwritten(monkeypatch):
    templates = [
        SimpleNamespace(
            id="standard_topk",
            name="默认 Top-K 选股策略",
            description="系统模板",
            category="basic",
            difficulty="beginner",
            sort=1,
            code='STRATEGY_CONFIG = {"kwargs": {"topk": 50}}',
        )
    ]
    saved: list[dict] = []

    class _Svc:
        def list(self, user_id=None):
            return [
                {
                    "id": "101",
                    "name": "默认 Top-K 选股策略",
                    "parameters": {"strategy_type": "standard_topk", "topk": 10},
                    "tags": strip_system_sync_tag(
                        ["basic", "beginner", "SystemSync", "template:standard_topk"]
                    ),
                }
            ]

        async def save(self, **kwargs):
            saved.append(kwargs)

    monkeypatch.setattr(
        "backend.shared.strategy_template_sync._load_templates", lambda: templates
    )
    monkeypatch.setattr(
        "backend.shared.strategy_template_sync._storage_service", lambda: _Svc()
    )

    count = await sync_builtin_templates("1")
    assert count == 0
    assert saved == []


@pytest.mark.asyncio
async def test_simulation_load_strategy_config_reads_code_topk_and_pool_over_stale_params():
    storage = MagicMock()
    storage.get = AsyncMock(
        return_value={
            "parameters": {"topk": 50, "pool_id": "pool:old_pool"},
            "code": (
                "TOPK = 10\n"
                "STRATEGY_CONFIG = {'kwargs': {'topk': TOPK, 'stock_pool': 'pool:csi1000'}}"
            ),
        }
    )
    with patch(
        "backend.services.simulation.engine.get_strategy_storage_service",
        return_value=storage,
    ):
        engine = SimulationEngine()
        cfg = await engine._load_strategy_config(None, "42", "00000001")
        overridden = await engine._load_strategy_config(
            None,
            "42",
            "00000001",
            params_override={"topk": 8, "pool_id": "pool:csi300"},
        )

    assert cfg.topk == 10
    assert cfg.pool_id == "pool:csi1000"
    assert overridden.topk == 8
    assert overridden.pool_id == "pool:csi300"
