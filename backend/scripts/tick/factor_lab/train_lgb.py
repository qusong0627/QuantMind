#!/usr/bin/env python3
"""用 tdx_ind（通达信指标截面库）训练 LightGBM —— 门槛 + 去重对照。

三档特征集，其余条件完全相同：

    A  全部 82 列
    B  IC 门槛：Dev 期 |日均 IC| >= 0.02
    C  B 再去重：贪心剔除与已选列 |Spearman| > 0.8 的重复暴露

为什么要去重：研究报告已经证明 75 个指标是同一个反转信号，全塞给树模型
不会提升上限，只会摊薄重要性、拉长训练时间。

口径（与仓库既有日频模型一致）
------------------------------
- 标签：**T+1 执行**。``label(T) = close(T+6)/close(T+1) - 1``——T 日收盘拿到
  特征，最早 T+1 才能成交，所以收益从 T+1 起算。T+0 口径会虚高，本轮不用。
- 标签变换：当日截面百分位 - 0.5，回归目标落在 [-0.5, 0.5]。
- 票池：剔除北交所；``amount >= 3000``（与 v12 滚动模型同一流动性下限）。
- 切分：Dev 2016-2023（训练 + 选特征）、Val 2024-2025（确认）、**Test 2026 只跑一次**。
- 模型：LightGBM 回归，固定 400 轮（不做早停，避免用 Val 调参）。

输出：``/data/l2_study/factor_lab/lgb_tdx.json`` + 控制台表格。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.dataset as ds

LIB = "/data/quantdb/6_ml_datasets/tdx_ind"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
OUT = "/data/l2_study/factor_lab"
AMOUNT_FLOOR = 3000.0
IC_GATE = 0.02
CORR_GATE = 0.80
KEY = ("symbol", "day")
LIB_NAME = "tdx_ind"


def panel_paths(y0: int, y1: int) -> list[str]:
    out = []
    for p in sorted(glob.glob(f"{LIB}/dt=*/data.parquet")):
        d = os.path.basename(os.path.dirname(p))[3:]
        if str(y0) <= d[:4] <= str(y1):
            out.append(p)
    return out


def load_panel(y0: int, y1: int) -> pd.DataFrame:
    t = time.time()
    df = ds.dataset(panel_paths(y0, y1), format="parquet").to_table().to_pandas()
    df["day"] = pd.to_datetime(df["time"]).dt.strftime("%Y%m%d")
    df = df.drop(columns=["time"])
    feats = [c for c in df.columns if c.startswith("tdx_")]
    df[feats] = df[feats].astype("float32")
    print(f"  [panel] {y0}-{y1}: {len(df)} rows / {len(feats)} cols "
          f"({time.time() - t:.1f}s)", flush=True)
    return df


def load_ctx(y0: int, y1: int, horizon: int) -> pd.DataFrame:
    """日线上下文 → T+1 执行的 h 日收益标签。"""
    rows = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (str(y0) <= d[:4] <= str(y1)):
            continue
        x = pd.read_parquet(p, columns=["symbol", "close", "amount"])
        x["day"] = d
        rows.append(x)
    ctx = pd.concat(rows, ignore_index=True)
    ctx = ctx[~ctx.symbol.str.endswith(".BJ")]
    ctx = ctx.sort_values(["symbol", "day"], kind="mergesort").reset_index(drop=True)
    g = ctx.groupby("symbol", sort=False)
    fwd0 = g["close"].shift(-horizon) / ctx["close"] - 1     # T 起算（不采用）
    ctx["label"] = fwd0.groupby(ctx["symbol"], sort=False).shift(-1)  # T+1 起算
    return ctx[["day", "symbol", "amount", "label"]]


def merge_year(year: int, ctx: pd.DataFrame) -> pd.DataFrame:
    df = load_panel(year, year).merge(ctx, on=list(KEY), how="left")
    df = df[df.amount >= AMOUNT_FLOOR]
    df["y"] = df.groupby("day")["label"].rank(pct=True) - 0.5
    return df


def day_ic(pred: np.ndarray, label: np.ndarray, day: np.ndarray) -> pd.Series:
    s = pd.DataFrame({"d": day, "p": pred, "y": label}).dropna()
    return s.groupby("d").apply(
        lambda z: z.p.corr(z.y, method="spearman") if len(z) >= 50 else np.nan,
        include_groups=False,
    ).dropna()


def feature_stats(train: pd.DataFrame, feats: list[str]) -> pd.DataFrame:
    """Dev 期每列的日均 IC。"""
    rows = []
    days = sorted(train.day.unique())
    sample = set(days[::5])           # 每 5 个交易日取一天，够稳且快
    sub = train[train.day.isin(sample)]
    for c in feats:
        ic = day_ic(sub[c].to_numpy(), sub["label"].to_numpy(), sub["day"].to_numpy())
        rows.append({"feature": c, "ic_dev": float(ic.mean()) if len(ic) else np.nan,
                     "icir": float(ic.mean() / ic.std()) if len(ic) and ic.std() > 0 else np.nan})
    return pd.DataFrame(rows).sort_values("ic_dev", key=lambda s: s.abs(), ascending=False)


def dedup(train: pd.DataFrame, feats: list[str], stats: pd.DataFrame) -> tuple[list[str], dict]:
    """按 |IC| 从高到低贪心保留，剔除与已选列相关性超过阈值的。"""
    days = sorted(train.day.unique())
    sample = set(days[::10])
    sub = train[train.day.isin(sample)][feats].copy()
    rr = sub.groupby(train.loc[sub.index, "day"]).rank(pct=True)
    # rr 已经是每日秩，Pearson 于秩上 = Spearman；直接 corr 会再排一次，慢几十倍
    corr = rr.corr().abs()
    kept: list[str] = []
    dropped: dict[str, str] = {}
    for f in stats.feature.tolist():
        if f not in feats:
            continue
        if kept:
            row = corr.loc[f, kept].to_numpy(dtype=float)
            if not np.isfinite(row).any():
                kept.append(f)
                continue
            c = float(np.nanmax(row))
            if c > CORR_GATE:
                dropped[f] = kept[int(np.nanargmax(row))]
                continue
        kept.append(f)
    return kept, dropped


def evaluate(pred: pd.Series, df: pd.DataFrame, name: str, n_features: int) -> dict:
    ic = day_ic(pred.to_numpy(), df["label"].to_numpy(), df["day"].to_numpy())
    q = pd.DataFrame({"d": df["day"], "p": pred, "r": df["label"]}).dropna()
    q["pct"] = q.groupby("d").p.rank(pct=True)
    g = q.groupby("d")
    top = g.apply(lambda z: z.loc[z.pct >= 0.9, "r"].mean(), include_groups=False)
    bot = g.apply(lambda z: z.loc[z.pct <= 0.1, "r"].mean(), include_groups=False)
    mkt = g["r"].mean()
    lo = g.apply(lambda z: z.loc[z.pct >= 0.8, "r"].mean(), include_groups=False)
    return {
        "name": name,
        "n_features": n_features,
        "ic": float(ic.mean()),
        "icir": float(ic.mean() / ic.std()) if ic.std() > 0 else np.nan,
        "t": float(ic.mean() / ic.std() * np.sqrt(len(ic))) if ic.std() > 0 else np.nan,
        "ls": float((top - bot).mean()),          # 多空（10% 对 10%）
        "lo_excess": float((lo - mkt).mean()),     # 只做多前 20% 超额
        "lo_win": float((lo > mkt).mean()),
        "days": int(len(ic)),
    }


def train_config(name: str, feats: list[str], train: pd.DataFrame,
                 val: pd.DataFrame, test: pd.DataFrame,
                 save_dir: Path | None = None) -> dict:
    import lightgbm as lgb

    t = time.time()
    X = train[feats]
    params = {
        "objective": "regression", "metric": "l2", "learning_rate": 0.05,
        "num_leaves": 63, "min_data_in_leaf": 1000, "feature_fraction": 0.7,
        "bagging_fraction": 0.8, "bagging_freq": 1, "num_threads": 16, "verbosity": -1,
    }
    booster = lgb.train(
        params,
        lgb.Dataset(X, label=train["y"], free_raw_data=True),
        num_boost_round=400,
    )
    print(f"  [train] {name}: {len(feats)} 列 / {len(X)} 行 "
          f"({time.time() - t:.0f}s)", flush=True)
    if save_dir is not None:
        save_dir.mkdir(parents=True, exist_ok=True)
        booster.save_model(str(save_dir / "model.lgb"))
    out = {}
    for seg, df in (("val", val), ("test", test)):
        pred = pd.Series(booster.predict(df[feats]), index=df.index)
        r = evaluate(pred, df, name, len(feats))
        r["segment"] = seg
        r["secs"] = round(time.time() - t)
        out[seg] = r
        print(f"    {seg}: IC {r['ic']:+.4f} ICIR {r['icir']:+.3f} t {r['t']:+.1f} "
              f"多空 {r['ls'] * 100:+.2f}% 只做多超额 {r['lo_excess'] * 100:+.2f}% "
              f"胜率 {r['lo_win']:.0%}", flush=True)
    imp = pd.Series(booster.feature_importance("gain"), index=feats).sort_values(ascending=False)
    out["importance"] = {k: float(v) for k, v in imp.head(20).items()}
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=int, default=5, help="持有期（交易日）")
    ap.add_argument("--save-dir", default=None,
                    help="把指定配置的模型存成平台格式（model.lgb + metadata.json）")
    ap.add_argument("--save-config", default="C 门槛+去重",
                    help="要保存的配置名（默认去重后的 33 列）")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    t0 = time.time()

    out_path = args.out or f"{OUT}/lgb_tdx_h{args.h}.json"
    print(f"[ctx] 日线 + T+1 执行标签（h={args.h}）", flush=True)
    ctx = load_ctx(2016, 2026, args.h)

    years = {}
    for y in range(2016, 2027):
        years[y] = merge_year(y, ctx)
    feats = [c for c in years[2026].columns if c.startswith("tdx_")]
    print(f"[panel] {len(feats)} 个特征列", flush=True)

    dev = pd.concat([years[y] for y in range(2016, 2024)], ignore_index=True)
    val = pd.concat([years[y] for y in range(2024, 2026)], ignore_index=True)
    test = years[2026]
    for d in (dev, val, test):
        d.dropna(subset=["label"], inplace=True)
    print(f"[split] dev {len(dev)} / val {len(val)} / test {len(test)}", flush=True)
    del years

    print("[gate] Dev 期单因子 IC", flush=True)
    stats = feature_stats(dev, feats)
    gated = stats[stats.ic_dev.abs() >= IC_GATE].feature.tolist()
    print(f"  IC 门槛 |IC|>={IC_GATE}: {len(gated)}/{len(feats)} 列", flush=True)

    print("[dedup] 相关性去重", flush=True)
    deduped, dropped = dedup(dev, gated, stats[stats.feature.isin(gated)])
    print(f"  去重后 {len(deduped)} 列（合并 {len(dropped)} 列）", flush=True)

    configs = [("A 全部", feats), ("B 门槛", gated), ("C 门槛+去重", deduped)]
    save_dir = Path(args.save_dir) if args.save_dir else None
    results = {}
    for name, cols in configs:
        results[name] = train_config(
            name, cols, dev, val, test,
            save_dir=save_dir if name == args.save_config else None,
        )

    payload = {
        "label": f"T+1 execution, close(T+{args.h}+1)/close(T+1)-1, rank - 0.5",
        "horizon": args.h,
        "amount_floor": AMOUNT_FLOOR,
        "ic_gate": IC_GATE, "corr_gate": CORR_GATE,
        "features_all": feats, "features_gated": gated, "features_dedup": deduped,
        "dropped_pairs": dropped,
        "results": results,
        "elapsed_s": round(time.time() - t0),
    }
    if save_dir is not None:
        chosen = dict(configs)[args.save_config]
        vt, te = results[args.save_config]["val"], results[args.save_config]["test"]
        meta = {
            "model_id": save_dir.name,
            "display_name": f"通达信指标 LGB T+{args.h}",
            "model_name": f"tdx_lgb_h{args.h}",
            "model_type": "lightgbm",
            "framework": "lightgbm",
            "model_file": "model.lgb",
            "saved_models": {"lightgbm": "model.lgb"},
            "feature_columns": chosen,
            "features": chosen,
            "feature_count": len(chosen),
            "factor_source": LIB_NAME,
            "factor_field_sources": {c: f"{LIB_NAME}:{c}" for c in chosen},
            "context": {"market": "CN", "label": "T+1 execution"},
            "target_horizon_days": args.h,
            "execution_lag_days": 1,
            "train_start": "2016-01-01",
            "train_end": "2023-12-31",
            "label_formula": f"close(T+{args.h}+1)/close(T+1)-1, cross-sectional rank - 0.5",
            "metrics": {
                "val_ic": vt["ic"], "val_rank_ic": vt["ic"], "val_rank_icir": vt["icir"],
                "test_ic": te["ic"], "test_rank_ic": te["ic"], "test_rank_icir": te["icir"],
                "val_long_short": vt["ls"], "test_long_short": te["ls"],
                "val_long_only_excess": vt["lo_excess"],
                "test_long_only_excess": te["lo_excess"],
            },
            "notes": "研究脚本 train_lgb.py 产出；无 pred.parquet，推理走 QuantDB 直读",
        }
        (save_dir / "metadata.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  [save] {save_dir} ({len(chosen)} 列 + metadata.json)", flush=True)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"[out] {out_path} ({time.time() - t0:.0f}s)", flush=True)


if __name__ == "__main__":
    main()
