"""截面预处理二级缓存测试。"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pandas as pd

_TRAINING_DIR = Path(__file__).resolve().parents[2] / "docker" / "training"
if str(_TRAINING_DIR) not in sys.path:
    sys.path.insert(0, str(_TRAINING_DIR))

from data.prep_cache import build_prep_cache_key, read_prep_cache  # noqa: E402
from data.splits import preprocess_frame  # noqa: E402


def _frame() -> pd.DataFrame:
    return pd.DataFrame({
        "trade_date": pd.to_datetime(["2024-01-02"] * 40 + ["2024-01-03"] * 40),
        "symbol": [f"S{i:03d}" for i in range(80)],
        "f1": [float(i) for i in range(80)],
        "f2": [float(i % 7) for i in range(80)],
        "label": [0.01 * (i % 3 - 1) for i in range(80)],
    })


def test_prep_cache_roundtrip() -> None:
    with tempfile.TemporaryDirectory() as td:
        cfg = {"enabled": True, "winsor": True}
        feats = ["f1", "f2"]

        first = _frame()
        first.attrs["qm_train_cache_key"] = "src-test"
        first.attrs["qm_train_cache_dir"] = td
        out1 = preprocess_frame(first, feats, cfg)
        files = list(Path(td).glob("prep_*.parquet"))
        assert len(files) == 1

        second = _frame()
        second.attrs["qm_train_cache_key"] = "src-test"
        second.attrs["qm_train_cache_dir"] = td
        out2 = preprocess_frame(second, feats, cfg)
        pd.testing.assert_frame_equal(
            out1.reset_index(drop=True), out2.reset_index(drop=True), check_dtype=False
        )
        # 直接确认缓存可读
        key = build_prep_cache_key("src-test", feats, {
            "enabled": True, "winsor": True, "fill_value": "median", "standardize": "zscore"
        })
        cached = read_prep_cache(td, key, expected_rows=80, features=feats)
        assert cached is not None and len(cached) == 80


def test_prep_cache_key_invalidates() -> None:
    kw = {"enabled": True, "winsor": True}
    a = build_prep_cache_key("src", ["f1", "f2"], kw)
    b = build_prep_cache_key("src", ["f1"], kw)
    c = build_prep_cache_key("src2", ["f1", "f2"], kw)
    d = build_prep_cache_key("src", ["f1", "f2"], {"enabled": True, "winsor": False})
    assert len({a, b, c, d}) == 4


def test_prep_cache_rejects_wrong_rows() -> None:
    with tempfile.TemporaryDirectory() as td:
        cfg = {"enabled": True, "winsor": True}
        df = _frame()
        df.attrs["qm_train_cache_key"] = "src"
        df.attrs["qm_train_cache_dir"] = td
        preprocess_frame(df, ["f1"], cfg)
        key = build_prep_cache_key("src", ["f1"], {
            "enabled": True, "winsor": True, "fill_value": "median", "standardize": "zscore"
        })
        assert read_prep_cache(td, key, expected_rows=999, features=["f1"]) is None
