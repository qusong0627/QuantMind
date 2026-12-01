"""P1-2 Tier0 审计与 walk-forward。"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.scripts.eval.model_audit import (
    audit_model_artifact,
    walkforward_stats,
)


def _meta(**overrides):
    base = {
        "run_id": "run-1",
        "model_type": "lightgbm",
        "train_start": "2024-01-01",
        "train_end": "2024-12-31",
        "test_start": "2025-01-02",
        "test_end": "2025-06-30",
        "features": ["f1", "f2"],
        "target_spec": {"mode": "regression"},
    }
    base.update(overrides)
    return base


def _artifact(tmp_path: Path) -> Path:
    path = tmp_path / "model.pkl"
    path.write_bytes(b"model")
    return path


@pytest.mark.unit
def test_audit_passes_complete_artifact(tmp_path):
    _artifact(tmp_path)
    out = audit_model_artifact(_meta(), tmp_path)
    assert out["blocked"] is False
    assert out["critical_failed"] == []
    assert out["test_days"] >= 20


@pytest.mark.unit
def test_audit_blocks_time_inversion(tmp_path):
    _artifact(tmp_path)
    out = audit_model_artifact(
        _meta(train_end="2025-06-01", test_start="2025-01-02"), tmp_path
    )
    assert out["blocked"] is True
    assert "time_order" in out["critical_failed"]


@pytest.mark.unit
def test_audit_blocks_label_leak(tmp_path):
    _artifact(tmp_path)
    out = audit_model_artifact(_meta(features=["f1", "label"]), tmp_path)
    assert out["blocked"] is True
    assert "label_leak" in out["critical_failed"]


@pytest.mark.unit
def test_audit_blocks_missing_artifact(tmp_path):
    out = audit_model_artifact(_meta(), tmp_path)
    assert out["blocked"] is True
    assert "artifact_present" in out["critical_failed"]


@pytest.mark.unit
def test_external_model_without_provenance_is_warning(tmp_path):
    _artifact(tmp_path)
    meta = {
        "model_type": "LightGBM",
        "hub_name": "quantdb",
        "source": "hub",
    }
    out = audit_model_artifact(meta, tmp_path)
    assert out["blocked"] is False
    assert out["warnings"]
    assert out["test_days"] == 0


@pytest.mark.unit
def test_walkforward_requires_three_vintages():
    out = walkforward_stats({"eval_report": {"by_split": {"t1": {"mean": 0.05}}}})
    assert out["sufficient"] is False
    assert "3" in out["reason"]


@pytest.mark.unit
def test_walkforward_pass_rate():
    meta = {
        "eval_report": {
            "by_split": {
                "v1": {"mean": 0.05},
                "v2": {"mean": 0.03},
                "v3": {"mean": -0.01},
            }
        }
    }
    out = walkforward_stats(meta)
    assert out["sufficient"] is True
    assert out["n_vintages"] == 3
    assert out["n_passed"] == 2
    assert out["passes"] is True


@pytest.mark.unit
def test_walkforward_classification_uses_auc():
    meta = {
        "eval_report": {
            "by_split": {
                "v1": {"auc": 0.60},
                "v2": {"auc": 0.45},
                "v3": {"auc": 0.55},
            }
        }
    }
    out = walkforward_stats(meta, target_mode="classification")
    assert out["n_passed"] == 2
    assert out["passes"] is True
