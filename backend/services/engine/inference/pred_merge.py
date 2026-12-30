"""推理分数回写 pred.parquet 的共享工具。

两套推理数据的一致性维护：
- A 套：engine_signal_scores（单日批次，symbol 纯数字，trade_date=T+1 信号生效日）
- B 套：模型目录 pred.parquet（历史分数序列，symbol 后缀式 600036.SH，trade_date=T 数据日）

coverage 缺口判定与个股分数曲线均读 B 套；每日自动推理与一键补全成功后
须把真实分数合并回 B 套，否则 B 套停在训练日，缺口与曲线永不更新。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path


def merge_signals_into_pred(
    parquet_file: Path,
    signals_by_date: list[tuple[str, list[dict]]],
    *,
    create_if_missing: bool = False,
    zero_volume_dates: Iterable[str] = (),
) -> int:
    """把 runner 真实推理分数合并进 pred.parquet。

    - symbol 归一为后缀式（pred.parquet 约定：600036.SH）
    - 按 (symbol, trade_date) 去重，新分数覆盖旧值
    - 临时文件 + 原子替换，避免并发读到半写文件
    - 默认不凭单日数据创建残缺历史（create_if_missing=False 时文件
      不存在直接返回 0）
    - 补齐已有截面内的零成交上市股票，保留已存在的分数。
      zero_volume_dates 可指定仅补零成交分数的历史日期。
    - 合并的同时刷新「按日物化分片」（pred_daily/dt=YYYYMMDD/data.parquet），
      供投研平台按日直读单日截面，避免重复全文件扫描

    返回本次写入的行数。
    """
    import os
    import tempfile

    import duckdb
    import pandas as pd
    from filelock import FileLock

    from backend.shared.prediction_normalization import normalize_prediction_frame
    from backend.shared.stock_utils import StockCodeUtil

    from .zero_volume_scores import zero_volume_symbols

    if not parquet_file.is_file() and not create_if_missing:
        return 0

    rows = []
    for d, signals in signals_by_date:
        for s in signals or []:
            sym = StockCodeUtil.normalize(str(s.get("symbol", "")))
            if not re.match(r"^\d{6}\.(SH|SZ|BJ)$", sym):
                continue
            try:
                score = float(s.get("score"))
            except (TypeError, ValueError):
                continue
            rows.append(
                {
                    "symbol": sym,
                    "trade_date": pd.Timestamp(d),
                    # 推理日无真实标签；用 NaN 保持 label 列 float64 类型不变
                    "label": float("nan"),
                    "pred": score,
                    "split": "test",
                }
            )
    repair_days = set(zero_volume_dates)
    if not rows and not repair_days:
        return 0
    new_df = normalize_prediction_frame(pd.DataFrame(rows)) if rows else None
    model_dir = parquet_file.parent
    if model_dir.name == "pred" and not (model_dir / "metadata.json").is_file():
        model_dir = model_dir.parent
    score_days = {str(row["trade_date"].date()) for row in rows}
    zero_symbols = zero_volume_symbols(model_dir, score_days | repair_days)

    with FileLock(f"{parquet_file}.lock"), duckdb.connect() as con:
        frames = []
        if parquet_file.is_file():
            existing = con.execute(
                "SELECT * FROM read_parquet(?)", [str(parquet_file)]
            ).df()
            frames.append(normalize_prediction_frame(existing))
        if new_df is not None:
            frames.append(new_df)
        if not frames:
            return 0

        combined = (
            pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
        )
        zero_rows = []
        if "pred" not in combined:
            return 0
        for day, symbols in zero_symbols.items():
            timestamp = pd.Timestamp(day)
            existing_scores = combined.loc[
                combined["trade_date"].eq(timestamp) & combined["pred"].notna(),
                "symbol",
            ]
            if existing_scores.empty:
                continue
            zero_rows.extend(
                {
                    "symbol": symbol,
                    "trade_date": timestamp,
                    "label": float("nan"),
                    "pred": 0.0,
                    "split": "test",
                }
                for symbol in sorted(symbols.difference(existing_scores))
            )
        if zero_rows:
            combined = pd.concat([combined, pd.DataFrame(zero_rows)], ignore_index=True)
        if not rows and not zero_rows:
            return 0

        combined = combined.drop_duplicates(
            subset=["symbol", "trade_date"], keep="last"
        )
        combined = combined.sort_values(["trade_date", "symbol"]).reset_index(drop=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=str(parquet_file.parent), suffix=".parquet.tmp"
        )
        os.close(tmp_fd)
        try:
            combined.to_parquet(tmp_path, index=False)
            os.replace(tmp_path, str(parquet_file))
        finally:
            Path(tmp_path).unlink(missing_ok=True)

        # 同步刷新改到的日截面。
        dates = {row["trade_date"].normalize() for row in [*rows, *zero_rows]}
        _refresh_pred_daily(
            parquet_file, combined.loc[combined["trade_date"].isin(dates)]
        )
        return (len(new_df) if new_df is not None else 0) + len(zero_rows)


def _refresh_pred_daily(parquet_file: Path, new_df) -> None:
    """把本次写入的每日截面刷新到 pred_daily/dt=YYYYMMDD/data.parquet。

    物化分片是投研平台的读取加速层（惰性物化 + 推理合并后主动刷新），
    仅保存 symbol/pred 两列，已剔除 B 股/北交所/指数（与投研口径一致）。
    """
    import os
    import tempfile

    import pandas as pd

    if new_df.empty or "trade_date" not in new_df.columns:
        return
    daily_dir = parquet_file.parent / "pred_daily"
    for d, grp in new_df.groupby(new_df["trade_date"].dt.normalize()):
        date_str = d.strftime("%Y-%m-%d")
        rows = []
        for _, r in grp.iterrows():
            sym = str(r.get("symbol", ""))
            if not re.match(r"^\d{6}\.(SH|SZ|BJ)$", sym):
                continue
            code, _, market = sym.partition(".")
            if market == "SH" and code.startswith("000"):
                continue
            if market == "SZ" and code.startswith("399"):
                continue
            if market == "SH" and code.startswith("900"):
                continue
            if market == "SZ" and code.startswith("200"):
                continue
            if market == "BJ":
                continue
            pred_val = r.get("pred")
            if pred_val is None or (isinstance(pred_val, float) and pd.isna(pred_val)):
                continue
            rows.append({"symbol": sym, "score": float(pred_val)})
        if not rows:
            continue
        part = daily_dir / f"dt={date_str.replace('-', '')}" / "data.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(dir=str(part.parent), suffix=".parquet.tmp")
        os.close(tmp_fd)
        pd.DataFrame(rows).to_parquet(tmp_path, index=False)
        os.replace(tmp_path, str(part))
