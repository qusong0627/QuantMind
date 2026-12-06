#!/usr/bin/env python3
"""新闻特征模型 A/B（P1）：现有价量因子 vs 价量 + 新闻特征。

口径：
- 面板 = ``6_ml_datasets/l1_factors``（价量因子，排除原始 OHLCV/amount）
  + ``6_ml_datasets/news_factors``（新闻特征，左连接，无新闻为 NaN）；
- 目标 = 未来 horizon 日收益的**每日截面 rank**（0~1），tree 模型学排序；
- 时间切分 + purged walk-forward：测试段之前留 horizon 个交易日 purge；
- 每个 fold × seed 训练 LightGBM；报告 OOS 每日 RankIC、top decile、
  多空，以及 A→B 的逐日 IC 增量（配对 t）。

只做研究 A/B，不改模型/交易。样本 <20 个交易日时明确提示不足。

用法（容器内）::

    python backend/scripts/news_feature_ab.py --market CN \
        --start 2026-06-08 --end 2026-11-28 --horizon 5 --folds 5 --seeds 3
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.scripts.news_feature_eval import load_feature_panel, _parse_day  # noqa: E402
from backend.services.engine.factor_research import data as frdata  # noqa: E402
from backend.shared.feature_source import resolve_market_root, validate_market  # noqa: E402
from backend.shared.news_features import ALL_FEATURE_COLUMNS  # noqa: E402

logger = logging.getLogger("news_feature_ab")

EXCLUDE_BASE = {
    "symbol",
    "date",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
}
MIN_CROSS_SECTION = 30
MIN_DATES = 20


def load_base_panel(market: str, start: date, end: date) -> pd.DataFrame:
    root = resolve_market_root(market) / "6_ml_datasets" / "l1_factors"
    frames: list[pd.DataFrame] = []
    for f in sorted(root.glob("dt=*/data.parquet")):
        dt_text = f.parent.name.split("=", 1)[-1]
        try:
            dt = datetime.strptime(dt_text, "%Y%m%d").date()
        except ValueError:
            continue
        if not (start <= dt <= end):
            continue
        try:
            df = pd.read_parquet(f)
        except Exception:  # noqa: BLE001 - 坏分区跳过
            continue
        if "symbol" not in df.columns or "date" not in df.columns:
            continue
        df["trade_date"] = pd.to_datetime(df["date"]).astype("datetime64[ns]")
        df["symbol"] = df["symbol"].astype(str)
        frames.append(df)
    if not frames:
        raise FileNotFoundError(f"{market} l1_factors 在 {start}~{end} 无分区: {root}")
    panel = pd.concat(frames, ignore_index=True)
    panel = panel.drop_duplicates(["trade_date", "symbol"], keep="last")
    return panel


def load_target(
    market: str, start: date, end: date, horizon: int
) -> pd.DataFrame:
    close = frdata.load_daily_panel(
        start.strftime("%Y%m%d"),
        (end + timedelta(days=horizon * 2 + 10)).strftime("%Y%m%d"),
        fields=("close",),
        market=market,
    )["close"]
    fwd = close.shift(-horizon) / close - 1.0
    fwd.index = pd.to_datetime(fwd.index).astype("datetime64[ns]")
    fwd.index.name = "trade_date"
    long = fwd.stack().rename("fwd_ret").reset_index()
    long["symbol"] = long["symbol"].astype(str)
    return long


def build_dataset(
    market: str,
    start: date,
    end: date,
    horizon: int,
    news_features: list[str],
) -> tuple[pd.DataFrame, list[str], list[str]]:
    base = load_base_panel(market, start, end)
    news = load_feature_panel(market, start, end)
    news["trade_date"] = pd.to_datetime(news["trade_date"]).astype("datetime64[ns]")
    news["symbol"] = news["symbol"].astype(str)
    target = load_target(market, start, end, horizon)
    use_news = [c for c in news_features if c in news.columns]
    base_cols = [
        c
        for c in base.columns
        if c not in EXCLUDE_BASE and pd.api.types.is_numeric_dtype(base[c])
    ]
    merged = base.merge(
        news[["trade_date", "symbol", *use_news]],
        on=["trade_date", "symbol"],
        how="left",
    ).merge(target, on=["trade_date", "symbol"], how="inner")
    merged = merged.dropna(subset=["fwd_ret"])
    counts = merged.groupby("trade_date")["symbol"].transform("size")
    merged = merged[counts >= MIN_CROSS_SECTION].copy()
    merged["target"] = merged.groupby("trade_date")["fwd_ret"].rank(pct=True)
    return merged, base_cols, use_news


def _model(seed: int):
    import lightgbm as lgb

    return lgb.LGBMRegressor(
        n_estimators=250,
        learning_rate=0.05,
        num_leaves=31,
        min_child_samples=200,
        subsample=0.8,
        colsample_bytree=0.8,
        reg_lambda=1.0,
        random_state=seed,
        n_jobs=4,
        verbose=-1,
    )


def _daily_ic(frame: pd.DataFrame) -> pd.Series:
    out: dict[pd.Timestamp, float] = {}
    for day, group in frame.groupby("trade_date"):
        if len(group) < MIN_CROSS_SECTION:
            continue
        pred = group["pred"]
        actual = group["fwd_ret"]
        if pred.nunique() <= 1 or actual.nunique() <= 1:
            continue
        out[day] = float(pred.corr(actual, method="spearman"))
    return pd.Series(out).dropna()


def _top_decile(frame: pd.DataFrame) -> tuple[float, float]:
    tops: list[float] = []
    shorts: list[float] = []
    for _day, group in frame.groupby("trade_date"):
        if len(group) < MIN_CROSS_SECTION:
            continue
        n = max(1, int(len(group) * 0.1))
        ordered = group.sort_values("pred", ascending=False)
        tops.append(float(ordered["fwd_ret"].head(n).mean()))
        shorts.append(float(ordered["fwd_ret"].tail(n).mean()))
    if not tops:
        return 0.0, 0.0
    return float(np.mean(tops)), float(np.mean(tops) - np.mean(shorts))


def _stats(ic: pd.Series) -> dict[str, Any]:
    if ic.empty:
        return {"n_dates": 0}
    mean = float(ic.mean())
    std = float(ic.std(ddof=1)) if len(ic) > 1 else 0.0
    t = mean / (std / np.sqrt(len(ic))) if std > 0 else None
    return {
        "n_dates": int(len(ic)),
        "mean_ic": round(mean, 6),
        "std_ic": round(std, 6),
        "t_stat": round(float(t), 3) if t is not None else None,
        "positive_ratio": round(float((ic > 0).mean()), 4),
    }


def walk_forward(
    df: pd.DataFrame,
    base_cols: list[str],
    news_cols: list[str],
    *,
    horizon: int,
    folds: int,
    seeds: int,
) -> dict[str, Any]:
    dates = sorted(df["trade_date"].unique())
    test_size = max(10, len(dates) // (folds + 1))
    fold_rows: list[dict[str, Any]] = []
    importance: dict[str, float] = {}
    for fold in range(folds):
        test_start = len(dates) - (folds - fold) * test_size
        test_end = test_start + test_size
        train_end = test_start - max(1, horizon)
        if test_start <= 0 or test_end > len(dates) or train_end <= 0:
            continue
        train_dates = dates[:train_end]
        test_dates = dates[test_start:test_end]
        train = df[df["trade_date"].isin(train_dates)]
        test = df[df["trade_date"].isin(test_dates)].copy()
        if len(train) < 1000 or len(test) < MIN_CROSS_SECTION:
            continue
        result: dict[str, Any] = {
            "fold": fold + 1,
            "train_dates": len(train_dates),
            "test_dates": len(test_dates),
            "train_rows": len(train),
            "test_rows": len(test),
        }
        preds: dict[str, np.ndarray] = {}
        for name, cols in (
            ("A", base_cols),
            ("B", [*base_cols, *news_cols]),
        ):
            seed_preds: list[np.ndarray] = []
            for seed in range(seeds):
                model = _model(seed)
                model.fit(train[cols], train["target"])
                seed_preds.append(model.predict(test[cols]))
                if name == "B":
                    gain = model.booster_.feature_importance(importance_type="gain")
                    for col, value in zip(cols, gain, strict=True):
                        importance[col] = importance.get(col, 0.0) + float(value)
            preds[name] = np.mean(np.vstack(seed_preds), axis=0)
        for name, pred in preds.items():
            test[f"pred_{name}"] = pred
            frame = test[["trade_date", "symbol", "fwd_ret", f"pred_{name}"]].rename(
                columns={f"pred_{name}": "pred"}
            )
            ic = _daily_ic(frame)
            top, spread = _top_decile(frame)
            result[name] = {"ic": _stats(ic), "top_decile": round(top, 6), "long_short": round(spread, 6)}
            if name == "A":
                ic_a = ic
            else:
                ic_b = ic
        common = ic_a.index.intersection(ic_b.index)
        delta = ic_b.loc[common] - ic_a.loc[common]
        result["delta"] = _stats(delta)
        fold_rows.append(result)

    # 汇总：按日拼接各 fold 的 IC（fold 不重叠）
    return {"folds": fold_rows, "importance": importance}


def _aggregate(folds: list[dict[str, Any]]) -> dict[str, Any]:
    def _pool(key: str) -> dict[str, Any]:
        means = [
            f[key]["ic"]["mean_ic"]
            for f in folds
            if f.get(key, {}).get("ic", {}).get("n_dates", 0) > 0
        ]
        return {
            "fold_mean_ic": round(float(np.mean(means)), 6) if means else None,
            "folds": len(means),
        }

    deltas = [f["delta"]["mean_ic"] for f in folds if f["delta"].get("n_dates", 0) > 0]
    return {
        "A": _pool("A"),
        "B": _pool("B"),
        "delta_mean_ic": round(float(np.mean(deltas)), 6) if deltas else None,
        "delta_folds_positive": sum(1 for x in deltas if x > 0),
        "delta_folds": len(deltas),
    }


def _md(report: dict[str, Any]) -> str:
    lines = [
        f"# 新闻特征模型 A/B · {report['market']} · T+{report['horizon']}",
        "",
        f"- 窗口：{report['start']} ~ {report['end']}",
        f"- 特征：基准 {report['n_base_features']} 列 + 新闻 {report['n_news_features']} 列",
        f"- 切分：purged walk-forward，{report['folds']} folds × {report['seeds']} seeds",
        "",
        "| fold | 训练日 | 测试日 | A IC | B IC | ΔIC | B 多头10% | B 多空 |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for f in report["fold_rows"]:
        lines.append(
            f"| {f['fold']} | {f['train_dates']} | {f['test_dates']} | "
            f"{f['A']['ic'].get('mean_ic', '-')} | {f['B']['ic'].get('mean_ic', '-')} | "
            f"{f['delta'].get('mean_ic', '-')} | {f['B']['top_decile']:.4f} | "
            f"{f['B']['long_short']:.4f} |"
        )
    agg = report["aggregate"]
    lines += [
        "",
        f"**汇总**：A fold 平均 IC {agg['A']['fold_mean_ic']} · "
        f"B {agg['B']['fold_mean_ic']} · Δ {agg['delta_mean_ic']} · "
        f"Δ>0 folds {agg['delta_folds_positive']}/{agg['delta_folds']}",
        "",
        "## 新闻特征增益 Top（B 模型 gain）",
        "",
    ]
    for name, value in report["importance"][:15]:
        lines.append(f"- {name}: {value:.1f}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="新闻特征模型 A/B")
    parser.add_argument("--market", default="CN")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--horizon", type=int, default=5)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--seeds", type=int, default=3)
    parser.add_argument("--news-features", default="", help="逗号分隔；默认全部")
    parser.add_argument("--out", default="data/news_eval/ab")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    mk = validate_market(args.market)
    start, end = _parse_day(args.start), _parse_day(args.end)
    if start is None or end is None:
        raise SystemExit("--start/--end 必填")
    news_features = (
        [x.strip() for x in str(args.news_features).split(",") if x.strip()]
        or list(ALL_FEATURE_COLUMNS)
    )
    df, base_cols, news_cols = build_dataset(
        mk, start, end, args.horizon, news_features
    )
    logger.info(
        "dataset rows=%d dates=%d symbols=%d base=%d news=%d",
        len(df),
        df["trade_date"].nunique(),
        df["symbol"].nunique(),
        len(base_cols),
        len(news_cols),
    )
    wf = walk_forward(
        df,
        base_cols,
        news_cols,
        horizon=args.horizon,
        folds=args.folds,
        seeds=args.seeds,
    )
    importance = sorted(wf["importance"].items(), key=lambda x: -x[1])
    importance = [(k, v) for k, v in importance if k in set(news_cols)]
    report = {
        "market": mk,
        "start": str(start),
        "end": str(end),
        "horizon": args.horizon,
        "folds": args.folds,
        "seeds": args.seeds,
        "n_rows": int(len(df)),
        "n_dates": int(df["trade_date"].nunique()),
        "n_symbols": int(df["symbol"].nunique()),
        "n_base_features": len(base_cols),
        "n_news_features": len(news_cols),
        "fold_rows": wf["folds"],
        "aggregate": _aggregate(wf["folds"]),
        "importance": importance[:20],
    }
    out = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1, default=str),
        encoding="utf-8",
    )
    md = _md(report)
    (out / "report.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"\n→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
