"""盘中逐小时推理回测：每小时取 Top20，选「持续在榜/排名持续改善」的票，尾盘买入。

步骤：
1. 对指定交易日，按 4 个时点（10:30/11:30/13:30/14:50）聚合分钟线成盘中 bar；
2. 每个时点用 L1 计算器重算 32 个盘中可算特征，模型打分，取 Top20；
3. 选股规则：
   - persistent：4 个时点中 ≥3 次进 Top20；
   - improving：排名逐时点改善（且至少进过一次 Top20）；
   - late20：只看 14:50 的 Top20（对照组）；
4. 尾盘（收盘价）买入，次日/两日后收盘卖出，对比全市场。

用法（容器内）：
  cd /app && python3 -m backend.scripts.stock_classifier.intraday_hourly --days 6
"""

from __future__ import annotations

import argparse
import json
import pickle
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from backend.scripts.stock_classifier.preclose import OUT, QUANTDB, _apply_bars, _subset_universe

MIN1 = QUANTDB / "1_kline_data" / "min1_kline"
CUTOFFS = ("10:30", "11:30", "13:30", "14:50")
MODEL = Path("/data/stock_classifier/models/catboost_h2_l1.pkl")
TOPN = 20
MAX_SYMBOLS = 2500
SAMPLE_DAYS = (
    "20260407",
    "20260514",
    "20260609",
    "20260630",
    "20260722",
    "20260817",
)


def build_multi_bars(days: tuple[str, ...]) -> pd.DataFrame:
    """按多个时点聚合分钟线（只处理指定交易日）。"""
    path = OUT / "multi_bars.parquet"
    if path.exists():
        cached = pd.read_parquet(path)
        if set(cached["date"].astype(str).str.replace("-", "").unique()) >= set(days):
            return cached
    wanted = {pd.Timestamp(d) for d in days}
    frames: list[pd.DataFrame] = []
    for i, f in enumerate(sorted(MIN1.glob("*.parquet")), 1):
        frame = pq.read_table(
            f, columns=["time", "open", "high", "low", "close", "volume", "amount"]
        ).to_pandas()
        if frame.empty:
            continue
        frame["time"] = pd.to_datetime(frame["time"])
        frame["date"] = frame["time"].dt.normalize()
        frame = frame[frame["date"].isin(wanted)]
        if frame.empty:
            continue
        hhmm = frame["time"].dt.strftime("%H:%M")
        for cutoff in CUTOFFS:
            sub = frame[hhmm <= cutoff]
            if sub.empty:
                continue
            g = (
                sub.groupby("date")
                .agg(
                    open=("open", "first"),
                    high=("high", "max"),
                    low=("low", "min"),
                    close=("close", "last"),
                    volume=("volume", "sum"),
                    amount=("amount", "sum"),
                )
                .reset_index()
            )
            g["symbol"] = f.stem
            g["cutoff"] = cutoff
            frames.append(g)
        if i % 800 == 0:
            print(f"  bars {i}/5289", flush=True)
    out = pd.concat(frames, ignore_index=True)
    out.to_parquet(path, index=False)
    return out


def hourly_top(days: tuple[str, ...]) -> pd.DataFrame:
    from backend.scripts.l1_factors.compute import compute_core

    path = OUT / "hourly_top.json"
    bars_all = build_multi_bars(days)
    adj = pq.read_table(OUT / "adj_factor.parquet").to_pandas()
    adj["date"] = pd.to_datetime(adj["date"])
    with MODEL.open("rb") as fh:
        model = pickle.load(fh)
    feats = model["features"]
    booster, mu = model["booster"], model["mu"]

    rows: list[dict] = []
    for day in days:
        for cutoff in CUTOFFS:
            started = time.time()
            bars = bars_all[bars_all["cutoff"] == cutoff]
            data, replaced = _apply_bars(day, bars, adj)
            if replaced < 500:
                print(f"skip {day} {cutoff}: replaced={replaced}", flush=True)
                continue
            data = _subset_universe(data, MAX_SYMBOLS)
            frame = compute_core(day, data)
            miss = [c for c in feats if c not in frame.columns]
            if miss:
                print(f"skip {day} {cutoff}: 缺特征 {miss[:3]}", flush=True)
                continue
            X = frame[feats].to_numpy("float32")
            proba = booster.predict_proba(X) if hasattr(booster, "predict_proba") else booster.predict(X)
            score = proba @ mu
            s = pd.Series(score, index=frame.index)
            top = s.nlargest(TOPN)
            for rank, (sym, val) in enumerate(top.items(), 1):
                rows.append(
                    {"day": day, "cutoff": cutoff, "rank": rank, "sym": str(sym), "score": float(val)}
                )
            print(f"{day} {cutoff}: {len(frame)} 只，{time.time() - started:.0f}s", flush=True)
    out = pd.DataFrame(rows)
    out.to_json(path, orient="records", force_ascii=False)
    return out


