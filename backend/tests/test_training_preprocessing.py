"""preprocessing 纯函数单元测试。

验证训练数据预处理核心逻辑：分类标签二值化、分位缩尾、截面 Z-score、
缺失值填充。这些函数为训练/推理共用，行为错误会直接导致模型训练偏差。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# docker/training/preprocessing.py 是独立纯函数模块（无 backend 依赖），
# 训练容器内与 train.py 同目录导入，测试时注入该目录。
_TRAINING_DIR = Path(__file__).resolve().parents[2] / "docker" / "training"
if str(_TRAINING_DIR) not in sys.path:
    sys.path.insert(0, str(_TRAINING_DIR))

from preprocessing import (  # noqa: E402
    _cross_sectional_zscore_numpy,
    _cross_sectional_zscore_pandas,
    binarize_labels,
    binarize_top_tail,
    cross_sectional_label_transform,
    cross_sectional_median_fill,
    cross_sectional_preprocess,
    cross_sectional_zscore,
    resolve_size_series,
    winsorize,
)
from data.splits import preprocess_before_split_enabled, preprocess_frame  # noqa: E402


# ── binarize_labels ──────────────────────────────────────────────────────────

def test_binarize_labels_positive_negative() -> None:
    y = np.array([0.02, -0.01, 0.0, 0.05, -0.03])
    out = binarize_labels(y)
    assert out.dtype == np.float32
    assert out.tolist() == [1.0, 0.0, 0.0, 1.0, 0.0]


def test_binarize_labels_preserves_nan() -> None:
    y = np.array([0.02, np.nan, -0.01])
    out = binarize_labels(y)
    assert np.isnan(out[1])
    assert out[0] == 1.0
    assert out[2] == 0.0


def test_binarize_labels_custom_threshold() -> None:
    y = np.array([0.005, 0.01, 0.02])
    out = binarize_labels(y, threshold=0.01)
    assert out.tolist() == [0.0, 0.0, 1.0]  # 严格 > threshold → 1


# ── winsorize (分位缩尾) ────────────────────────────────────────────────────

def test_winsorize_clips_extremes() -> None:
    # 1..100 均匀，99 和 100 被 p99 截断，0 被 p1 截断
    x = np.arange(1, 101, dtype=np.float64)
    out = winsorize(x, (0.01, 0.99))
    assert out.max() < 100.0
    assert out.min() > 1.0
    assert out.shape == x.shape


def test_winsorize_small_sample_unchanged() -> None:
    # 样本 < 10 不缩尾
    x = np.array([1.0, 2.0, 3.0])
    out = winsorize(x)
    assert np.array_equal(out, x.astype(np.float32))


def test_winsorize_preserves_nan() -> None:
    x = np.array([1.0, np.nan, 5.0, 100.0, 2.0, 3.0, 4.0, 6.0, 7.0, 8.0, 9.0, 10.0])
    out = winsorize(x)
    assert np.isnan(out[1])


# ── cross_sectional_zscore ──────────────────────────────────────────────────

def test_zscore_normalizes_per_date() -> None:
    df = pd.DataFrame({
        "trade_date": ["2024-01-02"] * 5 + ["2024-01-03"] * 5,
        "feat": [1, 2, 3, 4, 5, 100, 200, 300, 400, 500],
    })
    out = cross_sectional_zscore(df, ["feat"], winsor=False)
    # 每天截面均值 ≈ 0，std（ddof=0，与 numpy 一致）≈ 1
    for date, grp in out.groupby("trade_date"):
        assert abs(grp["feat"].mean()) < 1e-6
        assert abs(grp["feat"].std(ddof=0) - 1.0) < 1e-6


def test_zscore_constant_col_zero() -> None:
    df = pd.DataFrame({"trade_date": ["2024-01-02"] * 3, "feat": [5.0, 5.0, 5.0]})
    out = cross_sectional_zscore(df, ["feat"])
    assert (out["feat"] == 0.0).all()


def test_zscore_no_nan_output() -> None:
    df = pd.DataFrame({
        "trade_date": ["2024-01-02"] * 10,
        "feat": list(range(10)),
    })
    out = cross_sectional_zscore(df, ["feat"])
    assert not out["feat"].isna().any()


# ── cross_sectional_median_fill ─────────────────────────────────────────────

def test_median_fill_suspended_row() -> None:
    # 停牌：个别 NaN 用截面中位数填充（满足 min_rows=20 阈值）
    df = pd.DataFrame({
        "trade_date": ["2024-01-02"] * 30,
        "feat": list(range(30)),
    })
    df.loc[5, "feat"] = np.nan  # 停牌
    out = cross_sectional_median_fill(df, ["feat"])
    assert not out["feat"].isna().any()
    # 有效值 [0..4,6..29] 共 29 个，中位数是排序后第 15 个值 = 15
    assert out.loc[5, "feat"] == 15.0
    assert out.loc[0, "feat"] == 0.0  # 正常值不变


def test_whole_column_missing_fills_zero() -> None:
    # 整列缺失（非 NaN 行数 < 阈值）填 0
    df = pd.DataFrame({
        "trade_date": ["2024-01-02"] * 30,
        "feat": [np.nan] * 30,
    })
    out = cross_sectional_median_fill(df, ["feat"])
    assert (out["feat"] == 0.0).all()


# ── cross_sectional_preprocess (主入口) ─────────────────────────────────────

def test_preprocess_disabled_returns_unchanged() -> None:
    df = pd.DataFrame({
        "trade_date": ["2024-01-02"] * 3,
        "feat": [1.0, np.nan, 3.0],
    })
    out = cross_sectional_preprocess(df, ["feat"], enabled=False)
    pd.testing.assert_frame_equal(out, df)


def test_preprocess_enabled_normalizes() -> None:
    df = pd.DataFrame({
        "trade_date": ["2024-01-02"] * 10,
        "feat": list(range(10)),
    })
    out = cross_sectional_preprocess(df, ["feat"], enabled=True)
    assert abs(out["feat"].mean()) < 1e-6
    assert not out["feat"].isna().any()


def test_preprocess_exclude_skips_feature() -> None:
    # exclude 中的特征（如类别列）不参与变换
    df = pd.DataFrame({
        "trade_date": ["2024-01-02"] * 10,
        "feat": list(range(10)),
        "ind_code_l1": [5] * 10,
    })
    out = cross_sectional_preprocess(df, ["feat", "ind_code_l1"], enabled=True, exclude={"ind_code_l1"})
    assert (out["ind_code_l1"] == 5).all()  # 原样保留
    assert abs(out["feat"].mean()) < 1e-6


# ── 加速实现（numpy / polars）与 pandas 金样对拍 ─────────────────────────────

def _prep_sample_frame() -> pd.DataFrame:
    """两日 × 3 特征：含 NaN、全列缺失、常数截面、极端值。"""
    rng = np.random.default_rng(20261205)
    dates = np.array(["2024-01-02"] * 40 + ["2024-01-03"] * 40)
    df = pd.DataFrame({
        "trade_date": pd.to_datetime(dates),
        "a": rng.normal(size=80),
        "b": rng.normal(size=80) * 10,
        "c": rng.normal(size=80),
    })
    df.loc[3, "a"] = np.nan
    df.loc[45, "a"] = np.nan
    df.loc[10, "b"] = 1e6
    df.loc[50, "b"] = -1e6
    df.loc[df["trade_date"] == pd.Timestamp("2024-01-03"), "c"] = np.nan
    return df


def _assert_zscore_close(got: pd.DataFrame, want: pd.DataFrame, feats: list[str]) -> None:
    np.testing.assert_allclose(
        got[feats].to_numpy(),
        want[feats].to_numpy(),
        rtol=1e-6,
        atol=1e-6,
        equal_nan=True,
    )


def test_zscore_numpy_matches_pandas_golden() -> None:
    feats = ["a", "b", "c"]
    for winsor in (True, False):
        base = _prep_sample_frame()
        want = _cross_sectional_zscore_pandas(base, feats, winsor=winsor)
        got = _cross_sectional_zscore_numpy(
            _prep_sample_frame(), feats, winsor=winsor
        )
        _assert_zscore_close(got, want, feats)


def test_zscore_polars_matches_pandas_golden() -> None:
    import importlib.util

    if importlib.util.find_spec("polars") is None:
        return
    from preprocessing import _cross_sectional_zscore_polars

    feats = ["a", "b", "c"]
    for winsor in (True, False):
        base = _prep_sample_frame()
        want = _cross_sectional_zscore_pandas(base, feats, winsor=winsor)
        got = _cross_sectional_zscore_polars(
            _prep_sample_frame(), feats, winsor=winsor
        )
        _assert_zscore_close(got, want, feats)


def test_zscore_polars_inf_falls_back_matches_pandas() -> None:
    import importlib.util

    if importlib.util.find_spec("polars") is None:
        return
    from preprocessing import _cross_sectional_zscore_polars

    df = _prep_sample_frame()
    df.loc[10, "b"] = np.inf
    df.loc[50, "b"] = -np.inf
    feats = ["a", "b", "c"]
    want = _cross_sectional_zscore_pandas(df.copy(), feats, winsor=True)
    got = _cross_sectional_zscore_polars(df.copy(), feats, winsor=True)
    _assert_zscore_close(got, want, feats)


def test_preprocess_before_split_equivalence() -> None:
    """先处理全帧再切分 == 切分后逐帧处理（逐日统计独立）。"""
    feats = ["a", "b"]
    full = _prep_sample_frame()[["trade_date", *feats]]
    dates = sorted(full["trade_date"].unique())
    full_new = cross_sectional_preprocess(full.copy(), feats, enabled=True, winsor=True)
    for d in dates:
        # 旧路径：只拿当日截面（模拟切分段的完整日期）
        old = full[full["trade_date"] == d].copy()
        old = cross_sectional_preprocess(old, feats, enabled=True, winsor=True)
        new = full_new[full_new["trade_date"] == d]
        _assert_zscore_close(new, old, feats)


def test_preprocess_before_split_guard() -> None:
    assert preprocess_before_split_enabled({"enabled": True}, {}) is True
    assert (
        preprocess_before_split_enabled(
            {"enabled": True}, {"label_drop_extreme_pct": 0.02}
        )
        is False
    )
    assert preprocess_before_split_enabled({"enabled": False}, {}) is False


def test_preprocess_frame_helper() -> None:
    df = pd.DataFrame({
        "trade_date": ["2024-01-02"] * 10,
        "feat": list(range(10)),
    })
    cfg = {"enabled": True, "winsor": True}
    out = preprocess_frame(df.copy(), ["feat"], cfg)
    assert abs(out["feat"].mean()) < 1e-6
    # 多模型训练会对同一帧重复调用；同配置必须幂等（否则二次 zscore）。
    again = preprocess_frame(out, ["feat"], cfg)
    assert again is out
    pd.testing.assert_series_equal(again["feat"], out["feat"])
    raw = df.copy()
    assert preprocess_frame(raw, ["feat"], {"enabled": False}) is raw


def test_resolve_size_series_priority() -> None:
    df = pd.DataFrame({"fun_total_mv": [1.0, 2.0], "fun_float_mv": [3.0, 4.0]})
    assert resolve_size_series(df).tolist() == [1.0, 2.0]
    df["total_cap"] = [5.0, 6.0]
    assert resolve_size_series(df).tolist() == [5.0, 6.0]
    assert resolve_size_series(pd.DataFrame({"x": [1]})) is None


def test_size_excess_rank_with_fun_total_mv() -> None:
    df = pd.DataFrame({
        "trade_date": pd.to_datetime(["2024-01-02"] * 6 + ["2024-01-03"] * 6),
        "label": [0.01, 0.02, 0.03, 0.04, 0.05, 0.06] * 2,
        "fun_total_mv": [1, 1, 10, 10, 100, 100] * 2,
    })
    size = resolve_size_series(df)
    out = cross_sectional_label_transform(
        df["label"], df["trade_date"], "size_excess_rank", size=size
    )
    assert out.notna().all()
    assert float(out.min()) >= -0.5 and float(out.max()) <= 0.5


def test_industry_excess_removes_industry_mean() -> None:
    df = pd.DataFrame({
        "trade_date": pd.to_datetime(["2024-01-02"] * 4),
        "label": [1.0, 1.0, 2.0, 2.0],
        "ind_code_l1": [0.0, 0.0, 1.0, 1.0],
    })
    out = cross_sectional_label_transform(
        df["label"], df["trade_date"], "industry_excess_zscore",
        industry=df["ind_code_l1"],
    )
    # 每个 (日, 行业) 内部 label 相同 → 超额为 0 → std=0 → 有效行置 0
    assert out.tolist() == [0.0, 0.0, 0.0, 0.0]


def test_industry_excess_requires_industry() -> None:
    with pytest.raises(ValueError):
        cross_sectional_label_transform(
            pd.Series([1.0, 2.0]), pd.to_datetime(["2024-01-02"] * 2),
            "industry_excess_rank",
        )


def test_binarize_top_tail_is_cross_sectional_and_preserves_nan():
    labels = pd.Series([0.01, 0.02, 0.03, 0.04, 0.05, np.nan, 0.01, 0.02, 0.03, 0.04, 0.05, 0.01])
    dates = pd.to_datetime(["2024-01-02"] * 6 + ["2024-01-03"] * 6)
    out = binarize_top_tail(labels, dates, top_pct=0.2)
    assert 1 <= float(np.nansum(out[:6])) <= 2
    assert 1 <= float(np.nansum(out[6:])) <= 2
    assert np.isnan(out[5])  # 原始 label 缺失保持 NaN，由下游 drop


def test_missing_sentinels_become_missing_before_fill():
    df = pd.DataFrame({
        "trade_date": pd.to_datetime(["2024-01-02"] * 5),
        "f1": [-1.0, 2.0, 3.0, 4.0, 5.0],
    })
    out = cross_sectional_preprocess(
        df, ["f1"], enabled=True, winsor=False, missing_sentinels=[-1.0]
    )
    assert np.isfinite(out["f1"]).all()
    assert out["f1"].tolist() != df["f1"].tolist()
    # 哨兵 -1 先置 NaN，再用其余 4 个值的中位数填充，然后 zscore
    assert float(out["f1"].mean()) == pytest.approx(0.0, abs=1e-6)
