"""最近一周（2026-11-23 周一买入 → 2026-11-27 周五卖出）13 模型 Top20 组合收益。

信号日：2026-11-20 收盘（T 日信号，T+1 周一执行）。
买入：2026-11-23 收盘（模型口径 execution_price=close）；同时给出周一开盘买入口径。
卖出：2026-11-27 收盘。
组合：Top20 等权，总资金 100 万。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from backend.shared.qfq_label_prices import load_qfq_label_panel
from backend.shared.stock_utils import StockCodeUtil

MODEL_ROOT = Path("/app/models/users/default/10000001")
RUN_PREFIX = "mdl_cn_qm_ab30_all13_20261127_e3cd5121"
MODEL_TYPES = (
    "lightgbm", "xgboost", "catboost", "linear", "random_forest", "mlp",
    "gru", "lstm", "alstm", "transformer", "tcn", "tabnet", "nativetft",
)
SIGNAL_DATE = "2026-11-20"
ENTRY_DATE = "2026-11-23"
EXIT_DATE = "2026-11-27"
CAPITAL = 1_000_000.0
TOP_K = 20
OUT_DIR = Path("/data/reports/13models_sep2026_eval")


def model_name(dir_name: str) -> str | None:
    for mt in MODEL_TYPES:
        if f"_{mt}_" in dir_name:
            return mt
    return None


def load_prices(start: str, end: str) -> pd.DataFrame:
    panel = load_qfq_label_panel("/data/quantdb", start, end, market="CN")
    panel["symbol"] = panel["symbol"].map(StockCodeUtil.to_prefix)
    panel["d"] = pd.to_datetime(panel["trade_date"]).dt.strftime("%Y-%m-%d")
    return panel


def read_pred(parquet: Path) -> pd.DataFrame:
    con = duckdb.connect(config={"memory_limit": "4GB", "threads": "4"})
    try:
        return con.execute(
            "SELECT symbol, CAST(trade_date AS DATE) AS trade_date, pred "
            f"FROM read_parquet('{parquet.as_posix()}') "
            f"WHERE CAST(trade_date AS DATE) = DATE '{SIGNAL_DATE}'"
        ).fetchdf()
    finally:
        con.close()


def main() -> None:
    global SIGNAL_DATE, ENTRY_DATE, EXIT_DATE
    parser = argparse.ArgumentParser()
    parser.add_argument("--signal-date", default=SIGNAL_DATE)
    parser.add_argument("--entry-date", default=ENTRY_DATE)
    parser.add_argument("--exit-date", default=EXIT_DATE)
    parser.add_argument("--tag", default="")
    args = parser.parse_args()
    SIGNAL_DATE, ENTRY_DATE, EXIT_DATE = args.signal_date, args.entry_date, args.exit_date

    load_start = (pd.Timestamp(ENTRY_DATE) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    load_end = (pd.Timestamp(EXIT_DATE) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    px = load_prices(load_start, load_end)
    close = px.pivot(index="symbol", columns="d", values="_qfq_close")
    open_ = px.pivot(index="symbol", columns="d", values="_qfq_open")
    entry_close = close[ENTRY_DATE]
    entry_open = open_[ENTRY_DATE]
    exit_close = close[EXIT_DATE]
    bench = pd.DataFrame(
        {"entry_close": entry_close, "entry_open": entry_open, "exit_close": exit_close}
    ).dropna()
    bench_ret_close = float((bench["exit_close"] / bench["entry_close"] - 1).mean())
    bench_ret_open = float((bench["exit_close"] / bench["entry_open"] - 1).mean())
    print(
        f"信号日 {SIGNAL_DATE} → 买入 {ENTRY_DATE} → 卖出 {EXIT_DATE}，资金 {CAPITAL:,.0f}\n"
        f"等权全市场基准：周一收盘买 {bench_ret_close*100:+.3f}% / 周一开盘买 {bench_ret_open*100:+.3f}%"
    )
    print(f"{'model':14s} {'n':>3s} {'收盘买收益':>10s} {'100万盈亏':>12s} {'开盘买收益':>10s} {'100万盈亏':>12s}")
    rows = []
    winners: dict[str, pd.DataFrame] = {}
    for d in sorted(MODEL_ROOT.glob(f"{RUN_PREFIX}_*")):
        name = model_name(d.name)
        p = d / "pred.parquet"
        if name is None or not p.is_file():
            continue
        preds = read_pred(p)
        top = preds.nlargest(min(TOP_K, len(preds)), "pred")[["symbol", "pred"]].copy()
        top["entry_close"] = top["symbol"].map(entry_close)
        top["entry_open"] = top["symbol"].map(entry_open)
        top["exit_close"] = top["symbol"].map(exit_close)
        top = top.dropna(subset=["entry_close", "entry_open", "exit_close"])
        if top.empty:
            continue
        top["ret_close"] = top["exit_close"] / top["entry_close"] - 1.0
        top["ret_open"] = top["exit_close"] / top["entry_open"] - 1.0
        ret_c = float(top["ret_close"].mean())
        ret_o = float(top["ret_open"].mean())
        rows.append((name, len(top), ret_c, ret_o))
        winners[name] = top.sort_values("ret_close", ascending=False)
        print(
            f"{name:14s} {len(top):3d} {ret_c*100:+10.3f}% {CAPITAL*ret_c:+12,.0f} "
            f"{ret_o*100:+10.3f}% {CAPITAL*ret_o:+12,.0f}"
        )
    rows.sort(key=lambda x: x[2], reverse=True)
    print("\n按周一收盘买入收益排序：")
    for i, (name, n, rc, ro) in enumerate(rows, 1):
        print(f"{i:2d}. {name:14s} {rc*100:+.3f}%  ({CAPITAL*rc:+,.0f})  开盘口径 {ro*100:+.3f}%")
    best = rows[0][0]
    print(f"\n冠军 {best} 的 Top20 明细（按个股收益排序）：")
    detail = winners[best][["symbol", "pred", "entry_close", "exit_close", "ret_close"]].copy()
    detail["weight"] = CAPITAL / len(detail)
    detail["pnl"] = detail["weight"] * detail["ret_close"]
    detail["ret_close"] = (detail["ret_close"] * 100).round(2)
    print(detail.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print(f"\n冠军合计：{CAPITAL*rows[0][2]:+,.0f} 元 ({rows[0][2]*100:+.3f}%)")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    summary = pd.DataFrame(rows, columns=["model", "n", "ret_close", "ret_open"])
    summary["pnl_close"] = CAPITAL * summary["ret_close"]
    summary["pnl_open"] = CAPITAL * summary["ret_open"]
    summary.sort_values("ret_close", ascending=False).to_csv(
        OUT_DIR / f"recent_week_top20_all_models{args.tag}.csv",
        index=False,
        encoding="utf-8-sig",
    )
    detail.to_csv(
        OUT_DIR / f"recent_week_top20_{best}{args.tag}.csv",
        index=False,
        encoding="utf-8-sig",
    )
    print(f"[saved] {OUT_DIR}")


if __name__ == "__main__":
    main()
