"""pred.parquet 落盘列裁剪（控制模型下载体积）。

训练过程的 ``pred_df`` 会携带 eval_report 需要的附加列（真实收益、OHLC、
多周期 label、中性化控制变量等），但平台读取 pred.parquet 只需要
``symbol/trade_date/pred``，另加 ``label/split`` 供评估与图表、``pred_vol``
供风险层。DL 全量帧曾因此把 pred.parquet 写成 ~955MB（10.4M 行 × 22 列），
同特征 LightGBM 只有 ~168MB（5 列）。

只裁剪**写盘副本**：内存里的 pred_df 保持完整，eval_report / gates /
strict eval 仍能使用附加列；落盘文件与历史 LGB pred.parquet 的 5 列口径对齐。
"""

from __future__ import annotations

import pandas as pd

#: 平台读取/评估/风险层需要的最小列；存在才保留。
PRED_PARQUET_COLUMNS: tuple[str, ...] = (
    "symbol",
    "trade_date",
    "label",
    "pred",
    "split",
    "pred_vol",
)


def compact_pred_frame(pred_df: pd.DataFrame) -> pd.DataFrame:
    """返回仅含标准列的落盘副本；不修改入参。"""
    if not isinstance(pred_df, pd.DataFrame) or pred_df.empty:
        return pred_df
    cols = [c for c in PRED_PARQUET_COLUMNS if c in pred_df.columns]
    if not cols:
        return pred_df
    return pred_df.loc[:, cols]
