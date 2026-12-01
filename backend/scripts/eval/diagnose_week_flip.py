"""诊断：为什么 13 模型在相邻两周出现「全亏 → 全赚 + 冠军轮换」。

输出四块：
1. 两周按板块的等权收益 / 周一隔夜跳空；
2. 各模型 Top20 的板块分布、模型间 Top20 重合度、相邻两周重叠；
3. 13 模型 Top20 日收益相关性与两周收益排名相关；
4. 9-11 月十分位收益（验证「IC 正但 Top 尾弱」）。
"""

from __future__ import annotations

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
WEEKS = [
    ("prev", "2026-11-13", "2026-11-16", "2026-11-20"),
    ("last", "2026-11-20", "2026-11-23", "2026-11-27"),
]
EVAL_START, EVAL_END = "2026-09-01", "2026-11-19"


def model_name(dir_name: str) -> str | None:
    for mt in MODEL_TYPES:
        if f"_{mt}_" in dir_name:
            return mt
    return None


def board(symbol: str) -> str:
    s = str(symbol).upper()
    if s.startswith(("SH688", "SH689")):
        return "STAR"
    if s.startswith(("SZ300", "SZ301")):
        return "ChiNext"
    if s.startswith("SH6"):
        return "SH_main"
    if s.startswith("SZ0"):
        return "SZ_main"
    if s.startswith("BJ"):
        return "Beijing"
    return "Other"


def load_prices() -> pd.DataFrame:
    p = load_qfq_label_panel("/data/quantdb", "2026-08-01", "2026-11-28", market="CN")
    p["symbol"] = p["symbol"].map(StockCodeUtil.to_prefix)
    p["d"] = pd.to_datetime(p["trade_date"]).dt.strftime("%Y-%m-%d")
    return p


def read_pred(parquet: Path, date: str) -> pd.DataFrame:
    con = duckdb.connect(config={"memory_limit": "4GB", "threads": "4"})
    try:
        return con.execute(
            "SELECT symbol, pred FROM read_parquet('{p}') WHERE CAST(trade_date AS DATE)=DATE '{d}'".format(
                p=parquet.as_posix(), d=date
            )
        ).fetchdf()
    finally:
        con.close()


