"""训练指标：IC/RankIC/全集 metrics（B4 由 train.py 拆出，无状态纯函数）。"""
from __future__ import annotations
import numpy as np
import pandas as pd

def _ic(pred: np.ndarray, label: np.ndarray) -> float:
    mask = np.isfinite(pred) & np.isfinite(label)
    if mask.sum() < 10:
        return float("nan")
    return float(np.corrcoef(pred[mask], label[mask])[0, 1])

def _rank_ic_series(df: pd.DataFrame, pred_col: str, label_col: str) -> list[float]:
    daily = []
    for _, g in df.groupby("trade_date", sort=False):
        g = g[[pred_col, label_col]].dropna()
        if len(g) < 10:
            continue
        rp = g[pred_col].rank(method="average").to_numpy()
        rl = g[label_col].rank(method="average").to_numpy()
        v = _ic(rp, rl)
        if np.isfinite(v):
            daily.append(v)
    return daily

def _binary_auc(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    labels = (y_true > 0).astype(int)
    pos = int(labels.sum())
    neg = int(len(labels) - pos)
    if pos == 0 or neg == 0:
        return float("nan")
    ranks = pd.Series(y_pred).rank(method="average").to_numpy()
    return float((ranks[labels == 1].sum() - pos * (pos + 1) / 2.0) / (pos * neg))

def _daily_auc_series(df: pd.DataFrame, pred_col: str, label_col: str) -> list[float]:
    daily = []
    for _, g in df.groupby("trade_date", sort=False):
        g = g[[pred_col, label_col]].dropna()
        if len(g) < 10:
            continue
        v = _binary_auc(g[label_col].to_numpy(), g[pred_col].to_numpy())
        if np.isfinite(v):
            daily.append(v)
    return daily

def _compute_metrics(df: pd.DataFrame, y_true: np.ndarray, y_pred: np.ndarray) -> dict:
    # 剔除 NaN/Inf 对，避免 rmse/auc 传播为 NaN
    y_true = np.asarray(y_true, dtype=np.float64)
    y_pred = np.asarray(y_pred, dtype=np.float64)
    valid = np.isfinite(y_true) & np.isfinite(y_pred)
    if valid.sum() < 10:
        rmse = (
            float(np.sqrt(np.mean(np.square(y_pred[valid] - y_true[valid]))))
            if valid.any()
            else float("nan")
        )
        return {"ic": float("nan"), "rank_ic": float("nan"), "rank_icir": float("nan"),
                "rmse": rmse, "auc": float("nan"), "score_direction": "normal"}
    y_true = y_true[valid]
    y_pred = y_pred[valid]
    # df 与 y 长度一致时同步过滤，避免 assign 长度不匹配
    if len(df) == len(valid):
        df = df.iloc[valid].copy()
    ic     = _ic(y_pred, y_true)
    eval_df = df.assign(_pred=y_pred, _label=y_true) if len(df) == len(y_true) else None
    has_trade_date = eval_df is not None and "trade_date" in eval_df.columns
    series = _rank_ic_series(eval_df, "_pred", "_label") if has_trade_date else []
    rank_ic   = float(np.nanmean(series)) if series else float("nan")
    rank_icir = float(np.mean(series) / (np.std(series) + 1e-9)) if series else float("nan")
    rmse = float(np.sqrt(np.mean(np.square(y_pred - y_true)))) if len(y_true) else float("nan")
    # 按交易日截面计算 Daily AUC 并取均值，与 rank_ic 口径对齐，避免跨日预测分均值漂移扭曲全局排序；
    # 若无 trade_date 或单日截面均无有效正负类，再回退到全局 AUC。
    daily_aucs = _daily_auc_series(eval_df, "_pred", "_label") if has_trade_date else []
    auc = float(np.nanmean(daily_aucs)) if daily_aucs else _binary_auc(y_true, y_pred)
    # 方向检测：IC < 0 说明模型预测与标签方向相反
    score_direction = "normal" if np.isnan(ic) or ic >= 0 else "reversed"
    return {"ic": ic, "rank_ic": rank_ic, "rank_icir": rank_icir, "rmse": rmse, "auc": auc, "score_direction": score_direction}
