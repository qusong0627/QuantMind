"""评估任意周期的 14:50 模型：IC、尾部跌幅分布、剔除效果。

用法（容器内）：
  cd /app && python3 -m backend.scripts.stock_classifier.eval_horizon \
      --model /data/stock_classifier/models/lgb_h2_l1.pkl --horizon 2
"""

from __future__ import annotations

import argparse
import json
import pickle
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

QUANTDB = Path("/data/quantdb")
OUT = Path("/data/stock_classifier/preclose")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--horizon", type=int, required=True)
    parser.add_argument("--tails", default="0.1,0.2")
    parser.add_argument("--tag", default="")
    args = parser.parse_args()
    tails = [float(x) for x in args.tails.split(",") if x.strip()]

    with Path(args.model).open("rb") as fh:
        model = pickle.load(fh)
    feats, booster, mu = model["features"], model["booster"], model["mu"]

    features = pd.read_parquet(OUT / "features_1450.parquet")
    features["date"] = pd.to_datetime(features["date"])
    missing = [c for c in feats if c not in features.columns]
    if missing:
        raise SystemExit(f"缺特征 {missing}")
    X = features[feats].to_numpy("float32")
    proba = booster.predict_proba(X) if hasattr(booster, "predict_proba") else booster.predict(X)
    features["score"] = proba @ mu
    features = features[~features["limit_up"].astype(bool)]
    dates = sorted(pd.to_datetime(features["date"].unique()))

    calendar = sorted(
        p.name.split("=")[1]
        for p in (QUANTDB / "1_kline_data" / "daily_unadjusted").glob("dt=*")
    )
    index = {d: i for i, d in enumerate(calendar)}
    cache: dict[str, pd.Series] = {}

    def close_on(day: str) -> pd.Series:
        if day not in cache:
            frame = pq.read_table(
                QUANTDB / "1_kline_data" / "daily_unadjusted" / f"dt={day}" / "data.parquet",
                columns=["symbol", "close"],
            ).to_pandas()
            cache[day] = frame.set_index("symbol")["close"].astype(float)
        return cache[day]

    h = args.horizon
    ic, pools = [], {k: [] for k in ["univ"] + [f"tail{int(t * 100)}" for t in tails] + [f"keep{int((1 - t) * 100)}" for t in tails]}
    for d in dates:
        ds = d.strftime("%Y%m%d")
        i = index.get(ds)
        if i is None or i + h >= len(calendar):
            continue
        g = features[features["date"] == d]
        if len(g) < 300:
            continue
        c0, ch = close_on(ds), close_on(calendar[i + h])
        ret = (ch.reindex(g["symbol"]).to_numpy(float) / c0.reindex(g["symbol"]).to_numpy(float) - 1.0)
        s = g["score"].to_numpy(float)
        ok = np.isfinite(ret) & np.isfinite(s)
        if ok.sum() < 200:
            continue
        ret, s = ret[ok], s[ok]
        from backend.scripts.stock_classifier.panel import rankdata_nan

        ic.append(float(np.corrcoef(rankdata_nan(s), rankdata_nan(ret))[0, 1]))
        pools["univ"].append(ret)
        for t in tails:
            cut = np.quantile(s, t)
            mask = s <= cut
            pools[f"tail{int(t * 100)}"].append(ret[mask])
            pools[f"keep{int((1 - t) * 100)}"].append(ret[~mask])

    def stats(arr: np.ndarray) -> dict:
        a = np.concatenate(arr)
        a = a[np.isfinite(a)]
        return {
            "n": int(len(a)),
            "mean_pct": round(float(a.mean() * 100), 3),
            "median_pct": round(float(np.median(a) * 100), 3),
            "down_share": round(float((a < 0).mean()), 3),
            "drop5_share": round(float((a <= -0.05).mean()), 3),
            "drop10_share": round(float((a <= -0.10).mean()), 3),
            "p10_pct": round(float(np.percentile(a, 10) * 100), 2),
            "p90_pct": round(float(np.percentile(a, 90) * 100), 2),
        }

    report = {
        "model": str(args.model),
        "horizon": h,
        "n_days": int(len(ic)),
        "ic_mean": round(float(np.mean(ic)), 4),
        "ic_ir": round(float(np.mean(ic) / np.std(ic)), 3),
        "ic_pos_share": round(float(np.mean(ic) > 0), 3),
        "pools": {k: stats(v) for k, v in pools.items()},
    }
    path = OUT / f"eval_h{h}{('_' + args.tag) if args.tag else ''}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n写出：{path}")


if __name__ == "__main__":
    main()
