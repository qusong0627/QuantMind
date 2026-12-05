"""训练数据预处理纯函数集。

供 train.py 训练端与推理模板共用，保证训练/推理输入分布一致。
所有函数均为纯函数（输入 DataFrame/np.ndarray，返回新对象，不修改入参）。

设计要点：
- 截面 Z-score / 缩尾：按 trade_date 分组，推理端可复现（推理时拿到整日横截面）。
- 中性化：特征快照不含行业列，推理端不可复现 → 本模块不做中性化（已知限制）。
- 缺失值：停牌 NaN 用截面中位数填充；整列缺失（非 NaN 行数过低）填 0 → z=0 中性。
- 内存：按日期分块 + 分组向量化。历史版本逐 (日期×特征) `.loc` 赋值 + 整表 float64
  上浮，在 5.5M 行 × 273 特征直读训练时把 48G 容器打爆（OOM 137）；分块后峰值 < 15G，
  数学口径不变（每个交易日独立求截面统计量），输出保持 float32（与加载器降位一致）。
"""

from __future__ import annotations

import os
import warnings

import numpy as np
import pandas as pd

try:
    from backend.shared.logging_config import get_logger

    logger = get_logger("training.preprocessing")
except Exception:  # pragma: no cover - 训练容器内可能无后端 logging
    import logging

    logger = logging.getLogger("training.preprocessing")

# 该特征当日非 NaN 行数低于 min(总行数×MIN_COVER_RATIO, MIN_COVER_ROWS) 视为整列缺失
MIN_COVER_RATIO = 0.01
MIN_COVER_ROWS = 20

_WINSOR_QUANTILES = (0.01, 0.99)
# 每次处理的交易日数（内存与向量化效率的平衡；单块 ≈ chunk×股票数 行）。
# 2026-09-23 由 100 降到 30：截面统计量逐日独立，块大小**只影响内存不影响口径**
# （逐位相同）。实测 2M 行 × 283 列下，预处理峰值从 11.97G（=帧外多 4.2 份）
# 降到 6.66G（与建帧峰值齐平，即不再是瓶颈），耗时 69.1s → 76.8s（+11%）。
# 100 天/块在 10.72M 行 × 283 列的真实训练里是 OOM 前的最后一段。
_CHUNK_DATES = 30


def binarize_top_tail(
    labels: pd.Series | np.ndarray,
    dates: pd.Series | np.ndarray,
    top_pct: float = 0.2,
) -> np.ndarray:
    """分类目标：按日截面 rank，最强 top_pct 记为 1，其余为 0。

    与 ``binarize_labels`` 的「涨跌方向」不同，这是「横截面 Top 桶 vs 其余」；
    用于 A 股相对强弱分类，避免全市场普涨日把几乎全部样本打成正类。
    """
    x = pd.Series(labels, copy=True).astype(np.float64)
    d = pd.Series(dates)
    pct = min(max(float(top_pct), 0.05), 0.5)
    rank = x.groupby(d).rank(pct=True, method="average")
    finite = np.isfinite(x.to_numpy(dtype=np.float64))
    out = np.where(finite, (rank >= (1.0 - pct)).to_numpy(), np.nan)
    return out.astype(np.float32)


def binarize_labels(y: np.ndarray | pd.Series, threshold: float = 0.0) -> np.ndarray:
    """分类目标二值化：label > threshold → 1，否则 0。

    输入应为未来 N 日原始收益（尚未做截面 rank）。NaN 保持 NaN（下游 dropna）。
    """
    arr = np.asarray(y, dtype=np.float64)
    out = np.empty_like(arr, dtype=np.float32)
    nan_mask = np.isnan(arr)
    out[nan_mask] = np.nan
    out[~nan_mask] = (arr[~nan_mask] > threshold).astype(np.float32)
    return out


