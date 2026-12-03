"""fused* 已恢复 rd_ 列过渡补丁的单元测试。"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
# patch 模块经 rd_mined_materialize 间接依赖这些重依赖；宿主机缺任一即整组跳过
for _mod in ("scipy", "sqlalchemy", "asyncpg"):
    pytest.importorskip(_mod)

from backend.scripts import patch_fused_recovered_rd as patch
from backend.shared.factor_identity import code_fingerprint

CODE = "import pandas as pd\n\ndef calculate_X():\n    return 1.0\n"
COLUMN = "rd_demo_5d"
FACTOR_ID = "f" * 32


def _series(days: dict[str, list[float]], symbols: list[str]):
    import pandas as pd

    index = [(day, symbol) for day, values in days.items() for symbol in symbols]
    values = [v for values in days.values() for v in values]
    return pd.Series(values, index=pd.MultiIndex.from_tuples(index))


def _make_registry(tmp_path):
    code_dir = tmp_path / "registry"
    code_dir.mkdir()
    (code_dir / f"{COLUMN}.py").write_text(CODE, encoding="utf-8")
    manifest = {
        "entries": [
            {
                "column": COLUMN,
                "factor_id": FACTOR_ID,
                "factor_name": "X",
                "code_fp": code_fingerprint(CODE),
                "file": f"{COLUMN}.py",
            }
        ]
    }
    path = code_dir / "_recovered_manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return patch._load_registry(path)


def _make_dataset(tmp_path):
    import pandas as pd

    dataset = tmp_path / "fused_demo"
    prev = dataset / "dt=20261201"
    target = dataset / "dt=20261202"
    prev.mkdir(parents=True)
    target.mkdir(parents=True)
    pd.DataFrame(
        {
            "symbol": ["600000.SH", "600001.SH"],
            COLUMN: [0.5, 0.6],
        }
    ).to_parquet(prev / "data.parquet", index=False)
    pd.DataFrame(
        {
            "symbol": ["600000.SH", "600001.SH"],
            COLUMN: [float("nan"), float("nan")],
        }
    ).to_parquet(target / "data.parquet", index=False)
    return dataset


def _patch_compute(monkeypatch, days):
    def fake_compute(row, h5_path, *, timeout):
        return _series(days, ["SH600000", "SH600001"])

    monkeypatch.setattr(patch.materializer, "_resolve_tail_h5", lambda _d: "face.h5")
    monkeypatch.setattr(patch.materializer, "_compute_factor_values", fake_compute)


def test_fill_empty_column_with_validation(monkeypatch, tmp_path):
    registry = _make_registry(tmp_path)
    dataset = _make_dataset(tmp_path)
    _patch_compute(
        monkeypatch,
        {"2026-12-01": [0.5, 0.6], "2026-12-02": [0.7, 0.8]},
    )
    result = patch.patch_dataset(dataset, registry)
    assert result["status"] == "patched"
    assert result["filled"] == {COLUMN: 2}

    import pandas as pd

    out = pd.read_parquet(dataset / "dt=20261202" / "data.parquet")
    assert out[COLUMN].tolist() == [0.7, 0.8]
    assert (dataset / "dt=20261202" / "data.parquet.bak-20261202").is_file()


def test_validation_failure_refuses_to_write(monkeypatch, tmp_path):
    registry = _make_registry(tmp_path)
    dataset = _make_dataset(tmp_path)
    _patch_compute(
        monkeypatch,
        {"2026-12-01": [9.0, 9.0], "2026-12-02": [0.7, 0.8]},
    )
    result = patch.patch_dataset(dataset, registry)
    assert result["status"] == "no_fill"
    assert COLUMN in result["rejected"]

    import pandas as pd

    out = pd.read_parquet(dataset / "dt=20261202" / "data.parquet")
    assert out[COLUMN].isna().all()


def test_filled_column_is_not_overwritten(monkeypatch, tmp_path):
    registry = _make_registry(tmp_path)
    dataset = _make_dataset(tmp_path)
    import pandas as pd

    target = dataset / "dt=20261202" / "data.parquet"
    frame = pd.read_parquet(target)
    frame[COLUMN] = [1.0, 2.0]
    frame.to_parquet(target, index=False)
    result = patch.patch_dataset(dataset, registry)
    assert result["status"] == "nothing_to_fill"

    out = pd.read_parquet(target)
    assert out[COLUMN].tolist() == [1.0, 2.0]
