"""训练评估报告「可交易性」口径回归：次日涨跌停（买不进/卖不出）必须剔除。

背景（2026-11-23 用户口径）：评估报告的分层收益/多空净值若把「次日开盘涨停
买不进」的样本算进去，多空年化会虚高到 200%+。compute_eval_report 在真实收益
口径下按 entry_return = 执行日价格 / 前收 - 1 与板块涨跌幅上限比较，剔除不可成交行。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd

_TRAINING_DIR = Path(__file__).resolve().parents[2] / "docker" / "training"
if str(_TRAINING_DIR) not in sys.path:
    sys.path.insert(0, str(_TRAINING_DIR))


def _load_metrics_module():
    """按文件直载 model_trainers/metrics.py（与 test_training_metrics_frame_copy 同款）。"""
    path = _TRAINING_DIR / "model_trainers" / "metrics.py"
    spec = importlib.util.spec_from_file_location("qm_training_metrics_tradability", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


_M = _load_metrics_module()


def _two_day_frame(symbol: str, close_t: float, next_open: float, next_close: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": [symbol, symbol],
            "trade_date": pd.to_datetime(["2025-01-02", "2025-01-03"]),
            "close": [close_t, next_close],
            "open": [close_t, next_open],
        }
    )


def test_next_open_limit_up_excluded_on_10pct_board():
    df = _two_day_frame("SH600000", 10.0, 11.0, 11.0)
    kept, info = _M._apply_entry_tradability(df, "open")
    assert info["applied"] is True
    assert info["excluded_limit_up"] == 1
    # 只剩最后一天（没有下一根 bar，无法判定，保留）
    assert len(kept) == 1


def test_next_open_limit_down_excluded():
    df = _two_day_frame("SH600000", 10.0, 9.0, 9.0)
    kept, info = _M._apply_entry_tradability(df, "open")
    assert info["excluded_limit_down"] == 1
    assert len(kept) == 1


def test_20pct_board_uses_wider_limit():
    # 创业板 20%：次日开盘 -10% 不是跌停，应保留
    kept, info = _M._apply_entry_tradability(_two_day_frame("SZ300001", 10.0, 9.0, 9.0), "open")
    assert info["excluded_limit_down"] == 0
    assert len(kept) == 2
    # -20% 才是跌停
    kept2, info2 = _M._apply_entry_tradability(_two_day_frame("SZ300001", 10.0, 8.0, 8.0), "open")
    assert info2["excluded_limit_down"] == 1
    assert len(kept2) == 1


def test_close_execution_uses_next_close():
    # 执行价=收盘：次日开盘正常但次日收盘涨停 → 买不进
    kept, info = _M._apply_entry_tradability(_two_day_frame("SH600000", 10.0, 10.2, 11.0), "close")
    assert info["method"] == "next_close_vs_prev_close"
    assert info["excluded_limit_up"] == 1
    assert len(kept) == 1
    # 同样的帧按开盘执行则不算涨停
    kept_open, info_open = _M._apply_entry_tradability(_two_day_frame("SH600000", 10.0, 10.2, 11.0), "open")
    assert info_open["excluded_limit_up"] == 0


def test_missing_price_columns_marks_not_applied():
    df = pd.DataFrame({"symbol": ["SH600000"], "trade_date": [pd.Timestamp("2025-01-02")]})
    kept, info = _M._apply_entry_tradability(df, "open")
    assert info["applied"] is False
    assert len(kept) == 1


def test_compute_eval_report_excludes_limit_rows():
    dates = pd.bdate_range("2025-01-02", periods=5)
    rows = []
    symbols = [("SH600000", 11.0), *[(f"SZ00{i:04d}", 10.1) for i in range(2, 12)]]
    for i, (symbol, next_open) in enumerate(symbols):
        for idx, date in enumerate(dates):
            rows.append(
                {
                    "symbol": symbol,
                    "trade_date": date,
                    "pred": float(i),
                    "label_return": 0.01 + 0.001 * i,
                    "open": next_open,
                    "close": 10.0,
                }
            )
    report = _M.compute_eval_report(pd.DataFrame(rows), execution_price="open")
    # 600000 的前 4 行次日开盘 +10%（涨停买不进）被剔除；最后一行无次日 bar 保留
    assert report["tradability"]["applied"] is True
    assert report["tradability"]["excluded_limit_up"] == 4
    assert report["n_rows"] == 10 * 5 + 1


def test_rank_basis_marks_tradability_skipped():
    dates = pd.bdate_range("2025-01-02", periods=3)
    rows = []
    for i in range(12):
        for idx, date in enumerate(dates):
            rows.append(
                {
                    "symbol": f"SZ{i:06d}",
                    "trade_date": date,
                    "pred": float(i),
                    "label": 0.2 + 0.01 * i + 0.001 * idx,
                }
            )
    report = _M.compute_eval_report(pd.DataFrame(rows))
    assert report["return_basis"] == "label_rank"
    assert report["tradability"]["applied"] is False