def winsorize(
    values: np.ndarray, quantiles: tuple[float, float] = _WINSOR_QUANTILES
) -> np.ndarray:
    """分位缩尾：低于 p1 / 高于 p99 的极端值截断到对应分位数。

    采用分位缩尾而非 σ 缩尾——极端值会抬高 std，σ 缩尾边界反而比极端值更宽，
    无法真正截尾。NaN 透传。样本过少时退化为原样返回。
    """
    arr = np.asarray(values, dtype=np.float64)
    out = arr.copy()
    valid = ~np.isnan(arr)
    n = int(valid.sum())
    if n == 0:
        return out.astype(np.float32)
    if n < 10:
        # 样本过少无法可靠估计分位数，不缩尾
        return out.astype(np.float32)
    lo = float(np.quantile(arr[valid], quantiles[0]))
    hi = float(np.quantile(arr[valid], quantiles[1]))
    if not np.isfinite(lo) or not np.isfinite(hi) or lo >= hi:
        return out.astype(np.float32)
    out[valid] = np.clip(arr[valid], lo, hi)
    return out.astype(np.float32)


def _date_chunks(dates: pd.Series, chunk: int = _CHUNK_DATES):
    """把唯一交易日切成若干块（用于分块处理，控制峰值内存）。"""
    uniq = pd.Index(dates.unique())
    for i in range(0, len(uniq), chunk):
        yield uniq[i : i + chunk]


def _chunk_broadcast(dates: pd.Series, per_date: pd.DataFrame) -> pd.DataFrame:
    """把 (日期 × 特征) 的聚合值按行广播回该块（输出与 dates 同索引）。"""
    base = pd.DataFrame({"trade_date": dates.to_numpy()}, index=dates.index)
    return base.join(per_date, on="trade_date")[per_date.columns]


def cross_sectional_median_fill(
    df: pd.DataFrame,
    features: list[str],
    min_ratio: float = MIN_COVER_RATIO,
    min_rows: int = MIN_COVER_ROWS,
    fill_value: str = "median",
) -> pd.DataFrame:
    """按 (trade_date, feature) 截面中位数填充缺失值。

    规则：
    - fill_value="median"（默认）：该特征当日非 NaN 行数 ≥ max(总行数×min_ratio,
      min_rows) 时用截面中位数填充停牌 NaN；否则视为整列缺失：填 0
      （后续 Z-score 后 std=0 → 全 0，中性）。
    - fill_value="zero"：不做截面统计，缺失直接填 0（训练页开关可选）。

    分块向量化实现：每块对 (日期×特征) 求一次 count/median，再整块 fillna。
    **原地修改入参 features 列并返回同一对象**（无整帧副本——2026-09-15 实测
    df.copy() 在 7.7M×273 上每帧 ≈7GB，与 df/切分帧叠加触发宿主全局 OOM）。
    """
    out = df
    if not features:
        return out
    if str(fill_value or "median").strip().lower() == "zero":
        for chunk in _date_chunks(out["trade_date"]):
            m = out["trade_date"].isin(chunk)
            out.loc[m, features] = out.loc[m, features].fillna(0.0).astype(np.float32)
        return out
    zero_filled = 0
    for chunk in _date_chunks(out["trade_date"]):
        m = out["trade_date"].isin(chunk)
        sub = out.loc[m, ["trade_date", *features]]
        g = sub.groupby("trade_date", sort=False)
        cnt = g[features].count()
        med = g[features].median()
        n = g[features].size()
        thresh = np.maximum((n.astype(float) * min_ratio).astype(int), min_rows)
        zero_mask = cnt.lt(thresh, axis=0)  # 整列缺失 → 填 0
        fill = med.mask(zero_mask, 0.0)
        zero_filled += int(zero_mask.to_numpy().sum())
        fill_full = _chunk_broadcast(sub["trade_date"], fill)
        out.loc[m, features] = sub[features].fillna(fill_full).astype(np.float32)
    if zero_filled:
        logger.warning(
            "cross_sectional_median_fill: %d feature-days treated as whole-column missing -> 0",
            zero_filled,
        )
    return out


