"""推理端截面预处理：与 docker/training/preprocessing.py 的主路径对齐。

支持：missing_sentinels、median/zero 填充、winsor_quantiles、zscore/rank/robust。
类别列（ind_code_l1/l2）不参与变换，保持原始编码。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

_EXCLUDE = {"ind_code_l1", "ind_code_l2"}


def _date_key(df: pd.DataFrame) -> pd.Series:
    for col in ("trade_date", "date", "time"):
        if col in df.columns:
            return pd.to_datetime(df[col], errors="coerce").dt.normalize()
    return pd.Series([pd.Timestamp("1970-01-01")] * len(df), index=df.index)


def preprocess_features(
    df: pd.DataFrame,
    features: list[str],
    meta: dict,
    *,
    date_col: str | None = None,
) -> pd.DataFrame:
    """按 metadata.preprocessing 处理特征；不修改入参。"""
    prep = meta.get("preprocessing") if isinstance(meta, dict) else None
    if not isinstance(prep, dict) or not prep.get("enabled"):
        return df
    work = df.copy()
    feats = [f for f in features if f in work.columns and f not in _EXCLUDE]
    if not feats:
        return work
    dates = work[date_col] if date_col and date_col in work.columns else _date_key(work)
    dates = pd.to_datetime(dates, errors="coerce")
    sentinels = [
        float(v) for v in (prep.get("missing_sentinels") or [])
        if isinstance(v, (int, float)) and np.isfinite(float(v))
    ]
    if sentinels:
        work[feats] = work[feats].mask(work[feats].isin(sentinels))
    fill = str(prep.get("fill") or "median").strip().lower()
    if fill == "zero":
        work[feats] = work[feats].fillna(0.0)
    else:
        # 每个截面用中位数填充；整列全缺时填 0（训练侧的退化语义）
        med = work.groupby(dates)[feats].transform("median")
        work[feats] = work[feats].fillna(med).fillna(0.0)
    mode = str(prep.get("standardize") or "zscore").strip().lower()
    if mode == "rank":
        work[feats] = work.groupby(dates)[feats].rank(pct=True) - 0.5
        return work
    if mode == "robust":
        g = work.groupby(dates)[feats]
        med = g.transform("median")
        q25 = g.transform(lambda s: s.quantile(0.25))
        q75 = g.transform(lambda s: s.quantile(0.75))
        scale = (q75 - q25) / 1.349
        sd = g.transform(lambda s: s.std(ddof=0))
        scale = scale.where(scale.gt(0) & np.isfinite(scale), sd)
        ok = scale.gt(0) & np.isfinite(scale)
        valid = work[feats].notna()
        std = (work[feats] - med).div(scale.where(ok))
        work[feats] = std.mask(valid & ~ok, 0.0)
        return work
    # zscore（默认）：winsor 后截面标准化
    if prep.get("winsor", True):
        raw_q = prep.get("winsor_quantiles")
        lo, hi = (0.01, 0.99)
        if isinstance(raw_q, (list, tuple)) and len(raw_q) == 2:
            try:
                lo, hi = float(raw_q[0]), float(raw_q[1])
            except (TypeError, ValueError):
                lo, hi = 0.01, 0.99
        g = work.groupby(dates)[feats]
        qlo = g.transform(lambda s: s.quantile(lo))
        qhi = g.transform(lambda s: s.quantile(hi))
        work[feats] = work[feats].clip(lower=qlo, upper=qhi, axis=0)
    g = work.groupby(dates)[feats]
    mu = g.transform("mean")
    sd = g.transform(lambda s: s.std(ddof=0))
    std = (work[feats] - mu).div(sd.where(sd.gt(0) & np.isfinite(sd)))
    work[feats] = std.fillna(0.0)
    return work
