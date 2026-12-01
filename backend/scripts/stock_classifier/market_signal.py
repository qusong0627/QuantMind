"""日频模型分数 → 市场信号：清洗 + 对大盘的预测力检验。

做法：
1. 用 CAT T+2 模型给每天全市场打分（14:50 特征）；
2. 聚合成日频市场信号：均值/中位/正分占比/Top50 均值/两端价差/离散度；
3. 清洗：截面去极值 → 滚动 z-score（PIT，20/60 日）→ 可选 3 日均线；
4. 检验对**次日/两日后大盘**（沪深300 与全市场等权）的预测力：相关系数、AUC、t 值。

用法（容器内）：
  cd /app && python3 -m backend.scripts.stock_classifier.market_signal
"""

from __future__ import annotations

import json
import pickle
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from scipy import stats

QUANTDB = Path("/data/quantdb")
OUT = Path("/data/stock_classifier/preclose")
MODEL = Path("/data/stock_classifier/models/catboost_h2_l1.pkl")
INDEX_PATH = QUANTDB / "5_technical_derived" / "market_breadth" / "index_ohlc.parquet"


def _auc(y: np.ndarray, x: np.ndarray) -> float:
    from backend.scripts.stock_classifier.panel import rankdata_nan

    ok = np.isfinite(y) & np.isfinite(x)
    y, x = y[ok], x[ok]
    if len(y) < 20 or len(np.unique(y)) < 2:
        return float("nan")
    r = rankdata_nan(x)
    pos = y == 1
    n1, n0 = int(pos.sum()), int((~pos).sum())
    if n1 == 0 or n0 == 0:
        return float("nan")
    return float((r[pos].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def _zscore(s: pd.Series, window: int) -> pd.Series:
    mean = s.rolling(window, min_periods=max(window // 2, 5)).mean()
    std = s.rolling(window, min_periods=max(window // 2, 5)).std(ddof=0)
    return (s - mean) / std.replace(0.0, np.nan)


def main() -> None:
    with MODEL.open("rb") as fh:
        model = pickle.load(fh)
    feats = model["features"]
    booster, mu = model["booster"], model["mu"]

    features = pd.read_parquet(OUT / "features_1450.parquet")
    features["date"] = pd.to_datetime(features["date"])
    X = features[feats].to_numpy("float32")
    proba = booster.predict_proba(X) if hasattr(booster, "predict_proba") else booster.predict(X)
    features["score"] = proba @ mu
    features = features[~features["limit_up"].astype(bool)]

    daily = []
    for date, g in features.groupby("date"):
        s = g["score"].to_numpy(float)
        s = s[np.isfinite(s)]
        if len(s) < 200:
            continue
        lo, hi = np.quantile(s, [0.01, 0.99])
        s = np.clip(s, lo, hi)  # 截面 1%/99% 缩尾（清洗）
        q = np.quantile(s, [0.1, 0.5, 0.9])
        daily.append(
            {
                "date": date,
                "score_mean": float(s.mean()),
                "score_median": float(q[1]),
                "score_pos_share": float((s > 0).mean()),
                "score_top50": float(np.sort(s)[-50:].mean()),
                "score_bot50": float(np.sort(s)[:50].mean()),
                "score_spread": float(np.sort(s)[-50:].mean() - np.sort(s)[:50].mean()),
                "score_std": float(s.std()),
                "n": int(len(s)),
                "univ_ret_next": float(g["ret_next"].mean()),
            }
        )
    df = pd.DataFrame(daily).sort_values("date").reset_index(drop=True)

    # 大盘（沪深300）
    idx = pq.read_table(INDEX_PATH).to_pandas()
    idx["date"] = pd.to_datetime(idx["date"])
    hs300 = idx[idx["symbol"] == "000300.SH"].set_index("date")["close"].sort_index()
    hs = pd.DataFrame({"date": hs300.index, "close": hs300.values})
    hs["hs_ret_next"] = hs["close"].shift(-1) / hs["close"] - 1
    hs["hs_ret_2"] = hs["close"].shift(-2) / hs["close"] - 1
    df = df.merge(hs[["date", "hs_ret_next", "hs_ret_2"]], on="date", how="left")
    df["univ_ret_2"] = (
        (1 + df["univ_ret_next"]).shift(-1) * (1 + df["univ_ret_next"]) - 1
    )

    signals = [
        "score_mean",
        "score_median",
        "score_pos_share",
        "score_top50",
        "score_bot50",
        "score_spread",
        "score_std",
    ]
    cleaned: dict[str, pd.Series] = {}
    for sig in signals:
        base = df[sig]
        cleaned[f"{sig}"] = base
        cleaned[f"{sig}_d1"] = base.diff()
        cleaned[f"{sig}_z20"] = _zscore(base, 20)
        cleaned[f"{sig}_z60"] = _zscore(base, 60)
        cleaned[f"{sig}_z20_ma3"] = _zscore(base, 20).rolling(3).mean()

    rows = []
    for name, series in cleaned.items():
        for target in ("hs_ret_next", "hs_ret_2", "univ_ret_next", "univ_ret_2"):
            y = df[target].to_numpy(float)
            x = series.to_numpy(float)
            ok = np.isfinite(y) & np.isfinite(x)
            if ok.sum() < 30:
                continue
            corr = float(np.corrcoef(x[ok], y[ok])[0, 1])
            t = corr * np.sqrt((ok.sum() - 2) / max(1 - corr**2, 1e-9))
            rows.append(
                {
                    "signal": name,
                    "target": target,
                    "n": int(ok.sum()),
                    "corr": round(corr, 4),
                    "t": round(float(t), 2),
                    "auc": round(_auc((y[ok] > 0).astype(float), x[ok]), 4),
                }
            )
    res = pd.DataFrame(rows).sort_values("t", key=lambda s: -s.abs())
    res.to_csv(OUT / "market_signal.csv", index=False)
    df.to_csv(OUT / "daily_scores.csv", index=False)

    print(f"日频样本 {len(df)} 天（{df.date.min().date()} ~ {df.date.max().date()}）\n")
    print("日频信号描述：")
    print(df[signals].describe().T[["mean", "std", "min", "max"]].round(5).to_string())
    print("\n预测力（按 |t| 排序前 20）：")
    print(res.head(20).to_string(index=False))
    print(f"\n写出：{OUT / 'market_signal.csv'} / {OUT / 'daily_scores.csv'}")
    (OUT / "market_signal_summary.json").write_text(
        json.dumps(
            {
                "n_days": int(len(df)),
                "date_min": str(df.date.min().date()),
                "date_max": str(df.date.max().date()),
                "top": res.head(30).to_dict(orient="records"),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