def _cross_sectional_zscore_pandas(
    df: pd.DataFrame,
    features: list[str],
    winsor: bool = True,
    quantiles: tuple[float, float] = _WINSOR_QUANTILES,
) -> pd.DataFrame:
    """按 (trade_date, feature) 截面 Z-score：每个交易日截面先分位缩尾，再 (x-mean)/std。

    std=0 的列（整列缺失填充后）全 0。NaN 透传（下游 dropna）。
    必须按 trade_date 分组——全局 Z-score 会混入不同交易日分布，截面排名失真。

    分块向量化实现；块内用 float64 计算（防溢出），输出回 float32
    （与加载器 "columns downcast to float32" 口径一致，避免整表上浮吃内存）。
    原地修改入参 features 列并返回同一对象（无整帧副本）。
    """
    out = df
    if not features:
        return out
    if winsor:
        q_lo, q_hi = quantiles
    for chunk in _date_chunks(out["trade_date"]):
        m = out["trade_date"].isin(chunk)
        sub = out.loc[m, ["trade_date", *features]]
        g = sub.groupby("trade_date", sort=False)
        X = sub[features].astype(np.float64)
        if winsor:
            lo = g[features].quantile(q_lo)
            hi = g[features].quantile(q_hi)
            # 样本过少（<10 有效值）不缩尾：边界放宽为 ±inf
            cnt = g[features].count()
            enough = cnt.ge(10)
            lo = lo.where(enough, -np.inf)
            hi = hi.where(enough, np.inf)
            lo_full = _chunk_broadcast(sub["trade_date"], lo)
            hi_full = _chunk_broadcast(sub["trade_date"], hi)
            X = X.clip(lower=lo_full, upper=hi_full)
        # 统计量必须取自**缩尾后**的 X（与旧实现「先裁后统」一致；用裁剪前数据
        # 会让极值抬高的 mean/std 把 Z 压成常数——曾致全部特征近乎恒定）。
        xg = X.copy()
        xg["trade_date"] = sub["trade_date"].to_numpy()
        g2 = xg.groupby("trade_date", sort=False)
        mu = g2[features].transform("mean")
        sd = g2[features].transform(
            lambda s: s.std(ddof=0)
        )  # 对齐旧实现 np.nanstd(ddof=0)
        sd_ok = sd.gt(0) & np.isfinite(sd)
        Z = (X - mu).div(sd.where(sd_ok))
        valid = X.notna()
        Z = Z.where(valid)  # NaN 透传
        Z = Z.mask(valid & ~sd_ok, 0.0)  # std 无效的截面 → 有效行置 0
        out.loc[m, features] = Z.astype(np.float32)
    return out


def _cross_sectional_zscore_numpy(
    df: pd.DataFrame,
    features: list[str],
    winsor: bool = True,
    quantiles: tuple[float, float] = _WINSOR_QUANTILES,
) -> pd.DataFrame:
    """numpy 向量化版截面 Z-score（与 pandas 版逐值对齐，实测 ~1.9x）。

    按日期分组后，在同一块内用排序 + 连续切片计算每日统计量；避免 pandas
    ``transform(lambda s: s.std(ddof=0))`` 的 Python 回调（旧实现主要热点）。
    """
    out = df
    if not features:
        return out
    q_lo, q_hi = quantiles
    for chunk in _date_chunks(out["trade_date"]):
        m = out["trade_date"].isin(chunk)
        sub = out.loc[m, ["trade_date", *features]]
        codes, _ = pd.factorize(sub["trade_date"], sort=False)
        order = np.argsort(codes, kind="stable")
        sorted_codes = codes[order]
        cuts = np.flatnonzero(np.diff(sorted_codes)) + 1
        starts = np.r_[0, cuts]
        ends = np.r_[cuts, len(codes)]
        X = sub[features].to_numpy(dtype=np.float64)
        Xs = X[order]
        for a, b in zip(starts, ends, strict=True):
            Xg = Xs[a:b]
            valid = ~np.isnan(Xg)
            cnt = valid.sum(axis=0)
            if winsor:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", category=RuntimeWarning)
                    lo = np.nanquantile(Xg, q_lo, axis=0)
                    hi = np.nanquantile(Xg, q_hi, axis=0)
                enough = cnt >= 10
                lo = np.where(enough, lo, -np.inf)
                hi = np.where(enough, hi, np.inf)
                np.clip(Xg, lo, hi, out=Xg)
            # 统计量必须取自缩尾后的值（与 pandas 版「先裁后统」一致）。
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", category=RuntimeWarning)
                mu = np.nanmean(Xg, axis=0)
                sd = np.nanstd(Xg, axis=0, ddof=0)
            sd_ok = (sd > 0) & np.isfinite(sd)
            Z = (Xg - mu) / np.where(sd_ok, sd, 1.0)
            Z = np.where(valid, Z, np.nan)
            Z = np.where(valid & ~sd_ok, 0.0, Z)
            Xg[...] = Z
        X[order] = Xs
        out.loc[m, features] = X.astype(np.float32)
    return out