def backtest(top: pd.DataFrame, days: tuple[str, ...]) -> pd.DataFrame:
    calendar = sorted(
        p.name.split("=")[1]
        for p in (QUANTDB / "1_kline_data" / "daily_unadjusted").glob("dt=*")
    )
    index = {d: i for i, d in enumerate(calendar)}
    cache: dict[str, pd.DataFrame] = {}

    def day_frame(ds: str) -> pd.DataFrame:
        if ds not in cache:
            frame = pq.read_table(
                QUANTDB / "1_kline_data" / "daily_unadjusted" / f"dt={ds}" / "data.parquet",
                columns=["symbol", "close"],
            ).to_pandas()
            cache[ds] = frame.set_index("symbol")["close"].astype(float)
        return cache[ds]

    rows = []
    for day in days:
        g = top[top["day"] == day]
        if g.empty:
            continue
        i = index.get(day)
        if i is None or i + 2 >= len(calendar):
            continue
        counts = g.groupby("sym").size()
        persistent = set(counts[counts >= 3].index)
        late20 = set(g[g["cutoff"] == CUTOFFS[-1]]["sym"])
        # 排名逐时点改善：按 cutoff 顺序取排名，要求严格递减且最后一次进 Top20
        piv = g.pivot_table(index="sym", columns="cutoff", values="rank")
        improving = set()
        for sym, r in piv.iterrows():
            vals = [r.get(c) for c in CUTOFFS]
            vals = [v for v in vals if pd.notna(v)]
            if len(vals) >= 3 and all(b < a for a, b in zip(vals, vals[1:], strict=False)) and pd.notna(r.get(CUTOFFS[-1])):
                improving.add(sym)
        c0 = day_frame(day)
        c1 = day_frame(calendar[i + 1])
        c2 = day_frame(calendar[i + 2])
        univ_r1 = (c1.reindex(c0.index) / c0 - 1).dropna()
        for name, syms in (
            ("persistent", persistent),
            ("improving", improving),
            ("late20", late20),
            ("union", persistent | improving),
        ):
            syms = [s for s in syms if s in c0.index]
            if not syms:
                continue
            r1 = (c1.reindex(syms) / c0.reindex(syms) - 1).dropna()
            r2 = (c2.reindex(syms) / c0.reindex(syms) - 1).dropna()
            rows.append(
                {
                    "day": day,
                    "rule": name,
                    "n": len(syms),
                    "ret1": r1.mean(),
                    "ret2": r2.mean(),
                    "ex1": r1.mean() - univ_r1.mean(),
                    "up1": (r1 > 0).mean(),
                }
            )
    return pd.DataFrame(rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=len(SAMPLE_DAYS))
    args = ap.parse_args()
    days = SAMPLE_DAYS[: args.days]
    print(f"样本日：{days}", flush=True)
    top = hourly_top(days)
    res = backtest(top, days)
    print("\n=== 回测结果（尾盘买入）===")
    print(res.round(4).to_string(index=False))
    print("\n按规则汇总：")
    print(res.groupby("rule")[["n", "ret1", "ret2", "ex1", "up1"]].mean().round(4).to_string())
    res.to_csv(OUT / "hourly_backtest.csv", index=False)
    top.to_csv(OUT / "hourly_top.csv", index=False)


if __name__ == "__main__":
    main()
