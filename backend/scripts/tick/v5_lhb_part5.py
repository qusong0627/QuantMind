#!/usr/bin/env python3
"""Part 5: is the LHB non-limit-up intraday edge real, and is it investable?

Controls:
  1. matched control — non-LHB names on the same day with a similar day return
     and a similar traded amount. If the control earns the same intraday
     return, the "edge" is just a volatility/liquidity effect.
  2. daily equity curve of the equal-weight pool (buy open, sell close),
     with Sharpe / max drawdown / worst day / concentration.
  3. drop the top-1 winner of each day (how much of the edge is one lottery?).
"""
from __future__ import annotations

import glob
import os

import numpy as np
import pandas as pd

DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"
SM = "/data/quantdb/2_base_sector/smart_money"


def load_daily(start="20231201", end="20261110"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not (start <= d <= end):
            continue
        x = pd.read_parquet(p, columns=["symbol", "open", "high", "low", "close",
                                        "volume", "amount"])
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True)
    p = p[~p.symbol.str.endswith(".BJ")]
    return p.sort_values(["symbol", "day"], kind="mergesort")


def main():
    p = load_daily()
    g = p.groupby("symbol", sort=False)
    p["prev_close"] = g["close"].shift(1)
    p["n_open"] = g["open"].shift(-1)
    p["n_close"] = g["close"].shift(-1)
    p["gap"] = p.n_open / p.close - 1
    p["intra"] = p.n_close / p.n_open - 1
    p["day_ret"] = p.close / p.prev_close - 1
    p["limit_up"] = p.close >= (p.prev_close * 1.098).round(2) - 0.005

    det = pd.read_parquet(f"{SM}/lhb_detail.parquet")
    det["trade_date"] = det.trade_date.astype(str).str.replace("-", "")
    det = det[["trade_date", "symbol"]].drop_duplicates().rename(columns={"trade_date": "day"})
    det["on_lhb"] = True

    p = p[p.day >= "20240101"].merge(det, on=["day", "symbol"], how="left")
    p["on_lhb"] = p.on_lhb.fillna(False)
    p = p[(p.volume > 0)].dropna(subset=["intra", "gap", "day_ret", "amount"]).copy()
    lhb = p[p.on_lhb & ~p.limit_up].copy()
    ctrl_pool = p[~p.on_lhb].copy()

    print("[1] 同日匹配对照：按 (日涨幅桶, 成交额分位) 匹配非龙虎榜股票")
    for yr in ("2024", "2025", "2026"):
        a = lhb[lhb.day.str[:4] == yr].copy()
        b = ctrl_pool[ctrl_pool.day.str[:4] == yr].copy()
        a["rb"] = np.round(a.day_ret * 50) / 50          # 2pp buckets
        a["ab"] = pd.qcut(a.amount, 10, labels=False)
        b["rb"] = np.round(b.day_ret * 50) / 50
        b["ab"] = pd.qcut(b.amount, 10, labels=False)
        bk = a.groupby(["rb", "ab"]).intra.mean().rename("lhb")
        bn = a.groupby(["rb", "ab"]).size().rename("n_lhb")
        ck = b.groupby(["rb", "ab"]).intra.mean().rename("ctrl")
        cn = b.groupby(["rb", "ab"]).size().rename("n_ctrl")
        j = pd.concat([bk, bn, ck, cn], axis=1).dropna()
        j = j[(j.n_lhb >= 20) & (j.n_ctrl >= 200)]
        w = j.n_lhb / j.n_lhb.sum()
        print(f"  {yr}: 匹配格={len(j)} 龙虎榜加权均值{(j.lhb*w).sum():+.3%} "
              f"对照加权均值{(j.ctrl*w).sum():+.3%} "
              f"溢价{((j.lhb-j.ctrl)*w).sum():+.3%}")

    print("\n[2] 等权组合净值（买入全部龙虎榜非涨停，开盘买收盘卖，扣0.15%）")
    for yr in ("2024", "2025", "2026"):
        s = lhb[lhb.day.str[:4] == yr].copy()
        d = s.groupby("day").intra.agg(["mean", "size"]).sort_index()
        d["net"] = d["mean"] - 0.0015
        eq = (1 + d.net).cumprod()
        dd = (eq / eq.cummax() - 1).min()
        shp = d.net.mean() / d.net.std() * np.sqrt(250)
        print(f"  {yr}: 天数={len(d)} 日均{d.net.mean():+.3%} 日波动{d.net.std():.3%} "
              f"年化夏普{shp:.2f} 累计{eq.iloc[-1]-1:+.1%} 最大回撤{dd:.2%} "
              f"最差日{d.net.min():+.2%} 平均持股{d['size'].mean():.0f}只 最少{d['size'].min()}只")

    print("\n[3] 剔除每日表现最好的1只（右尾依赖度）")
    for yr in ("2024", "2025", "2026"):
        s = lhb[lhb.day.str[:4] == yr]
        def drop_best(z):
            return z.nlargest(max(1, len(z) - 1)).mean()
        d = s.groupby("day").intra.apply(drop_best)
        print(f"  {yr}: 日均为{d.mean():+.3%}（原 +{s.groupby('day').intra.mean().mean():.3%}）"
              f" 扣费后{d.mean()-0.0015:+.3%}")

    print("\n[4] 收益分布（2026 全池逐笔）")
    s = lhb[lhb.day.str[:4] == "2026"].intra
    qs = [0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99]
    print("  分位:", {f"{q:.0%}": f"{v:+.2%}" for q, v in zip(qs, s.quantile(qs))})
    print(f"  均值{s.mean():+.3%} >3%占比{(s > 0.03).mean():.1%} "
          f"<-3%占比{(s < -0.03).mean():.1%}")

    print("\n[5] 每个交易日里，龙虎榜非涨停的平均只数与当日全市场股票数")
    d = p.groupby("day").size().rename("mkt")
    n = lhb.groupby("day").size().rename("lhb")
    j = pd.concat([d, n], axis=1).dropna()
    j["yr"] = j.index.str[:4]
    print(j.groupby("yr")[["mkt", "lhb"]].mean().round(1).to_string())


if __name__ == "__main__":
    main()