#: polars 是否可用（训练镜像安装后走多线程 groupby；主镜像/旧镜像自动回退 numpy）。
_POLARS_AVAILABLE: bool | None = None


def _polars_available() -> bool:
    global _POLARS_AVAILABLE
    if _POLARS_AVAILABLE is None:
        try:
            import polars  # noqa: F401

            _POLARS_AVAILABLE = True
        except Exception:
            _POLARS_AVAILABLE = False
    return _POLARS_AVAILABLE


def _cross_sectional_zscore_polars(
    df: pd.DataFrame,
    features: list[str],
    winsor: bool = True,
    quantiles: tuple[float, float] = _WINSOR_QUANTILES,
) -> pd.DataFrame:
    """polars 多线程版截面 Z-score（实测 ~4.8x；输出与 pandas 版差 <1e-6）。

    两段 group_by：第一段算缩尾分位/计数，第二段在**缩尾后**的值上算 mean/std。
    保留原始行序（``__qm_row`` + sort），否则 join 后行序变化会把输出写错位。
    """
    import polars as pl

    out = df
    if not features:
        return out
    q_lo, q_hi = quantiles
    for chunk in _date_chunks(out["trade_date"]):
        m = out["trade_date"].isin(chunk)
        sub = out.loc[m, ["trade_date", *features]]
        # ±inf 会让 polars mean/std 与 pandas 的 NaN 传播不一致；含 inf 的块走
        # numpy 路径，保持与旧 pandas 输出一致（numpy 已对拍通过）。
        if np.isinf(sub[features].to_numpy(dtype=np.float64)).any():
            fixed = _cross_sectional_zscore_numpy(
                sub.copy(), features, winsor=winsor, quantiles=quantiles
            )
            out.loc[m, features] = fixed[features].to_numpy(dtype=np.float32)
            continue
        raw = (
            pl.from_pandas(sub)
            .with_columns(
                [pl.col(f).cast(pl.Float64).fill_nan(None).alias(f) for f in features]
            )
            .with_row_index("__qm_row")
        )
        cur = raw
        if winsor:
            s1 = raw.group_by("trade_date").agg(
                [
                    pl.col(f).quantile(q_lo, interpolation="linear").alias(f + "__lo")
                    for f in features
                ]
                + [
                    pl.col(f).quantile(q_hi, interpolation="linear").alias(f + "__hi")
                    for f in features
                ]
                + [pl.col(f).count().alias(f + "__cnt") for f in features]
            )
            j1 = raw.join(s1, on="trade_date").sort("__qm_row")
            cexprs = []
            for f in features:
                cnt = pl.col(f + "__cnt")
                lo = pl.when(cnt >= 10).then(pl.col(f + "__lo")).otherwise(float("-inf"))
                hi = pl.when(cnt >= 10).then(pl.col(f + "__hi")).otherwise(float("inf"))
                cexprs.append(pl.col(f).clip(lo, hi).alias(f + "__x"))
            cur = j1.with_columns(cexprs)
            xcols = [f + "__x" for f in features]
        else:
            xcols = features
        s2 = cur.group_by("trade_date").agg(
            [pl.col(c).mean().alias(c + "__mu") for c in xcols]
            + [pl.col(c).std(ddof=0).alias(c + "__sd") for c in xcols]
        )
        j3 = cur.join(s2, on="trade_date").sort("__qm_row")
        zexprs = []
        for f, c in zip(features, xcols, strict=True):
            x = pl.col(c)
            sd = pl.col(c + "__sd")
            mu = pl.col(c + "__mu")
            z = pl.when(sd > 0).then((x - mu) / sd).otherwise(
                pl.when(x.is_not_null()).then(0.0).otherwise(None)
            )
            zexprs.append(z.cast(pl.Float32).alias(f))
        # polars to_numpy() 是只读视图；pandas 对 int 列赋值会做 dtype 强制并读 buffer，
        # 只读会触发 "buffer source array is read-only"（测试中的 int 特征列实测）。
        out.loc[m, features] = np.array(
            j3.select(zexprs).to_numpy(), dtype=np.float32, copy=True
        )
    return out


