#!/usr/bin/env python3
"""新闻特征横截面评估（P1）。

读 ``6_ml_datasets/news_factors`` + QuantDB 日线，计算：

- 逐日截面 RankIC（可选行业中性化）→ 均值 / t / 胜率 / 分年；
- 十分位多空（扣 0.2% 双边成本前的毛值 + 扣费近似）；
- 事件特征（risk/opp）的高分位事件研究。

**只做研究评估，不改模型/交易**。样本 <20 个交易日时明确提示“样本不足”，
不把几天的 IC 当结论。

用法（容器内）::

    python backend/scripts/news_feature_eval.py --market CN \
        --start 2026-12-01 --end 2026-12-04 --out /data/news_eval/feat
    python backend/scripts/news_feature_eval.py --market CN \
        --start 2025-07-01 --end 2026-11-30 --horizons 1,5,20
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

from backend.services.engine.factor_research import analysis, data as frdata  # noqa: E402
from backend.shared.feature_source import resolve_market_root, validate_market  # noqa: E402
from backend.shared.news_features import ALL_FEATURE_COLUMNS  # noqa: E402

logger = logging.getLogger("news_feature_eval")

COST_ROUND_TRIP = 0.002
MIN_CROSS_SECTION = 30
MIN_DATES = 20
#: 正交化基准（l1_factors 里的价量/换手，避免新闻特征只是换皮）
BASELINE_FACTORS: tuple[str, ...] = (
    "mom_ret_5d",
    "mom_ret_20d",
    "vol_std_20",
    "turn_20",
)


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    return datetime.strptime(str(value).replace("-", ""), "%Y%m%d").date()


def load_feature_panel(market: str, start: date, end: date) -> pd.DataFrame:
    root = resolve_market_root(market) / "6_ml_datasets" / "news_factors"
    frames: list[pd.DataFrame] = []
    for f in sorted(root.glob("dt=*/data.parquet")):
        dt_text = f.parent.name.split("=", 1)[-1]
        try:
            dt = datetime.strptime(dt_text, "%Y%m%d").date()
        except ValueError:
            continue
        if not (start <= dt <= end):
            continue
        df = pd.read_parquet(f)
        df["trade_date"] = pd.Timestamp(dt)
        frames.append(df)
    if not frames:
        raise FileNotFoundError(
            f"{market} news_factors 在 {start}~{end} 无分区: {root}"
        )
    return pd.concat(frames, ignore_index=True)


def load_baseline_panel(
    market: str, start: date, end: date
) -> dict[str, pd.DataFrame]:
    """读 l1_factors 的价量基准 → {factor: 宽表(交易日 × symbol)}。"""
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
            import pyarrow.parquet as pq

            names = set(pq.ParquetFile(f).schema_arrow.names)
            use = [c for c in ("symbol", *BASELINE_FACTORS) if c in names]
            if "symbol" not in use:
                continue
            df = pd.read_parquet(f, columns=use)
        except Exception:  # noqa: BLE001 - 坏分区跳过
            continue
        df["trade_date"] = pd.Timestamp(dt)
        frames.append(df)
    if not frames:
        return {}
    long = pd.concat(frames, ignore_index=True)
    out: dict[str, pd.DataFrame] = {}
    for factor in BASELINE_FACTORS:
        if factor not in long.columns:
            continue
        out[factor] = long.pivot(
            index="trade_date", columns="symbol", values=factor
        )
    return out


def _orthogonalize(
    score: pd.DataFrame, baselines: dict[str, pd.DataFrame]
) -> pd.DataFrame:
    """逐日截面：score 对基准因子回归，返回残差宽表（可解释的增量部分）。"""
    if not baselines:
        return score
    out = pd.DataFrame(index=score.index, columns=score.columns, dtype=float)
    for day in score.index:
        y = score.loc[day]
        xs = []
        for df in baselines.values():
            if day in df.index:
                xs.append(df.loc[day].reindex(score.columns))
        if not xs or len(xs) < 1:
            continue
        X = pd.concat(xs, axis=1)
        valid = y.notna() & X.notna().any(axis=1)
        if valid.sum() < MIN_CROSS_SECTION:
            continue
        Xv = X.loc[valid].apply(lambda col: col.fillna(col.median()), axis=0)
        Xv = Xv.fillna(0.0)
        mat = np.column_stack([np.ones(len(Xv)), Xv.to_numpy(dtype=float)])
        idx = y.loc[valid].index
        coef, *_ = np.linalg.lstsq(mat, y.loc[idx].to_numpy(dtype=float), rcond=None)
        resid = y.loc[idx].to_numpy(dtype=float) - mat @ coef
        out.loc[day, idx] = resid
    return out


def _forward_returns(
    market: str, start: date, end: date, horizons: list[int]
) -> dict[int, pd.DataFrame]:
    buffer_end = end + timedelta(days=max(horizons) * 2 + 20)
    close = frdata.load_daily_panel(
        start.strftime("%Y%m%d"),
        buffer_end.strftime("%Y%m%d"),
        fields=("close",),
        market=market,
    )["close"]
    return {h: close.shift(-h) / close - 1.0 for h in horizons}


def _industry_neutralize(fwd: pd.DataFrame, market: str) -> pd.DataFrame:
    try:
        sector = frdata.load_sector_map(market)
    except Exception as exc:  # noqa: BLE001
        logger.warning("行业映射读取失败，跳过中性化: %s", exc)
        return fwd
    if sector is None or sector.empty or "symbol" not in sector.columns:
        return fwd
    col = "industry" if "industry" in sector.columns else "sector"
    mapping = sector.drop_duplicates("symbol").set_index("symbol")[col]
    ind = mapping.reindex(fwd.columns)
    out = fwd.copy()
    for industry, cols in ind.groupby(ind, dropna=False).groups.items():
        if pd.isna(industry) or not len(cols):
            continue
        block = fwd.loc[:, list(cols)]
        out.loc[:, list(cols)] = block.sub(block.mean(axis=1), axis=0)
    return out


def _ic_stats(score: pd.DataFrame, fwd: pd.DataFrame) -> dict[str, Any]:
    ic = analysis.ic_series(score, fwd).dropna()
    if ic.empty:
        return {"n_dates": 0}
    mean = float(ic.mean())
    std = float(ic.std(ddof=1)) if len(ic) > 1 else 0.0
    t = mean / (std / np.sqrt(len(ic))) if std > 0 else None
    by_year = {
        str(year): round(float(group.mean()), 6)
        for year, group in ic.groupby(ic.index.year)
    }
    return {
        "n_dates": int(len(ic)),
        "mean_ic": round(mean, 6),
        "std_ic": round(std, 6),
        "t_stat": round(float(t), 3) if t is not None else None,
        "positive_ratio": round(float((ic > 0).mean()), 4),
        "by_year": by_year,
    }


def _decile_long_short(score: pd.DataFrame, fwd: pd.DataFrame) -> dict[str, Any]:
    spreads: list[float] = []
    for day in score.index.intersection(fwd.index):
        s = score.loc[day].dropna()
        if len(s) < MIN_CROSS_SECTION:
            continue
        f = fwd.loc[day].reindex(s.index).dropna()
        s = s.reindex(f.index)
        if len(f) < MIN_CROSS_SECTION:
            continue
        try:
            q = pd.qcut(s.rank(method="first"), 10, labels=False, duplicates="drop")
        except ValueError:
            continue
        top = f[q == q.max()].mean()
        bottom = f[q == q.min()].mean()
        if pd.notna(top) and pd.notna(bottom):
            spreads.append(float(top - bottom))
    if not spreads:
        return {"n_dates": 0}
    gross = float(np.mean(spreads))
    return {
        "n_dates": len(spreads),
        "gross_spread": round(gross, 6),
        "net_spread": round(gross - COST_ROUND_TRIP, 6),
        "win_ratio": round(float((np.asarray(spreads) > 0).mean()), 4),
    }


def _event_study(
    panel: pd.DataFrame, fwd: pd.DataFrame, feature: str
) -> dict[str, Any]:
    """事件特征高分位（>=80%）vs 其余的前向收益差。"""
    if feature not in panel.columns:
        return {"n_dates": 0}
    high: list[float] = []
    low: list[float] = []
    for day, group in panel.groupby("trade_date"):
        if day not in fwd.index:
            continue
        values = group.set_index("symbol")[feature].dropna()
        if len(values) < MIN_CROSS_SECTION:
            continue
        f = fwd.loc[day].reindex(values.index).dropna()
        values = values.reindex(f.index)
        if len(f) < MIN_CROSS_SECTION:
            continue
        cutoff = values.quantile(0.8)
        high.extend(f[values >= cutoff].tolist())
        low.extend(f[values < cutoff].tolist())
    if not high or not low:
        return {"n_dates": 0}
    return {
        "n_high": len(high),
        "n_low": len(low),
        "high_mean": round(float(np.mean(high)), 6),
        "low_mean": round(float(np.mean(low)), 6),
        "spread": round(float(np.mean(high) - np.mean(low)), 6),
    }


def evaluate(
    market: str,
    *,
    start: date,
    end: date,
    horizons: list[int],
    features: list[str],
    industry_neutral: bool,
    orthogonalize: bool = True,
) -> dict[str, Any]:
    panel = load_feature_panel(market, start, end)
    fwd_all = _forward_returns(market, start, end, horizons)
    baselines = load_baseline_panel(market, start, end) if orthogonalize else {}
    results: dict[str, Any] = {
        "market": market,
        "start": str(start),
        "end": str(end),
        "n_rows": int(len(panel)),
        "n_dates": int(panel["trade_date"].nunique()),
        "n_symbols": int(panel["symbol"].nunique()),
        "features": {},
    }
    for horizon in horizons:
        fwd = fwd_all[horizon]
        if industry_neutral:
            fwd = _industry_neutralize(fwd, market)
        fwd = fwd.reindex(panel["trade_date"].unique())
        for feature in features:
            if feature not in panel.columns:
                continue
            score = panel.pivot(
                index="trade_date", columns="symbol", values=feature
            ).reindex(columns=fwd.columns)
            item = {
                "ic": _ic_stats(score, fwd),
                "decile": _decile_long_short(score, fwd),
            }
            if baselines:
                resid = _orthogonalize(score, baselines)
                item["orth_ic"] = _ic_stats(resid, fwd)
                item["orth_decile"] = _decile_long_short(resid, fwd)
            if feature in {"risk_t1", "opp_t1", "risk_t5", "opp_t5"}:
                item["event_study"] = _event_study(panel, fwd, feature)
            results["features"].setdefault(feature, {})[f"T+{horizon}"] = item
    return results


def _md(report: dict[str, Any]) -> str:
    lines = [
        f"# 新闻特征评估 · {report['market']}",
        "",
        f"- 窗口：{report['start']} ~ {report['end']}",
        f"- 行数：{report['n_rows']:,} · 交易日 {report['n_dates']} · 标的 {report['n_symbols']}",
    ]
    if report["n_dates"] < MIN_DATES:
        lines.append(
            f"- ⚠️ 样本不足（{report['n_dates']} < {MIN_DATES} 个交易日）：只验证管道，"
            "不作为 IC 结论"
        )
    lines += [
        "",
        "| 特征 | 周期 | 交易日 | mean IC | t | 正交 IC | 正交 t | 多空(净) | 正交多空(净) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for feature, by_h in report["features"].items():
        for horizon, item in by_h.items():
            ic = item["ic"]
            orth = item.get("orth_ic") or {}
            dec = item["decile"]
            orth_dec = item.get("orth_decile") or {}
            lines.append(
                f"| {feature} | {horizon} | {ic.get('n_dates', 0)} | "
                f"{ic.get('mean_ic', '-')} | {ic.get('t_stat', '-')} | "
                f"{orth.get('mean_ic', '-')} | {orth.get('t_stat', '-')} | "
                f"{dec.get('net_spread', '-')} | {orth_dec.get('net_spread', '-')} |"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="新闻特征横截面评估")
    parser.add_argument("--market", default="CN")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--horizons", default="1,5,20")
    parser.add_argument("--features", default="", help="逗号分隔；默认全部")
    parser.add_argument("--no-industry-neutral", action="store_true")
    parser.add_argument(
        "--no-orthogonalize", action="store_true", help="不跑价量基准正交化"
    )
    parser.add_argument("--out", default="data/news_eval/features")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    mk = validate_market(args.market)
    start, end = _parse_day(args.start), _parse_day(args.end)
    if start is None or end is None:
        raise SystemExit("--start/--end 必填，格式 YYYYMMDD 或 YYYY-MM-DD")
    horizons = [int(x) for x in str(args.horizons).split(",") if x.strip()]
    features = [x.strip() for x in str(args.features).split(",") if x.strip()] or list(
        ALL_FEATURE_COLUMNS
    )
    report = evaluate(
        mk,
        start=start,
        end=end,
        horizons=horizons,
        features=features,
        industry_neutral=not args.no_industry_neutral,
        orthogonalize=not args.no_orthogonalize,
    )
    out = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    md = _md(report)
    (out / "report.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"\n→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
