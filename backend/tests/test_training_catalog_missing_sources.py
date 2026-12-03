"""缺失的因子源不得把训练数据源接口整体打挂。

2026-12-03 线上复现：CN 注册了 10 个因子源，盘上只有 4 个
（l1_factors / l2_factors / l1_l2_factors / factor_dictionary）。
``GET /api/v1/admin/training-data/sources?market=CN`` 直接 500：
``QuantDBFactorError: Unsupported factor source 'l1_batch1_factors'``。
根因是读路径 ``_cached_factor_sources()`` 对每个源调用
``source_path()`` → ``validate_source()``，动态源目录不存在就抛异常，
一个缺失源打挂整个响应；``POST /sources/refresh``（“刷新字段”）的
``discover()`` 同样逐源 ``describe()``，也走同一条抛异常路径。

这里锁三条契约（全部用假会话/临时目录，不碰真库）：
1. 源列表对缺失目录降级为「未就绪 + 目录不存在」，其余源照常返回；
2. 状态表里的陈旧行不能把已消失的目录重新显示成就绪；
3. ``discover()`` 对缺失的注册源返回未就绪状态而不是抛异常；
   对照：标签/泄漏库与非法命名仍然硬拦（修复不能把安全边界带松）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.services.api.routers.admin import quantdb_factor_catalog as qfc
from backend.services.engine.data_platform import quantdb_factor_reader as qfr
from backend.services.engine.data_platform.quantdb_factor_reader import (
    EXCLUDED_FROM_TRAINING,
    QuantDBFactorError,
    QuantDBFactorReader,
    REQUIRED_COLUMNS,
)

_MISSING = "l1_batch1_factors"


class _Rows:
    """与 SQLAlchemy Result 的 mappings()/all() 同形的最小结果集。"""

    def __init__(self, rows=()):
        self._rows = list(rows)

    def mappings(self) -> _Rows:
        return self

    def all(self) -> list:
        return list(self._rows)


class _FakeSession:
    """源状态查询返回注入行；其余 SQL（DDL 等）返回空结果。"""

    def __init__(self, rows=()):
        self._rows = rows

    async def execute(self, statement, params=None) -> _Rows:
        return _Rows(self._rows)


def _status_row(source: str, *, files: int = 0, ready: bool = False) -> dict:
    return {
        "dataset_id": source,
        "files": files,
        "column_count": 0,
        "schema_hash": "",
        "min_date": None,
        "max_date": None,
        "ready": ready,
        "missing_required": "[]",
        "reason": None,
        "refreshed_at": None,
    }


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch) -> Path:
    """隔离的数据根：只建 l1_factors 目录，动态源目录缺失。"""
    root = tmp_path / "quantdb"
    (root / "6_ml_datasets" / "l1_factors" / "dt=20261201").mkdir(parents=True)
    monkeypatch.setenv("QM_QUANTDB_DATA_DIR", str(root))
    return root


@pytest.mark.unit
@pytest.mark.asyncio
async def test_missing_registered_source_degrades_instead_of_500(data_dir, monkeypatch):
    """一个缺失源只降级自己：列表 200，缺失项给出「目录不存在」。"""
    monkeypatch.setattr(
        qfc, "sources_for_market", lambda _market: ("l1_factors", _MISSING)
    )

    statuses = await qfc._cached_factor_sources(_FakeSession(), "CN")

    assert set(statuses) == {"l1_factors", _MISSING}
    present = statuses["l1_factors"]
    assert present["ready"] is False
    assert "尚未刷新" in (present["reason"] or "")

    missing = statuses[_MISSING]
    assert missing["ready"] is False
    assert missing["files"] == 0
    assert missing["path"].endswith(f"6_ml_datasets/{_MISSING}")
    assert "目录不存在" in (missing["reason"] or "")
    assert missing["missing_required"] == list(REQUIRED_COLUMNS)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stale_cache_row_cannot_resurrect_a_vanished_directory(
    data_dir, monkeypatch
):
    """状态表里的旧行（files>0、ready=True）不能把已消失的目录报成就绪。"""
    monkeypatch.setattr(
        qfc, "sources_for_market", lambda _market: ("l1_factors", _MISSING)
    )
    stale = _status_row(_MISSING, files=2643, ready=True)

    statuses = await qfc._cached_factor_sources(_FakeSession([stale]), "CN")

    missing = statuses[_MISSING]
    assert missing["ready"] is False
    assert missing["files"] == 0
    assert "目录不存在" in (missing["reason"] or "")


@pytest.mark.unit
def test_discover_reports_missing_source_instead_of_raising(data_dir, monkeypatch):
    """刷新字段：缺失的注册源返回未就绪状态，其余源照常扫描。"""
    monkeypatch.setitem(qfr.MARKET_FACTOR_SOURCES, "CN", ("l1_factors", _MISSING))
    reader = QuantDBFactorReader(data_dir=data_dir, market="CN")

    discovered = reader.discover("CN")

    assert "l1_factors" in discovered
    missing = discovered[_MISSING]
    assert missing["ready"] is False
    assert "目录不存在" in (missing["reason"] or "")


@pytest.mark.unit
def test_describe_keeps_hard_blocks_for_leaky_and_illegal_sources(data_dir):
    """对照：标签/泄漏库与非法命名仍然抛，修复不能把安全边界带松。"""
    reader = QuantDBFactorReader(data_dir=data_dir, market="CN")

    assert "features_daily" in EXCLUDED_FROM_TRAINING
    with pytest.raises(QuantDBFactorError):
        reader.describe("features_daily")
    with pytest.raises(QuantDBFactorError):
        reader.describe("bad-name")