def _resolve_zscore_impl() -> str:
    """实现选择：QM_PREPROCESS_IMPL=pandas|numpy|polars；auto 优先 polars。"""
    impl = str(os.getenv("QM_PREPROCESS_IMPL", "auto")).strip().lower()
    if impl in ("pandas", "numpy", "polars"):
        return impl
    return "polars" if _polars_available() else "numpy"


def cross_sectional_zscore(
    df: pd.DataFrame,
    features: list[str],
    winsor: bool = True,
    quantiles: tuple[float, float] = _WINSOR_QUANTILES,
) -> pd.DataFrame:
    """按 (trade_date, feature) 截面 Z-score（实现可切换，语义与旧 pandas 版一致）。

    - ``QM_PREPROCESS_IMPL=polars``（默认 auto 且 polars 可用）：多线程 groupby；
    - ``numpy``：numpy 向量化（无 polars 时的默认）；
    - ``pandas``：保留旧实现，供回滚/对拍。
    """
    impl = _resolve_zscore_impl()
    if impl == "pandas":
        return _cross_sectional_zscore_pandas(df, features, winsor=winsor, quantiles=quantiles)
    if impl == "polars":
        try:
            return _cross_sectional_zscore_polars(
                df, features, winsor=winsor, quantiles=quantiles
            )
        except Exception as exc:  # noqa: BLE001 - 训练链不允许因优化路径挂掉
            logger.warning("polars 截面 Z-score 失败，回退 numpy: %s", exc)
    return _cross_sectional_zscore_numpy(df, features, winsor=winsor, quantiles=quantiles)


def cross_sectional_rank(df: pd.DataFrame, features: list[str]) -> pd.DataFrame:
    """按 (trade_date, feature) 截面百分位秩（pct rank - 0.5，值域 [-0.5, 0.5]）。

    与 Z-score 互为替选口径：秩对极端值天然免疫（无需缩尾），但丢弃截面上的
    距离信息。树模型对单调变换不敏感（两者等价），该口径主要服务 MLP/线性等
    对输入尺度敏感的模型。NaN 透传（不参与排名）。
    原地修改入参 features 列并返回同一对象（无整帧副本）。
    """
    out = df
    if not features:
        return out
    for chunk in _date_chunks(out["trade_date"]):
        m = out["trade_date"].isin(chunk)
        sub = out.loc[m, ["trade_date", *features]]
        g = sub.groupby("trade_date", sort=False)
        R = g[features].rank(pct=True) - 0.5
        R = R.mask(sub[features].isna())  # NaN 透传
        out.loc[m, features] = R.astype(np.float32)
    return out


def cross_sectional_robust_zscore(
    df: pd.DataFrame, features: list[str]
) -> pd.DataFrame:
    """按 (trade_date, feature) 截面稳健 Z-score：(x - median) / (IQR/1.349)。

    IQR 对极端值免疫，不需要先缩尾；IQR=0 时回退到标准差，仍为 0 的截面
    有效行置 0。NaN 透传。原地修改入参 features 列并返回同一对象。
    """
    out = df
    if not features:
        return out
    for chunk in _date_chunks(out["trade_date"]):
        m = out["trade_date"].isin(chunk)
        sub = out.loc[m, ["trade_date", *features]]
        g = sub.groupby("trade_date", sort=False)
        X = sub[features].astype(np.float64)
        med = g[features].median()
        q25 = g[features].quantile(0.25)
        q75 = g[features].quantile(0.75)
        iqr = (q75 - q25) / 1.349
        # IQR 退化（>50% 同值）时回退 std；std 也为 0 的截面有效行置 0
        sd = g[features].std(ddof=0)
        scale = iqr.where(iqr.gt(0) & np.isfinite(iqr), sd)
        ok = scale.gt(0) & np.isfinite(scale)
        med_full = _chunk_broadcast(sub["trade_date"], med)
        scale_full = _chunk_broadcast(sub["trade_date"], scale)
        ok_full = _chunk_broadcast(sub["trade_date"], ok)
        Z = (X - med_full).div(scale_full)
        valid = X.notna()
        Z = Z.where(valid)
        Z = Z.mask(valid & ~ok_full, 0.0)
        out.loc[m, features] = Z.astype(np.float32)
    return out


