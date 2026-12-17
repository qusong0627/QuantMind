"""DL 时序推理必须复现训练侧截面预处理（回归：TFT 线上分数整体漂移）。

训练侧（docker/training/data/splits.py::_prepare_arrays + preprocessing.py）在
``preprocessing.enabled`` 时先按日截面缩尾 + Z-score，再用训练集 mean/std 标准化。
推理模板的 ``_predict_dl_sequence`` 旧实现只做 ``_apply_feat_norm``，时序模型
（NativeTFT/GRU/LSTM/TCN…）线上分数因此整体漂移：实测 TFT 线上 mean≈0.12、
std≈0.15，而训练产物 mean≈0.002、std≈0.048，两者排序 Spearman≈0.02。

本文件锁定：时序窗口必须先逐日截面预处理，再做 feat_norm。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_BACKEND = Path(__file__).resolve().parents[1]
_TEMPLATE = (
    _BACKEND / "services" / "engine" / "inference" / "templates" / "inference_parquet.py"
)


def _load_template():
    spec = importlib.util.spec_from_file_location("inference_parquet_tpl", _TEMPLATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_sequence_path_preprocesses_before_feat_norm():
    """静态护栏：截面预处理必须在 feat_norm 之前。"""
    src = _TEMPLATE.read_text(encoding="utf-8")
    body = src[src.index("def _predict_dl_sequence") : src.index("def load_window_data")]
    assert "_cross_sectional_preprocess_inline" in body
    assert body.index("_cross_sectional_preprocess_inline") < body.index(
        "_apply_feat_norm"
    )


def test_sequence_input_matches_train_pipeline():
    """行为护栏：窗口逐日截面 Z-score 后再 feat_norm 才还原训练输入分布。"""
    pytest.importorskip("torch")
    import torch.nn as nn

    mod = _load_template()
    feats = ["f1", "f2"]
    dates = ["2026-10-13", "2026-10-14"]
    symbols = [f"{i:06d}.SZ" for i in range(12)]
    rng = np.random.default_rng(7)
    rows = []
    for d in dates:
        for s in symbols:
            rows.append(
                {
                    "symbol": s,
                    "trade_date": d,
                    "f1": rng.normal(10, 5),
                    "f2": rng.normal(100, 20),
                }
            )
    window = pd.DataFrame(rows)
    # feat_norm 取恒等，便于直接对比截面 Z-score
    meta = {
        "preprocessing": {"enabled": True, "winsor": True},
        "feat_norm": {"mean": [0.0, 0.0], "std": [1.0, 1.0]},
    }

    calls: list[np.ndarray] = []

    class Recording(nn.Module):
        def forward(self, x):
            calls.append(x.detach().cpu().numpy())
            return x[:, -1, 0]

    out = mod._predict_dl_sequence(Recording(), window.copy(), feats, meta, step_len=2)
    assert len(out) == len(symbols)
    assert np.isfinite(out).all()

    # 期望：逐日截面缩尾 + Z-score（与训练侧 cross_sectional_preprocess 同口径）
    expected: dict[tuple[str, str], np.ndarray] = {}
    for d, day in window.groupby("trade_date", sort=False):
        z = mod._cross_sectional_preprocess_inline(day[feats].copy(), meta, verbose=False)
        for sym, val in zip(day["symbol"], z.to_numpy()):
            expected[(d, sym)] = val

    sym_order = [s for s, _ in window.groupby("symbol", sort=False)]
    last_date = dates[-1]
    for call, sym in zip(calls, sym_order):
        np.testing.assert_allclose(
            call[0, -1, :], expected[(last_date, sym)], rtol=1e-5, atol=1e-5
        )


def test_dl_adapter_applies_cross_sectional_preprocessing():
    """训练侧护栏：preprocessing.enabled=true 时 DL 分支必须先做截面缩尾+Z-score，
    否则 feat_norm 按原始量纲统计，线上推理再做截面 Z-score 后减原始 mean 会整体漂移。
    """
    import sys

    training_dir = str(_BACKEND.parent / "docker" / "training")
    added = training_dir not in sys.path
    if added:
        sys.path.insert(0, training_dir)
    try:
        from model_trainers.registry import DLAdapter

        rng = np.random.default_rng(42)
        rows = []
        for d in ("2026-10-13", "2026-10-14", "2026-10-15"):
            for i in range(25):
                rows.append(
                    {
                        "symbol": f"{i:06d}.SZ",
                        "trade_date": pd.Timestamp(d),
                        "pe": rng.normal(100.0, 20.0),
                        "vol": rng.normal(1e6, 2e5),
                        "ind_code_l1": float(i % 5),
                        "label": rng.normal(0.0, 0.02),
                    }
                )
        # 注入极端值，验证 1%/99% 分位缩尾生效
        rows[0]["pe"] = 1e6
        df = pd.DataFrame(rows)
        raw_pe_max = float(df["pe"].max())
        feats = ["pe", "vol", "ind_code_l1"]

        cfg_on = {"preprocessing": {"enabled": True, "winsor": True}}
        pt, pv, pte, pdf = DLAdapter._apply_preprocessing(cfg_on, feats, df, df, df, df)

        # 不原地修改输入
        assert float(df["pe"].max()) == raw_pe_max
        # 数值特征按日截面 Z-score：全局均值接近 0、std 接近 1，且极端值已被缩尾
        for frame in (pt, pv, pte, pdf):
            assert abs(float(frame["pe"].mean())) < 1e-6
            assert abs(float(frame["pe"].std(ddof=0)) - 1.0) < 1e-6
            assert abs(float(frame["vol"].mean())) < 1e-6
            assert float(frame["pe"].max()) < 10.0
            # 类别特征保持原值
            np.testing.assert_array_equal(
                frame["ind_code_l1"].to_numpy(), df["ind_code_l1"].to_numpy()
            )

        # 关闭时原样返回
        cfg_off = {"preprocessing": {"enabled": False}}
        rt, rv, rte, rdf = DLAdapter._apply_preprocessing(cfg_off, feats, df, df, df, df)
        assert rt is df and rv is df and rte is df and rdf is df
    finally:
        if added and training_dir in sys.path:
            sys.path.remove(training_dir)


def test_step_len_compat_without_dl_prefix():
    """推理模板与 trainers_dl 均应同时兼容 dl_step_len 与无前缀 step_len。"""
    tpl_src = _TEMPLATE.read_text(encoding="utf-8")
    assert '_dl_p.get("dl_step_len", _dl_p.get("step_len", 20))' in tpl_src

    trainers_dl = _BACKEND.parent / "docker" / "training" / "model_trainers" / "trainers_dl.py"
    dl_src = trainers_dl.read_text(encoding="utf-8")
    assert dl_src.count('_dl_p.get("dl_step_len", _dl_p.get("step_len", 20))') >= 2

