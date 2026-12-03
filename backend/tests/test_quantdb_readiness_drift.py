"""QuantDB 就绪判据的回归测试。

锁的是 2026-09-20 改动的判据边界：

- **缺列 = 硬失败**（模型要用的列按名取不到，脚本必然崩）
- **整库列名漂移 = 放行 + 标记**（列都在，只是库里多了别的列）

曾经两者都走硬失败，代价是一个模型只因因子库新增了 9 列 OHLCV 基础列
就被永久锁死——注册表写着 ready，点下去必然失败。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from backend.services.engine.data_platform import (
    quantdb_factor_reader as qfr,
)
from backend.services.engine.inference import script_runner


class _Status:
    def __init__(self, columns: list[str], schema_hash: str = "livehash", ready: bool = True) -> None:
        self.columns = columns
        self.schema_hash = schema_hash
        self.ready = ready
        self.reason = None
        self.missing_required: list[str] = []
        self.min_date = "2016-01-04"
        self.max_date = "2026-09-18"


@pytest.fixture()
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """造一个只依赖 metadata 的 runner，把数据目录解析钉在临时目录。"""
    (tmp_path / "inference.py").write_text("")
    monkeypatch.setattr(
        script_runner, "_resolve_market_factor_data_dir", lambda _meta: str(tmp_path)
    )
    monkeypatch.setattr(script_runner, "_resolve_model_market", lambda _meta: "CN")
    return script_runner.InferenceScriptRunner(
        primary_model_dir=str(tmp_path), primary_data_dir=str(tmp_path), primary_model_id="mdl"
    )


def _arm(runner: Any, monkeypatch: pytest.MonkeyPatch, *, meta: dict, status: _Status) -> None:
    monkeypatch.setattr(runner, "_read_primary_metadata", lambda: meta)
    monkeypatch.setattr(script_runner, "_cached_describe", lambda _reader, _src: status)


_BASE_META = {"factor_source": "l1_factors", "factor_field_sources": {"f1": "vol_20"}}


def test_missing_mapped_field_fails_hard(runner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _arm(runner, monkeypatch, meta=_BASE_META, status=_Status(columns=["close", "amount"]))

    result = runner._query_quantdb_readiness(trade_date="")

    assert result["ready"] is False
    assert "vol_20" in result["detail"], "缺列必须指名道姓，否则无从修"


def test_hash_drift_with_all_columns_present_passes_with_marker(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = {**_BASE_META, "factor_schema_hash": "recordedhash"}
    _arm(runner, monkeypatch, meta=meta, status=_Status(columns=["close", "amount", "vol_20"]))

    result = runner._query_quantdb_readiness(trade_date="")

    assert result["ready"] is True
    assert "schema_drift" in result, "漂移必须可见——放行不等于无事发生"
    assert result["schema_drift"]["columns"] == 3


def test_matching_hash_reports_no_drift(runner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    meta = {**_BASE_META, "factor_schema_hash": "livehash"}
    _arm(runner, monkeypatch, meta=meta, status=_Status(columns=["close", "vol_20"]))

    result = runner._query_quantdb_readiness(trade_date="")

    assert result["ready"] is True
    assert "schema_drift" not in result


def test_empty_mapping_does_not_skip_the_check(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有 factor_field_sources 的老模型不能整个跳过缺列检查。

    实测：87 个 QuantDB 直读模型里 16 个（HK l1_factors，各 8 特征）映射为空。
    判据若只遍历映射，这些模型缺列时预检照样返回 ready=True，而执行侧按
    feature_columns 取数 → 缺列 → exit 2 —— 正是本检查要消灭的症状。
    """
    meta = {"factor_source": "l1_factors", "feature_columns": ["mom_5", "vol_20"]}
    _arm(runner, monkeypatch, meta=meta, status=_Status(columns=["close", "mom_5"]))

    result = runner._query_quantdb_readiness(trade_date="")

    assert result["ready"] is False, "映射为空不等于无列可查"
    assert "vol_20" in result["detail"], "缺列必须指名道姓"


def test_empty_mapping_with_all_columns_present_passes(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """反向守卫：列都在就不许误报（别把空映射修成恒失败）。"""
    meta = {"factor_source": "l1_factors", "feature_columns": ["mom_5", "vol_20"]}
    _arm(runner, monkeypatch, meta=meta, status=_Status(columns=["close", "mom_5", "vol_20"]))

    result = runner._query_quantdb_readiness(trade_date="")

    assert result["ready"] is True
    assert result["detail"] == "ok"


def test_out_of_range_trade_date_still_blocks(runner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """时效闸门不受本次改动影响：请求日期晚于数据覆盖范围仍须硬失败。"""
    meta = {**_BASE_META, "factor_schema_hash": "livehash"}
    _arm(runner, monkeypatch, meta=meta, status=_Status(columns=["close", "vol_20"]))

    result = runner._query_quantdb_readiness(trade_date="2026-09-25")

    assert result["ready"] is False
    assert result["latest_available_date"] == "2026-09-18"


# ── 已知空列：物化契约登记过的空列放行，未知空列仍硬失败 ──────────────
# 2026-12-03 实测：融合模型的 catboost 成员用了 f13_1128（f13_1128 是
# DATA_BLOCKED_COLUMNS 登记的上游断供列，2026-11-06 收入表刷新丢字段后整列空），
# 推理预检把它当「整列为空」硬失败 → 模型永久点不动。物化闸门早就对登记列放行，
# 推理闸门必须用同一份登记，否则两条闸门对同一列给出相反答案。


class _FakeDayReader:
    """read_day 返回全 NaN 的所需列（模拟整列为空）。"""

    def __init__(self, _path, market=None):
        self.path = _path

    def read_day(self, source, *, features, trade_date, feature_sources=None):
        return pd.DataFrame({name: [None, None] for name in features})


def _empty_col_runner(runner: Any, monkeypatch: pytest.MonkeyPatch, *, mapping: dict) -> Any:
    meta = {
        "factor_source": "l1_factors",
        "factor_field_sources": mapping,
        "feature_columns": list(mapping),
    }
    status = _Status(columns=["close", *mapping])
    status.max_date = "2026-12-31"  # 别让时效闸门先拦下，本测试盯空列闸门
    _arm(runner, monkeypatch, meta=meta, status=status)
    monkeypatch.setattr(qfr, "QuantDBFactorReader", _FakeDayReader)
    return runner._query_quantdb_readiness(trade_date="2026-12-01")


def test_registered_known_empty_column_passes_with_marker(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _empty_col_runner(
        runner, monkeypatch, mapping={"f13_1128": "factor1300:f13_1128"}
    )

    assert result["ready"] is True, "登记过的空列不许把模型锁死"
    assert result["known_empty_columns"] == ["f13_1128"], (
        "放行不等于无事发生：事实必须带到结果面"
    )


def test_unregistered_empty_column_still_fails_hard(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """守卫 2026-11-28 事故形态：未登记的空列照旧硬失败。"""
    result = _empty_col_runner(
        runner, monkeypatch, mapping={"rd_volume_stability_10d": "rd_mined:rd_volume_stability_10d"}
    )

    assert result["ready"] is False
    assert "整列为空" in result["detail"]
    assert "rd_volume_stability_10d" in result["detail"]