def _size_bucket_keys(
    dates: pd.Series, size: pd.Series | np.ndarray, n_buckets: int
) -> np.ndarray:
    """按日市值分桶的整数键（date_code * (n+1) + bucket+1）。

    size 缺失（NaN）归入 bucket=-1，单独一组；不丢弃标签。
    """
    d = pd.Series(dates)
    s = pd.Series(size, index=d.index).astype(np.float64)
    size_pct = s.groupby(d).rank(pct=True)
    n = max(1, int(n_buckets))
    bucket = np.floor(size_pct.to_numpy() * n)
    bucket = np.clip(bucket, 0, n - 1)
    bucket = np.where(np.isfinite(size_pct.to_numpy()), bucket, -1.0)
    codes, _ = pd.factorize(d, sort=False)
    return codes.astype(np.int64) * (n + 1) + (bucket.astype(np.int64) + 1)


def resolve_size_series(df: pd.DataFrame) -> pd.Series | None:
    """市值代理列：优先 total_cap，其次 fun_total_mv / fun_float_mv。

    size_excess_* 标签需要市值分桶；部分因子库没有 total_cap（l1_factors 只有
    fun_total_mv），统一在这里回退，避免训练/重训因缺列失败。
    """
    for col in ("total_cap", "fun_total_mv", "fun_float_mv"):
        if col in df.columns:
            return df[col]
    return None


def cross_sectional_label_transform(
    labels: pd.Series,
    dates: pd.Series,
    mode: str = "rank",
    top_pct: float = 0.2,
    size: pd.Series | np.ndarray | None = None,
    industry: pd.Series | np.ndarray | None = None,
    n_size_buckets: int = 3,
) -> pd.Series:
    """标签按日截面变换：rank = pct rank - 0.5；zscore = (x-mean)/std；raw 原样。

    top_tail：只保留当日最强 top_pct 的排序，其余置 0（长多 top-tail 标签）。

    size_excess_rank / size_excess_zscore：先按日市值分桶（默认 3 桶），
    减去同桶均值得到「同市值桶内超额」，再做全局 rank/zscore。用于
    2026-11-11 的 size-neutral 重训（H1）；``size`` 必须传入（total_cap）。
    industry_excess_rank / industry_excess_zscore：按 (日, 行业) 减行业均值后
    再做截面 rank/zscore；``industry`` 必须传入（ind_code_l1/l2），仅 CN。

    NaN 透传；返回新 Series（不修改入参）。
    """
    mode = str(mode or "rank").strip().lower()
    x = pd.Series(labels, copy=True).astype(np.float64)
    d = pd.Series(dates)
    if mode in ("size_excess_rank", "size_excess_zscore"):
        if size is None:
            raise ValueError(
                f"{mode} requires a size series (e.g. total_cap) for size buckets"
            )
        key = _size_bucket_keys(d, size, n_size_buckets)
        excess = x - x.groupby(key).transform("mean")
        if mode == "size_excess_rank":
            return (excess.groupby(d).rank(pct=True) - 0.5).astype(np.float32)
        g = excess.groupby(d)
        mu = g.transform("mean")
        sd = g.transform(lambda s: s.std(ddof=0))
        ok = sd.gt(0) & np.isfinite(sd)
        out = (excess - mu).div(sd.where(ok))
        out = out.mask(excess.notna() & ~ok, 0.0)
        return out.astype(np.float32)
    if mode in ("industry_excess_rank", "industry_excess_zscore"):
        if industry is None:
            raise ValueError(
                f"{mode} requires an industry series (ind_code_l1/l2)"
            )
        ind = pd.Series(industry)
        excess = x - x.groupby([d, ind]).transform("mean")
        if mode == "industry_excess_rank":
            return (excess.groupby(d).rank(pct=True) - 0.5).astype(np.float32)
        g = excess.groupby(d)
        mu = g.transform("mean")
        sd = g.transform(lambda s: s.std(ddof=0))
        ok = sd.gt(0) & np.isfinite(sd)
        out = (excess - mu).div(sd.where(ok))
        out = out.mask(excess.notna() & ~ok, 0.0)
        return out.astype(np.float32)
    if mode == "raw":
        return x.astype(np.float32)
    if mode == "rank":
        return (x.groupby(d).rank(pct=True) - 0.5).astype(np.float32)
    if mode == "zscore":
        g = x.groupby(d)
        mu = g.transform("mean")
        sd = g.transform(lambda s: s.std(ddof=0))
        ok = sd.gt(0) & np.isfinite(sd)
        out = (x - mu).div(sd.where(ok))
        out = out.mask(x.notna() & ~ok, 0.0)
        return out.astype(np.float32)
    if mode == "top_tail":
        pct = min(max(float(top_pct), 0.05), 0.5)
        thr = 1.0 - pct
        # 分块按日计算：全帧 groupby.rank 在 1000 万行 × 147 特征训练里
        # 会多造 r/y/top 三份整帧临时量，撞 53G 容器上限（2026-11-09 Exit 137）。
        xa = x.to_numpy()
        da = d.to_numpy()
        out = np.zeros(len(xa), dtype=np.float64)
        for chunk in _date_chunks(d):
            m = np.isin(da, np.asarray(chunk))
            if not m.any():
                continue
            sub_x = xa[m]
            sub_d = da[m]
            r = pd.Series(sub_x).groupby(sub_d).rank(pct=True).to_numpy()
            top = r > thr
            out[m] = np.where(top, 0.5 + 0.5 * (r - thr) / pct, 0.0)
        out[~np.isfinite(xa)] = np.nan
        return pd.Series(out, index=x.index).astype(np.float32)
    raise ValueError(
        f"unknown label_transform: {mode} (allowed: rank, zscore, raw, top_tail)"
    )


