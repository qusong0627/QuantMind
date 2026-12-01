#!/usr/bin/env python3
"""Call-auction study: can the 09:25 book pick same-day / multi-day strength?

Features are strictly point-in-time (known by 09:25:00). Labels are forward
returns from the auction price, so the label may use the future but the input
never does.

Design: every feature is evaluated by cross-sectional rank IC per day and by
decile spread. 2023-2024 is the development window, 2025 is held out. The
decile direction and the feature list are chosen on dev; the OOS column is the
only evidence that counts.
"""
from __future__ import annotations

import argparse
import glob

import numpy as np
import pandas as pd

SPLIT = "20250101"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"


def load_auction(out):
    fs = sorted(glob.glob(f"{out}/date=*.parquet"))
    df = pd.concat([pd.read_parquet(f) for f in fs], ignore_index=True)
    df = df[df.auc_p_0925 > 0].copy()
    return df


def daily_panel(start="20221101", end="20260101"):
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = p.split("dt=")[1]
        if not (start <= d <= end):
            continue
        try:
            x = pd.read_parquet(p, columns=["symbol", "open", "close", "volume", "amount"])
        except Exception:
            continue
        x["day"] = d
        frames.append(x)
    p = pd.concat(frames, ignore_index=True).sort_values(
        ["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["vol20"] = g["volume"].transform(lambda x: x.rolling(20, min_periods=10).mean())
    p["amt20"] = g["amount"].transform(lambda x: x.rolling(20, min_periods=10).mean())
    for k in (1, 2, 3, 5):
        p[f"fwd{k}"] = g["close"].shift(-k) / p["close"] - 1
    p["prev_close"] = g["close"].shift(1)
    p["ret1"] = p["close"] / p["prev_close"] - 1
    p["ret1_prev"] = g["ret1"].shift(1)   # yesterday's return: PIT for today's auction
    # market forward return = cross-sectional mean per day
    mk = p.groupby("day")[["fwd1", "fwd2", "fwd3", "fwd5"]].mean()
    for k in (1, 2, 3, 5):
        p[f"xfwd{k}"] = p[f"fwd{k}"] - p.day.map(mk[f"fwd{k}"])
    return p


def build(auction_out, price_out):
    a = load_auction(auction_out)
    px = pd.concat([pd.read_parquet(f) for f in
                    sorted(glob.glob(f"{price_out}/prices/date=*.parquet"))], ignore_index=True)
    px = px[["day", "symbol", "0931_mid", "1000_mid", "1030_mid", "1130_mid",
             "1400_mid", "1450_mid", "1500_mid"]]
    a = a.merge(px, on=["day", "symbol"], how="left")

    d = daily_panel()
    d = d[["symbol", "day", "close", "prev_close", "vol20", "amt20", "ret1_prev",
           "fwd1", "fwd2", "fwd3", "fwd5", "xfwd1", "xfwd2", "xfwd3", "xfwd5"]]
    a = a.merge(d, on=["symbol", "day"], how="left", suffixes=("", "_d"))
    a = a[a.prev_close > 0].copy()

    f = pd.DataFrame({"day": a.day, "symbol": a.symbol})
    f["gap"] = a.auc_p_0925 / a.prev_close - 1
    f["drift_early"] = a.auc_p_0920 / a.auc_p_0915 - 1
    f["drift_late"] = a.auc_p_0925 / a.auc_p_0920 - 1
    f["late_share"] = np.where(a.auc_v_0925 > 0,
                               (a.auc_v_0925 - a.auc_v_0920) / a.auc_v_0925, np.nan)
    f["auc_turn"] = a.auc_v_0925 / a.vol20
    # daily `amount` is in 10k yuan, the auction amount is in yuan
    f["auc_amt_ratio"] = a.auc_amt_0925 / (a.amt20 * 10000.0)
    f["cauc_drift"] = a.cauc_p_1500 / a.cauc_p_1457 - 1
    f["cauc_share"] = np.where(a.cauc_v_1500 > 0,
                              (a.cauc_v_1500 - a.cauc_v_1457) / a.cauc_v_1500, np.nan)
    f["ret_prev"] = a.ret1_prev
    f["log_amt20"] = np.log1p(a.amt20)

    close_px = a["1500_mid"].fillna(a["1450_mid"])  # some days lack a 15:00 print
    f["same_close"] = close_px / a.auc_p_0925 - 1
    f["same_oc"] = close_px / a["0931_mid"] - 1
    f["t1"] = a.fwd1
    f["t1_x"] = a.xfwd1
    f["t3"] = a.fwd3
    f["t3_x"] = a.xfwd3
    f["t5"] = a.fwd5
    f["t5_x"] = a.xfwd5
    # tradable from the 09:25 auction price through T+k close
    for k in (1, 3, 5):
        f[f"hold{k}"] = (1 + f.same_close) * (1 + a[f"fwd{k}"]) - 1
        mk = f.groupby("day")[f"hold{k}"].transform("mean")
        f[f"hold{k}_x"] = f[f"hold{k}"] - mk
    # market-neutral same-day return
    mk = f.groupby("day").same_close.transform("mean")
    f["same_x"] = f.same_close - mk
    return f


# cauc_* are 14:57-15:00 of the SAME day: they happen AFTER the 09:25 decision
# and after the same-day label, so they are look-ahead for these labels and are
# excluded. They are kept in the frame for a separate next-day study.
FEATURES = ["gap", "drift_early", "drift_late", "late_share", "auc_turn",
            "auc_amt_ratio", "ret_prev", "log_amt20"]
LABELS = ["same_x", "hold1_x", "hold3_x", "hold5_x"]


def rank_ic(df, feat, label):
    out = []
    for d, g in df.groupby("day", sort=False):
        x = g[[feat, label]].dropna()
        if len(x) < 50:
            continue
        out.append(x[feat].rank().corr(x[label].rank()))
    s = pd.Series(out).dropna()
    if len(s) < 10:
        return np.nan, np.nan
    return s.mean(), s.mean() / (s.std(ddof=1) / np.sqrt(len(s)))


def decile(df, feat, label, n=10):
    x = df[[feat, label, "day"]].dropna()
    x["q"] = x.groupby("day")[feat].transform(
        lambda s: pd.qcut(s.rank(method="first"), n, labels=False))
    return x.groupby("q")[label].mean()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--auction", default="/out/auction_v1")
    ap.add_argument("--prices", default="/out/routeb_v1")
    args = ap.parse_args()
    f = build(args.auction, args.prices)
    f["y"] = f.day.str[:4]
    dev = f[f.day < SPLIT]; oos = f[f.day >= SPLIT]
    print(f"[data] rows={len(f)} days={f.day.nunique()} dev={len(dev)} oos={len(oos)}")

    print("\n[rank IC] dev 2023-24 | oos 2025 (per-day Spearman, t = IC/ICIR)")
    print(f"  {'feature':14s} " + " ".join(f"{l:>16s}" for l in LABELS))
    for feat in FEATURES:
        cells = []
        for lab in LABELS:
            ic_d, t_d = rank_ic(dev, feat, lab)
            ic_o, t_o = rank_ic(oos, feat, lab)
            cells.append(f"{ic_d:+.3f}/{ic_o:+.3f}({t_o:+.1f})")
        print(f"  {feat:14s} " + " ".join(f"{c:>16s}" for c in cells))

    print("\n[decile spread] dev Q10-Q1 by label, then the same on OOS")
    for feat in FEATURES:
        cells = []
        for lab in LABELS:
            dq = decile(dev, feat, lab)
            oq = decile(oos, feat, lab)
            if len(dq) < 10 or len(oq) < 10:
                cells.append("   n/a")
                continue
            ds = dq.iloc[-1] - dq.iloc[0]
            os_ = oq.iloc[-1] - oq.iloc[0]
            cells.append(f"{ds:+.2%}/{os_:+.2%}")
        print(f"  {feat:14s} " + " ".join(f"{c:>16s}" for c in cells))

    # ---- composite scores: signs chosen on dev, validated on oos ----------
    print("\n[composite] cross-sectional rank composite (signs fixed on dev)")
    rk = pd.DataFrame({c: f.groupby("day")[c].rank(pct=True) for c in FEATURES})
    f["score_same"] = (-rk["gap"] + rk["drift_early"] + rk["drift_late"]
                       - rk["auc_turn"])
    f["score_5"] = (rk["drift_early"] + rk["drift_late"] - rk["auc_turn"]
                    - rk["log_amt20"])
    for sc, lab in (("score_same", "same_x"), ("score_5", "hold5_x")):
        for name, part in (("dev", f[f.day < SPLIT]), ("oos", f[f.day >= SPLIT])):
            x = part[[sc, lab, "day"]].dropna()
            if len(x) < 1000:
                continue
            q = x.groupby("day")[sc].transform(
                lambda s2: pd.qcut(s2.rank(method="first"), 10, labels=False))
            dq = x.groupby(q)[lab].mean()
            top = x[q >= 9][lab]
            ic, t = rank_ic(part, sc, lab)
            print(f"  {sc:11s} {name} n={len(x):6d} Q10-Q1={dq.iloc[-1]-dq.iloc[0]:+.2%} "
                  f"top10%={top.mean():+.2%} IC={ic:+.3f} t={t:+.1f} "
                  f"q1..q10={' '.join(f'{v:+.2%}' for v in dq)}")

    f.to_parquet(f"{args.auction}/study_frame.parquet", index=False)

    print("\n[same-day decile detail, dev] feature vs same_x")
    for feat in ("gap", "auc_turn", "drift_late", "late_share"):
        print(f"  {feat}: " + " ".join(f"{v:+.2%}" for v in decile(dev, feat, "same_x")))


if __name__ == "__main__":
    main()
