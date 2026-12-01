"""评估 13 模型 2026-09-01 ~ 2026-11-19 的每日截面选股能力。

口径：
- 预测：各子模型 `pred.parquet` 的 `pred`（T 日收盘后信号）。
- 前瞻收益：QuantDB `daily_forward` qfq 收盘价，T+1 收盘买入、T+6 收盘卖出
  （horizon=5 + 执行滞后 1），与训练标签 `execution_price=close` 同口径。
- 每日统计：Spearman RankIC、Top Decile / Bottom Decile 平均收益、
  Long-Short、Top20 平均收益/胜率。
- 期间：2026-09-01~2026-10-31 属于模型 test 段；2026-11-01~11-19 是
  test 之后的真正 OOS（最后 5 个交易日因前瞻收益未兑现不纳入）。

用法（容器内）：
    docker exec -w /app quantmind python backend/scripts/eval/assess_13models_sep_now.py
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from backend.shared.qfq_label_prices import load_qfq_label_panel
from backend.shared.stock_utils import StockCodeUtil

MODEL_ROOT = Path("/app/models/users/default/10000001")
RUN_PREFIX = "mdl_cn_qm_ab30_all13_20261127_e3cd5121"
MODEL_TYPES = (
    "lightgbm",
    "xgboost",
    "catboost",
    "linear",
    "random_forest",
    "mlp",
    "gru",
    "lstm",
    "alstm",
    "transformer",
    "tcn",
    "tabnet",
    "nativetft",
)
START = "2026-09-01"
END = "2026-11-19"  # T+6 最晚落到 2026-11-27（数据截止）
QFQ_START = "2026-08-20"
QFQ_END = "2026-11-27"
OUT_DIR = Path("/data/reports/13models_sep2026_eval")


def _model_name(dir_name: str) -> str | None:
    for mt in MODEL_TYPES:
        if f"_{mt}_" in dir_name:
            return mt
    return None


def load_forward_returns() -> pd.DataFrame:
    panel = load_qfq_label_panel("/data/quantdb", QFQ_START, QFQ_END, market="CN")
    if panel.empty:
        raise SystemExit("qfq panel empty: /data/quantdb/1_kline_data/daily_forward")
    panel = panel.sort_values(["symbol", "trade_date"])
    g = panel.groupby("symbol", sort=False)["_qfq_close"]
    panel["entry"] = g.shift(-1)
    panel["exit"] = g.shift(-6)
    panel["fwd5"] = panel["exit"] / panel["entry"] - 1.0
    return panel[["symbol", "trade_date", "fwd5"]]


def read_predictions(parquet: Path) -> pd.DataFrame:
    con = duckdb.connect(config={"memory_limit": "4GB", "threads": "4"})
    try:
        q = (
            "SELECT symbol, CAST(trade_date AS DATE) AS trade_date, pred "
            f"FROM read_parquet('{parquet.as_posix()}') "
            f"WHERE CAST(trade_date AS DATE) BETWEEN DATE '{START}' AND DATE '{END}'"
        )
        return con.execute(q).fetchdf()
    finally:
        con.close()


def load_size() -> pd.DataFrame:
    """读取 l1_factors 的流通市值（规模敞口检查）。"""
    con = duckdb.connect(config={"memory_limit": "4GB", "threads": "4"})
    try:
        q = (
            "SELECT symbol, CAST(date AS DATE) AS trade_date, fun_float_mv "
            "FROM read_parquet('/data/quantdb/6_ml_datasets/l1_factors/dt=*/data.parquet', "
            "hive_partitioning=true) "
            f"WHERE CAST(date AS DATE) BETWEEN DATE '{QFQ_START}' AND DATE '{QFQ_END}'"
        )
        df = con.execute(q).fetchdf()
    finally:
        con.close()
    df["symbol"] = df["symbol"].map(StockCodeUtil.to_prefix)
    return df.dropna(subset=["fun_float_mv"])


def daily_stats(frame: pd.DataFrame) -> pd.DataFrame:
    rows: list[dict] = []
    for day, sub in frame.groupby("trade_date", sort=True):
        s = sub.dropna(subset=["pred", "fwd5", "fun_float_mv"])
        if len(s) < 50:
            continue
        rank_ic = float(s["pred"].rank().corr(s["fwd5"].rank()))
        size_pct = s["fun_float_mv"].rank(pct=True)
        bucket = np.minimum((size_pct * 5).astype(int), 4)
        size_neutral = s["fwd5"] - s.groupby(bucket)["fwd5"].transform("mean")
        rank_ic_neutral = float(s["pred"].rank().corr(size_neutral.rank()))
        q = s["pred"].rank(pct=True)
        top = s.loc[q >= 0.9, "fwd5"]
        bot = s.loc[q <= 0.1, "fwd5"]
        top20_idx = s.nlargest(min(20, len(s)), "pred").index
        top20 = s.loc[top20_idx, "fwd5"]
        top20_neutral = size_neutral.loc[top20_idx]
        top20_size_pct = size_pct.loc[top20_idx]
        benchmark = float(s["benchmark_fwd5"].iloc[0])
        period = "test" if str(day) < "2026-11-01" else "oos"
        rows.append(
            {
                "date": str(day),
                "period": period,
                "n": int(len(s)),
                "benchmark": benchmark,
                "rank_ic": rank_ic,
                "rank_ic_neutral": rank_ic_neutral,
                "top_decile": float(top.mean()) if len(top) else np.nan,
                "bottom_decile": float(bot.mean()) if len(bot) else np.nan,
                "long_short": (
                    float(top.mean() - bot.mean()) if len(top) and len(bot) else np.nan
                ),
                "top20": float(top20.mean()) if len(top20) else np.nan,
                "top20_win": float((top20 > 0).mean()) if len(top20) else np.nan,
                "top20_size_pct": float(top20_size_pct.mean()) if len(top20) else np.nan,
                "top20_neutral": float(top20_neutral.mean()) if len(top20) else np.nan,
                "top_decile_excess": (
                    float(top.mean() - benchmark) if len(top) else np.nan
                ),
                "bottom_decile_excess": (
                    float(bot.mean() - benchmark) if len(bot) else np.nan
                ),
                "top20_excess": (
                    float(top20.mean() - benchmark) if len(top20) else np.nan
                ),
            }
        )
    return pd.DataFrame(rows)


def summarize(daily: pd.DataFrame) -> dict:
    ic = daily["rank_ic"].dropna()
    out = {
        "days": int(len(daily)),
        "benchmark_mean": float(daily["benchmark"].mean()),
        "ic_mean": float(ic.mean()) if len(ic) else None,
        "ic_std": float(ic.std(ddof=1)) if len(ic) > 1 else None,
        "icir": float(ic.mean() / ic.std(ddof=1)) if len(ic) > 1 and ic.std(ddof=1) else None,
        "ic_t": (
            float(ic.mean() / (ic.std(ddof=1) / np.sqrt(len(ic))))
            if len(ic) > 1 and ic.std(ddof=1)
            else None
        ),
        "ic_positive_rate": float((ic > 0).mean()) if len(ic) else None,
        "ic_neutral_mean": float(daily["rank_ic_neutral"].mean()),
        "ic_neutral_icir": (
            float(daily["rank_ic_neutral"].mean() / daily["rank_ic_neutral"].std(ddof=1))
            if daily["rank_ic_neutral"].std(ddof=1)
            else None
        ),
        "top_decile_mean": float(daily["top_decile"].mean()),
        "bottom_decile_mean": float(daily["bottom_decile"].mean()),
        "long_short_mean": float(daily["long_short"].mean()),
        "top20_mean": float(daily["top20"].mean()),
        "top20_excess_mean": float(daily["top20_excess"].mean()),
        "top20_win": float(daily["top20_win"].mean()),
        "top20_excess_win": float((daily["top20_excess"] > 0).mean()),
        "top20_neutral_mean": float(daily["top20_neutral"].mean()),
        "top20_neutral_win": float((daily["top20_neutral"] > 0).mean()),
        "top20_size_pct_mean": float(daily["top20_size_pct"].mean()),
        "top_decile_excess_mean": float(daily["top_decile_excess"].mean()),
        "bottom_decile_excess_mean": float(daily["bottom_decile_excess"].mean()),
        "top_decile_positive_rate": float((daily["top_decile"] > 0).mean()),
        "cum_top20": float((1 + daily["top20"].fillna(0)).prod() - 1),
        "cum_benchmark": float((1 + daily["benchmark"].fillna(0)).prod() - 1),
        "cum_long_short": float((1 + daily["long_short"].fillna(0)).prod() - 1),
    }
    return out


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    fwd = load_forward_returns()
    size = load_size()
    bench = (
        fwd.groupby("trade_date", as_index=False)["fwd5"]
        .mean()
        .rename(columns={"fwd5": "benchmark_fwd5"})
    )
    print(f"[eval] forward panel: {len(fwd):,} rows, {fwd['trade_date'].min()}~{fwd['trade_date'].max()}")

    all_daily: list[pd.DataFrame] = []
    summaries: list[dict] = []
    for d in sorted(MODEL_ROOT.glob(f"{RUN_PREFIX}_*")):
        name = _model_name(d.name)
        parquet = d / "pred.parquet"
        if name is None or not parquet.is_file():
            continue
        preds = read_predictions(parquet)
        merged = preds.merge(fwd, on=["symbol", "trade_date"], how="left").merge(
            bench, on="trade_date", how="left"
        ).merge(size, on=["symbol", "trade_date"], how="left")
        daily = daily_stats(merged)
        if daily.empty:
            print(f"[eval] {name}: no matured rows")
            continue
        daily.insert(0, "model", name)
        all_daily.append(daily)
        for period, part in (("all", daily), ("test", daily[daily.period == "test"]), ("oos", daily[daily.period == "oos"])):
            if part.empty:
                continue
            row = {"model": name, "period": period, **summarize(part)}
            summaries.append(row)
        s = next(r for r in summaries if r["model"] == name and r["period"] == "all")
        print(
            f"[eval] {name:14s} days={s['days']:2d} IC={s['ic_mean']:+.4f} "
            f"ICIR={s['icir']:+.3f} top20={s['top20_mean']*100:+.3f}% "
            f"exTop20={s['top20_excess_mean']*100:+.3f}% LS={s['long_short_mean']*100:+.3f}% "
            f"win={s['top20_win']*100:.1f}%"
        )

    if not all_daily:
        raise SystemExit("no model predictions found")

    daily_df = pd.concat(all_daily, ignore_index=True)
    daily_df.to_csv(OUT_DIR / "daily_model_stats.csv", index=False, encoding="utf-8-sig")
    summary_df = pd.DataFrame(summaries)
    summary_df.to_csv(OUT_DIR / "summary_by_period.csv", index=False, encoding="utf-8-sig")

    all_summary = summary_df[summary_df.period == "all"].sort_values("icir", ascending=False)
    lines = [
        "# 13 模型 2026-09-01~2026-11-19 截面选股评估",
        "",
        "口径：T 日 pred，T+1 收盘买入、T+6 收盘卖出（horizon 5 + 执行滞后 1），qfq 收盘价；未扣成本、未剔除涨跌停/ST。",
        "",
        "| 模型 | 天数 | RankIC | ICIR | IC t | IC>0 | 基准5日 | Top20 日均 | Top20 超额 | Top20 胜率 | 多空日均 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in all_summary.iterrows():
        lines.append(
            f"| {r['model']} | {int(r['days'])} | {r['ic_mean']:+.4f} | {r['icir']:+.3f} | "
            f"{r['ic_t']:+.2f} | {r['ic_positive_rate']*100:.1f}% | {r['benchmark_mean']*100:+.3f}% | "
            f"{r['top20_mean']*100:+.3f}% | {r['top20_excess_mean']*100:+.3f}% | "
            f"{r['top20_win']*100:.1f}% | {r['long_short_mean']*100:+.3f}% |"
        )
    lines.extend(
        [
            "",
            "test = 2026-09-01~2026-10-31（模型 test 段）；oos = 2026-11-01~2026-11-19（test 后真正 OOS）。",
            "",
            "### 分期对比（test vs OOS）",
            "",
            "| 模型 | test RankIC | OOS RankIC | test Top20超额 | OOS Top20超额 |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for model in all_summary["model"]:
        sub = summary_df[summary_df.model == model].set_index("period")
        def _v(period, col):
            if period not in sub.index:
                return "—"
            v = sub.loc[period, col]
            return f"{float(v)*100:+.3f}%" if col == "top20_excess_mean" else f"{float(v):+.4f}"
        lines.append(
            f"| {model} | {_v('test','ic_mean')} | {_v('oos','ic_mean')} | "
            f"{_v('test','top20_excess_mean')} | {_v('oos','top20_excess_mean')} |"
        )
    lines.extend(
        [
            "",
            "### 规模敞口（Top20 规模分位 / 规模中性）",
            "",
            "| 模型 | Top20 规模分位 | 规模中性 RankIC | 规模中性 Top20 | 规模中性 Top20 胜率 |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for _, r in all_summary.sort_values("ic_neutral_icir", ascending=False).iterrows():
        lines.append(
            f"| {r['model']} | {r['top20_size_pct_mean']*100:.1f}% | {r['ic_neutral_mean']:+.4f} | "
            f"{r['top20_neutral_mean']*100:+.3f}% | {r['top20_neutral_win']*100:.1f}% |"
        )
    lines.extend(
        [
            "",
            f"明细：`{OUT_DIR / 'daily_model_stats.csv'}`；分期汇总：`{OUT_DIR / 'summary_by_period.csv'}`",
        ]
    )
    (OUT_DIR / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    print(f"[eval] wrote {OUT_DIR}")


if __name__ == "__main__":
    main()