def main() -> None:
    px = load_prices()
    close = px.pivot(index="symbol", columns="d", values="_qfq_close")
    open_ = px.pivot(index="symbol", columns="d", values="_qfq_open")

    print("=== 1. 两周板块等权收益 / 周一隔夜跳空 ===")
    for tag, sig, entry, exitd in WEEKS:
        prev_fri = (pd.Timestamp(entry) - pd.Timedelta(days=3)).strftime("%Y-%m-%d")
        # 精确取信号日（上周五）
        prev_fri = sig
        frame = pd.DataFrame(
            {
                "prev_close": close[prev_fri],
                "entry_open": open_[entry],
                "entry_close": close[entry],
                "exit_close": close[exitd],
            }
        ).dropna()
        frame["ret_close"] = frame.exit_close / frame.entry_close - 1
        frame["ret_open"] = frame.exit_close / frame.entry_open - 1
        frame["gap"] = frame.entry_open / frame.prev_close - 1
        frame["board"] = [board(s) for s in frame.index]
        agg = frame.groupby("board").agg(
            n=("ret_close", "size"),
            ret_close=("ret_close", "mean"),
            ret_open=("ret_open", "mean"),
            gap=("gap", "mean"),
        )
        print(f"\n{tag} 周（{entry} 买 → {exitd} 卖，信号 {sig}）：")
        print(
            (agg * [1, 100, 100, 100])
            .rename(columns={"ret_close": "收盘买%", "ret_open": "开盘买%", "gap": "周一跳空%"})
            .round(3)
            .to_string()
        )
        print(
            f"全市场等权：收盘买 {frame.ret_close.mean()*100:+.3f}% / "
            f"开盘买 {frame.ret_open.mean()*100:+.3f}% / 跳空 {frame.gap.mean()*100:+.3f}%"
        )

    print("\n=== 2. Top20 板块分布 / 重合度 ===")
    top_sets: dict[tuple[str, str], set[str]] = {}
    for tag, sig, _, _ in WEEKS:
        for d in sorted(MODEL_ROOT.glob(f"{RUN_PREFIX}_*")):
            name = model_name(d.name)
            p = d / "pred.parquet"
            if name is None or not p.is_file():
                continue
            preds = read_pred(p, sig)
            top = set(preds.nlargest(20, "pred")["symbol"])
            top_sets[(tag, name)] = top
            counts = pd.Series([board(s) for s in top]).value_counts().to_dict()
            print(f"{tag:4s} {name:14s} " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())))

    for tag, sig, _, _ in WEEKS:
        names = [n for (t, n) in top_sets if t == tag]
        vals = []
        for i, a in enumerate(names):
            for b in names[i + 1 :]:
                sa, sb = top_sets[(tag, a)], top_sets[(tag, b)]
                vals.append(len(sa & sb) / len(sa | sb))
        print(f"{tag} 周模型间 Top20 平均 Jaccard = {np.mean(vals):.3f}")
    for name in sorted({n for (_, n) in top_sets}):
        a = top_sets.get(("prev", name), set())
        b = top_sets.get(("last", name), set())
        if a and b:
            print(f"相邻两周同一模型 Top20 重叠 {name:14s} {len(a & b)}/20")

    print("\n=== 3. 模型 Top20 日收益相关性 / 两周排名相关 ===")
    daily = pd.read_csv("/data/reports/13models_sep2026_eval/daily_model_stats.csv")
    piv = daily.pivot(index="date", columns="model", values="top20")
    corr = piv.corr()
    off = corr.to_numpy()[np.triu_indices_from(corr, k=1)]
    print(f"13 模型 Top20 日收益平均两两相关 = {np.nanmean(off):.3f}")
    prev = pd.read_csv("/data/reports/13models_sep2026_eval/recent_week_top20_all_models_prev.csv").set_index("model")["ret_close"]
    last = pd.read_csv("/data/reports/13models_sep2026_eval/recent_week_top20_all_models.csv").set_index("model")["ret_close"]
    common = prev.index.intersection(last.index)
    spr = prev.loc[common].corr(last.loc[common], method="spearman")
    print(f"相邻两周模型收益 Spearman = {spr:+.3f}（n={len(common)}）")

    print("\n=== 4. 9-11 月十分位收益（Top 尾 vs 次高尾）===")
    fwd_panel = load_prices()[["symbol", "trade_date", "_qfq_close"]].copy()
    fwd_panel = fwd_panel.sort_values(["symbol", "trade_date"])
    g = fwd_panel.groupby("symbol", sort=False)["_qfq_close"]
    fwd_panel["fwd5"] = g.shift(-6) / g.shift(-1) - 1
    fwd = fwd_panel[["symbol", "trade_date", "fwd5"]]
    print(f"{'model':14s} " + " ".join(f"D{i}" for i in range(1, 11)) + "  D10-D9")
    for d in sorted(MODEL_ROOT.glob(f"{RUN_PREFIX}_*")):
        name = model_name(d.name)
        p = d / "pred.parquet"
        if name is None or not p.is_file():
            continue
        con = duckdb.connect(config={"memory_limit": "4GB", "threads": "4"})
        try:
            preds = con.execute(
                "SELECT symbol, CAST(trade_date AS DATE) AS trade_date, pred FROM read_parquet('{p}') "
                "WHERE CAST(trade_date AS DATE) BETWEEN DATE '{s}' AND DATE '{e}'".format(
                    p=p.as_posix(), s=EVAL_START, e=EVAL_END
                )
            ).fetchdf()
        finally:
            con.close()
        merged = preds.merge(fwd, on=["symbol", "trade_date"], how="left").dropna(subset=["pred", "fwd5"])
        rows = []
        for _, s in merged.groupby("trade_date"):
            if len(s) < 100:
                continue
            dec = pd.qcut(s["pred"].rank(method="first"), 10, labels=False, duplicates="drop") + 1
            rows.append(s.groupby(dec)["fwd5"].mean())
        if not rows:
            continue
        avg = pd.concat(rows, axis=1).mean(axis=1)
        vals = [avg.get(i, np.nan) * 100 for i in range(1, 11)]
        print(f"{name:14s} " + " ".join(f"{v:+.2f}" for v in vals) + f"  {vals[9]-vals[8]:+.2f}")


if __name__ == "__main__":
    main()