def drop_extreme_labels(
    frame: pd.DataFrame,
    pct: float,
    *,
    label_col: str = "label_return",
    date_col: str = "trade_date",
) -> pd.DataFrame:
    """按日剔除 label 两端 pct 的样本（MASTER 式极端标签清洗，只用于 train 段）。

    pct=0 或列缺失时原样返回；返回新帧，不修改入参。
    """
    if frame.empty or pct <= 0 or label_col not in frame.columns:
        return frame
    pct = min(max(float(pct), 0.0), 0.2)
    g = frame.groupby(date_col)[label_col]
    lo = g.transform(lambda s: s.quantile(pct))
    hi = g.transform(lambda s: s.quantile(1.0 - pct))
    return frame[(frame[label_col] >= lo) & (frame[label_col] <= hi)].copy()


def cross_sectional_preprocess(
    df: pd.DataFrame,
    features: list[str],
    *,
    enabled: bool = False,
    winsor: bool = True,
    quantiles: tuple[float, float] = _WINSOR_QUANTILES,
    exclude: set[str] | None = None,
    fill_value: str = "median",
    standardize: str = "zscore",
    missing_sentinels: list[float] | None = None,
) -> pd.DataFrame:
    """主入口：按配置做截面预处理。

    enabled=False 时原样返回（兼容旧链路）。exclude 指定不参与变换的特征列
    （如类别特征 ind_code_l1，保持原始编码）。返回新 DataFrame。

    fill_value: "median"（默认，截面中位数填充）| "zero"（缺失填 0）。
    standardize: "zscore"（默认，缩尾 + 截面 Z-score）| "rank"（截面百分位秩，
        rank 模式不做缩尾——秩对极端值免疫）。
    未传的新参数一律保持历史默认行为，载荷不写这些键时与旧口径逐位一致。
    """
    if not enabled or not features:
        return df
    excl = exclude or set()
    feats = [f for f in features if f not in excl]
    # sentinel 先置 NaN，再做截面中位数/零填充；opt-in，默认不改变旧口径
    _sentinels = [float(v) for v in (missing_sentinels or []) if pd.notna(v)]
    if _sentinels:
        out = df.copy()
        out[feats] = out[feats].mask(out[feats].isin(_sentinels))
    else:
        out = df
    out = cross_sectional_median_fill(out, feats, fill_value=fill_value)
    mode = str(standardize or "zscore").strip().lower()
    if mode == "rank":
        out = cross_sectional_rank(out, feats)
    elif mode == "robust":
        out = cross_sectional_robust_zscore(out, feats)
    else:
        out = cross_sectional_zscore(out, feats, winsor=winsor, quantiles=quantiles)
    return out
