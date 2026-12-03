"""融合模型就绪检查：逐成员按各自数据面判定（2026-12-03 修复的回归测试）。

背景：``_inherit_data_plane_from_members`` 对 ``quantdb_dir`` / ``factor_source``
**分别**取多数票。跨数据面成员会拼出一个实际不存在的组合（实测：
/data/quantcustom + factor_dictionary），预检报「No parquet files found」——
模型建得出来却永远点不动，而每个成员各自都是就绪的。修复后融合就绪按成员
各自 metadata 检查；成员数据日不一致时取**最早**的最新可用日供日期回退。
"""

from __future__ import annotations

import json
from pathlib import Path

from backend.services.engine.inference import script_runner


def _member(
    root: Path,
    mid: str,
    *,
    data_source: str = "quantdb_factors",
    factor_source: str = "l1_factors",
    is_ensemble: bool = False,
) -> Path:
    d = root / mid
    d.mkdir()
    (d / "metadata.json").write_text(
        json.dumps(
            {
                "data_source": data_source,
                "factor_source": factor_source,
                "feature_columns": ["f1"],
                "is_ensemble": is_ensemble,
            }
        ),
        encoding="utf-8",
    )
    return d


def _ensemble(root: Path, members: list[Path]) -> Path:
    d = root / "ens"
    d.mkdir()
    (d / "ensemble_config.json").write_text(
        json.dumps(
            {"models": [{"model_id": p.name, "model_dir": str(p)} for p in members]}
        ),
        encoding="utf-8",
    )
    (d / "metadata.json").write_text(
        json.dumps({"is_ensemble": True, "data_source": "quantdb_factors"}),
        encoding="utf-8",
    )
    return d


def _runner(model_dir: Path) -> script_runner.InferenceScriptRunner:
    return script_runner.InferenceScriptRunner(
        primary_model_dir=str(model_dir),
        primary_data_dir=str(model_dir),
        primary_model_id="ens",
    )


class TestEnsembleReadiness:
    def test_all_members_ready_is_ready(self, tmp_path, monkeypatch):
        m1 = _member(tmp_path, "m1")
        m2 = _member(tmp_path, "m2", factor_source="factor_dictionary")
        ens = _ensemble(tmp_path, [m1, m2])
        monkeypatch.setattr(
            script_runner.InferenceScriptRunner,
            "_query_quantdb_readiness",
            lambda self, trade_date: {"ready": True, "detail": "ok"},
        )

        label, result = _runner(ens).query_readiness(trade_date="2026-12-02")

        assert label == "融合成员数据就绪"
        assert result["ready"] is True

    def test_stale_member_yields_min_available_date(self, tmp_path, monkeypatch):
        m1 = _member(tmp_path, "m1")
        m2 = _member(tmp_path, "m2", factor_source="factor_dictionary")
        ens = _ensemble(tmp_path, [m1, m2])

        def fake(self, trade_date):
            if self.primary_model_id == "m1":
                return {"ready": True, "detail": "ok"}
            return {
                "ready": False,
                "reason": "factor_stale",
                "detail": "最新只到 2026-12-01",
                "latest_available_date": "2026-12-01",
            }

        monkeypatch.setattr(
            script_runner.InferenceScriptRunner, "_query_quantdb_readiness", fake
        )

        _, result = _runner(ens).query_readiness(trade_date="2026-12-02")

        assert result["ready"] is False
        assert result["latest_available_date"] == "2026-12-01"
        assert "m2" in result["detail"]  # 指名到成员，排障不用猜

    def test_hard_member_failure_is_named(self, tmp_path, monkeypatch):
        m1 = _member(tmp_path, "m1")
        ens = _ensemble(tmp_path, [m1])
        monkeypatch.setattr(
            script_runner.InferenceScriptRunner,
            "_query_quantdb_readiness",
            lambda self, trade_date: {
                "ready": False,
                "detail": "missing mapped fields: ['x']",
            },
        )

        _, result = _runner(ens).query_readiness(trade_date="2026-12-02")

        assert result["ready"] is False
        assert "m1" in result["detail"]
        assert "missing mapped fields" in result["detail"]

    def test_nested_ensemble_member_is_rejected(self, tmp_path):
        inner = _member(tmp_path, "inner", is_ensemble=True)
        ens = _ensemble(tmp_path, [inner])

        _, result = _runner(ens).query_readiness(trade_date="2026-12-02")

        assert result["ready"] is False
        assert "嵌套融合" in result["detail"]

    def test_missing_member_dir_is_rejected(self, tmp_path):
        ens = tmp_path / "ens"
        ens.mkdir()
        (ens / "ensemble_config.json").write_text(
            json.dumps(
                {"models": [{"model_id": "gone", "model_dir": str(tmp_path / "gone")}]}
            ),
            encoding="utf-8",
        )
        (ens / "metadata.json").write_text(
            json.dumps({"is_ensemble": True}), encoding="utf-8"
        )

        _, result = _runner(ens).query_readiness(trade_date="2026-12-02")

        assert result["ready"] is False
        assert "gone" in result["detail"]
