"""9-11 月每周五 Top20 的板块分布与「板块/个股选得准不准」。

- 信号日：2026-09 ~ 2026-11 的每个周五（有交易的周五）。
- 买入/卖出：下周一收盘买入、下周五收盘卖出（遇长假取该周最后一个交易日）。
- 板块：`instrument_list.rs_hyname`（通达信二级行业）。
- 分解：Top20 收益 = 板块配置（按 Top20 的行业权重 × 行业等权收益）+ 行业内选股。
- 另给：每周 Top 板块、其下周收益/排名；每模型板块配置超额、选股超额、命中率。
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
OUT_DIR = Path("/data/reports/13models_sep2026_eval")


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


def load_industry() -> pd.DataFrame:
    p = "/data/quantdb/2_base_sector/instrument_detail/instrument_list.parquet"
    df = duckdb.sql(
        f"SELECT Symbol AS symbol, rs_hyname AS industry FROM read_parquet('{p}')"
    ).fetchdf()
    df["symbol"] = df["symbol"].map(StockCodeUtil.to_prefix)
    df["industry"] = df["industry"].fillna("未分类").astype(str)
    return df.drop_duplicates("symbol")


def load_prices() -> pd.DataFrame:
    p = load_qfq_label_panel("/data/quantdb", "2026-08-25", "2026-12-05", market="CN")
    p["symbol"] = p["symbol"].map(StockCodeUtil.to_prefix)
    p["d"] = pd.to_datetime(p["trade_date"]).dt.strftime("%Y-%m-%d")
    p["wd"] = pd.to_datetime(p["trade_date"]).dt.weekday
    return p


def read_preds(parquet: Path) -> pd.DataFrame:
    con = duckdb.connect(config={"memory_limit": "4GB", "threads": "4"})
    try:
        return con.execute(
            "SELECT symbol, CAST(trade_date AS DATE) AS trade_date, pred "
            f"FROM read_parquet('{parquet.as_posix()}') "
            "WHERE CAST(trade_date AS DATE) BETWEEN DATE '2026-09-01' AND DATE '2026-11-27'"
        ).fetchdf()
    finally:
        con.close()


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    px = load_prices()
    close = px.pivot(index="symbol", columns="d", values="_qfq_close")
    dates = sorted(px["d"].unique())
    fridays = [d for d in dates if pd.Timestamp(d).weekday() == 4 and "2026-09-01" <= d <= "2026-11-30"]
    industry = load_industry().set_index("symbol")["industry"]

    weekly_rows: list[dict] = []
    model_week_rows: list[dict] = []
    pooled_rows: list[dict] = []

    for sig in fridays:
        # 下周一：信号日之后第一个交易日；下周五：信号日+7 天内最后一个交易日
        after = [d for d in dates if d > sig]
        if not after:
            continue
        entry = after[0]
        next_fri = (pd.Timestamp(sig) + pd.Timedelta(days=7)).strftime("%Y-%m-%d")
        window = [d for d in dates if entry <= d <= next_fri]
        if len(window) < 2:
            continue
        exitd = window[-1]
        ret = (close[exitd] / close[entry] - 1).dropna()
        if len(ret) < 100:
            continue
        ret.name = "ret"
        sect = pd.DataFrame({"ret": ret})
        sect["industry"] = [industry.get(s, "未分类") for s in sect.index]
        sector_ret = sect.groupby("industry")["ret"].agg(["mean", "size"])
        sector_ret = sector_ret[sector_ret["size"] >= 3]
        market_ret = float(ret.mean())
        # 行业排名（1=最好）
        sector_rank = sector_ret["mean"].rank(ascending=False, method="min")
        median_sector = float(sector_ret["mean"].median())

        preds_by_model: dict[str, pd.DataFrame] = {}
        for d in sorted(MODEL_ROOT.glob(f"{RUN_PREFIX}_*")):
            name = model_name(d.name)
            p = d / "pred.parquet"
            if name is None or not p.is_file():
                continue
            preds = read_preds(p)
            preds = preds[preds["trade_date"].astype(str) == sig]
            if len(preds) < 50:
                continue
            top = preds.nlargest(20, "pred")[["symbol", "pred"]].copy()
            top["industry"] = [industry.get(s, "未分类") for s in top["symbol"]]
            top["ret"] = top["symbol"].map(ret)
            top = top.dropna(subset=["ret"])
            if len(top) < 10:
                continue
            preds_by_model[name] = top
            w = top["industry"].value_counts(normalize=True)
            alloc = float((w * sector_ret["mean"].reindex(w.index).fillna(0)).sum())
            top20_ret = float(top["ret"].mean())
            top_ind = str(w.index[0])
            top_ind_rank = int(sector_rank.get(top_ind, len(sector_ret) + 1))
            top_ind_n = int(sector_ret["size"].get(top_ind, 0))
            top_ind_ret = float(sector_ret["mean"].get(top_ind, np.nan))
            model_week_rows.append(
                {
                    "signal_date": sig,
                    "entry": entry,
                    "exit": exitd,
                    "model": name,
                    "n": len(top),
                    "top20_ret": top20_ret,
                    "market_ret": market_ret,
                    "total_excess": top20_ret - market_ret,
                    "alloc_ret": alloc,
                    "alloc_excess": alloc - market_ret,
                    "selection": top20_ret - alloc,
                    "top_industry": top_ind,
                    "top_industry_rank": top_ind_rank,
                    "top_industry_n": top_ind_n,
                    "top_industry_ret": top_ind_ret,
                    "sector_hit": bool(top_ind_ret > median_sector),
                    "top_industry_weight": float(w.iloc[0]),
                }
            )

        if not preds_by_model:
            continue
        pooled = pd.concat(preds_by_model.values(), ignore_index=True)
        counts = pooled["industry"].value_counts()
        top_secs = counts.head(3)
        board_counts = pooled["symbol"].map(board).value_counts(normalize=True)
        pooled_rows.append(
            {
                "signal_date": sig,
                "entry": entry,
                "exit": exitd,
                "market_ret": market_ret,
                "n_models": len(preds_by_model),
                "unique_stocks": int(pooled["symbol"].nunique()),
                "top_sectors": " | ".join(f"{k}({v})" for k, v in top_secs.items()),
                "top_sector_details": " | ".join(
                    f"{k}: {sector_ret['mean'].get(k, np.nan)*100:+.2f}% "
                    f"rank {int(sector_rank.get(k, 0))}/{len(sector_ret)}"
                    for k in top_secs.index
                ),
                "STAR_pct": float(board_counts.get("STAR", 0) * 100),
                "ChiNext_pct": float(board_counts.get("ChiNext", 0) * 100),
                "main_pct": float(
                    (board_counts.get("SH_main", 0) + board_counts.get("SZ_main", 0)) * 100
                ),
                "pooled_top20_ret": float(pooled["ret"].mean()),
                "pooled_excess": float(pooled["ret"].mean() - market_ret),
            }
        )
        print(
            f"{sig} → {entry}~{exitd} 市场 {market_ret*100:+.2f}% | "
            f"Top板块 {pooled_rows[-1]['top_sectors']} | "
            f"双创 {board_counts.get('STAR',0)*100+board_counts.get('ChiNext',0)*100:.0f}%"
        )

    weekly = pd.DataFrame(pooled_rows)
    model_week = pd.DataFrame(model_week_rows)
    weekly.to_csv(OUT_DIR / "weekly_sector_pooled.csv", index=False, encoding="utf-8-sig")
    model_week.to_csv(OUT_DIR / "weekly_sector_by_model.csv", index=False, encoding="utf-8-sig")

    summary = (
        model_week.groupby("model")
        .agg(
            weeks=("signal_date", "nunique"),
            total_excess=("total_excess", "mean"),
            alloc_excess=("alloc_excess", "mean"),
            selection=("selection", "mean"),
            sector_hit=("sector_hit", "mean"),
            top_industry_rank=("top_industry_rank", "mean"),
        )
        .reset_index()
        .sort_values("total_excess", ascending=False)
    )
    summary.to_csv(OUT_DIR / "weekly_sector_summary_by_model.csv", index=False, encoding="utf-8-sig")
    print("\n=== 每模型：板块配置 vs 行业内选股（周五信号，下周持有）===")
    print(
        summary.to_string(
            index=False,
            float_format=lambda x: f"{x:+.4f}" if abs(x) < 10 else f"{x:.1f}",
        )
    )


if __name__ == "__main__":
    main()
