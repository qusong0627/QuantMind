"""Top10 尾盘买入 + 次日止盈/止损 + 可选对冲 的回测。

口径：
- 信号：14:50 特征 → CAT T+2 模型评分，取 Top N（剔除当日涨停）；
- 买入：T 日收盘价；卖出：T+1 日内触及止盈/止损价则按该价成交，否则 T+1 收盘卖出；
  同一天先触止损后触止盈时按**止损先成交**（保守）；
- 成本：股票往返 20bp；对冲腿 2bp/日；
- 对冲：做空「全市场等权收益」（代理 IM/IC 股指期货）。

用法（容器内）：
  cd /app && python3 -m backend.scripts.stock_classifier.tp_backtest
"""

from __future__ import annotations

import json
import pickle
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

QUANTDB = Path("/data/quantdb")
OUT = Path("/data/stock_classifier/preclose")
MODEL = Path("/data/stock_classifier/models/catboost_h2_l1.pkl")
COST_STOCK = 0.0020
COST_HEDGE = 0.0002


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

    calendar = sorted(
        p.name.split("=")[1]
        for p in (QUANTDB / "1_kline_data" / "daily_unadjusted").glob("dt=*")
    )
    index = {d: i for i, d in enumerate(calendar)}
    cache: dict[str, pd.DataFrame] = {}

    def day_frame(day: str) -> pd.DataFrame:
        if day not in cache:
            frame = pq.read_table(
                QUANTDB / "1_kline_data" / "daily_unadjusted" / f"dt={day}" / "data.parquet",
                columns=["symbol", "close", "high", "low"],
            ).to_pandas()
            cache[day] = frame.set_index("symbol").astype(float)
        return cache[day]

    dates = sorted(pd.to_datetime(features["date"].unique()))
    days = []
    for d in dates:
        ds = d.strftime("%Y%m%d")
        i = index.get(ds)
        if i is None or i + 1 >= len(calendar):
            continue
        g = features[features["date"] == d]
        if len(g) < 100:
            continue
        top = g.nlargest(10, "score")["symbol"].to_numpy()
        days.append((ds, calendar[i + 1], top, g["symbol"].to_numpy()))

    def trade_return(sym: np.ndarray, d0: pd.DataFrame, d1: pd.DataFrame, tp, sl) -> np.ndarray:
        c0 = d0["close"].reindex(sym).to_numpy(float)
        h = d1["high"].reindex(sym).to_numpy(float)
        low = d1["low"].reindex(sym).to_numpy(float)
        c = d1["close"].reindex(sym).to_numpy(float)
        ok = np.isfinite(c0) & np.isfinite(h) & np.isfinite(low) & np.isfinite(c)
        c0, h, low, c = c0[ok], h[ok], low[ok], c[ok]
        out = c / c0 - 1.0
        if tp is not None:
            hit = h >= c0 * (1 + tp)
            out = np.where(hit, tp, out)
        if sl is not None:
            hit = low <= c0 * (1 - sl)
            out = np.where(hit, -sl, out)
        return out

    rows = []
    configs = list(product((None, 0.01, 0.02, 0.03, 0.05), (None, 0.03), (0.0, 0.5, 1.0, 1.2)))
    for tp, sl, hedge in configs:
        daily = []
        trades = []
        for ds, dn, top, univ in days:
            d0, d1 = day_frame(ds), day_frame(dn)
            r = trade_return(top, d0, d1, tp, sl)
            ru = trade_return(univ, d0, d1, None, None)
            if len(r) == 0:
                continue
            gross = float(r.mean())
            net = gross - COST_STOCK
            ex = net - hedge * float(np.nanmean(ru)) - (COST_HEDGE if hedge > 0 else 0.0)
            daily.append(ex)
            trades.append(r)
        if not daily:
            continue
        arr = np.array(daily)
        eq = np.cumprod(1 + arr)
        peak = np.maximum.accumulate(eq)
        pt = np.concatenate(trades)
        rows.append(
            {
                "tp": "—" if tp is None else f"+{tp:.0%}",
                "sl": "—" if sl is None else f"-{sl:.0%}",
                "hedge": hedge,
                "n_days": len(arr),
                "ret_day_bp": round(float(arr.mean() * 1e4), 1),
                "annual": round(float(arr.mean() * 252), 3),
                "total": round(float(eq[-1] - 1), 4),
                "maxdd": round(float(np.min(eq / peak - 1)), 4),
                "sharpe": round(float(arr.mean() / arr.std() * np.sqrt(252)), 2)
                if arr.std() > 0
                else None,
                "win_day": round(float((arr > 0).mean()), 3),
                "trade_mean_pct": round(float(pt.mean() * 100), 3),
                "trade_loss_share": round(float((pt < 0).mean()), 3),
                "trade_p5_pct": round(float(np.percentile(pt, 5) * 100), 2),
            }
        )

    df = pd.DataFrame(rows).sort_values(["hedge", "tp", "sl"])
    df.to_csv(OUT / "tp_backtest.csv", index=False)
    (OUT / "tp_backtest.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    pd.set_option("display.width", 200)
    print(df.to_string(index=False))
    print(f"\n写出：{OUT / 'tp_backtest.csv'}")


if __name__ == "__main__":
    main()
