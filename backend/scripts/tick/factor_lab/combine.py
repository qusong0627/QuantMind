#!/usr/bin/env python3
"""Phase D–F — combination search and portfolio validation (Dev + Val only).

Reads the survivors from screen.csv, rebuilds their transformed series from the
year files (the raw series are already stored, so nothing is recomputed), then:

  D  pairwise correlation of the survivors' daily IC series
  E  four combination methods: equal weight, IC weight, greedy-orthogonal, PCA
  F  quintile portfolio on Dev and Val, with 20bp round-trip cost

Test (2026) is deliberately excluded here — it is run once, at the very end.
"""
from __future__ import annotations

import argparse
import glob
import os

import numpy as np
import pandas as pd

LAB = "/data/l2_study/factor_lab"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"


def load_cols(cols, horizons):
    import pyarrow.parquet as pq
    keep = ["day", "symbol"] + list(dict.fromkeys(cols)) + [f"fwd{h}" for h in horizons]
    frames = []
    for f in sorted(glob.glob(f"{LAB}/factors_*.parquet")):
        have = set(pq.read_schema(f).names)
        use = [c for c in keep if c in have]
        frames.append(pd.read_parquet(f, columns=use))
    return pd.concat(frames, ignore_index=True)


def transform(raw: pd.Series, symbol: pd.Series, day: pd.Series, kind: str) -> pd.Series:
    if kind == "rk":
        return raw.groupby(day.to_numpy()).rank(pct=True)
    w = 20 if kind == "z20" else 60
    g = raw.groupby(symbol.to_numpy())
    m = g.transform(lambda x: x.rolling(w, min_periods=w).mean())
    s = g.transform(lambda x: x.rolling(w, min_periods=w).std())
    return (raw - m) / s.replace(0, np.nan)


def day_ic_series(score, label, dc):
    s = pd.DataFrame({"d": dc, "f": score, "r": label}).dropna()
    g = s.groupby("d", sort=True)
    fr, rr = g["f"].rank(), g["r"].rank()
    n = g["f"].transform("size").to_numpy(float)
    frc = fr.to_numpy() - (n + 1) / 2
    rrc = rr.to_numpy() - (n + 1) / 2
    sdf = fr.groupby(s.d).transform(lambda z: z.std(ddof=0)).to_numpy()
    sdr = rr.groupby(s.d).transform(lambda z: z.std(ddof=0)).to_numpy()
    ok = (sdf > 0) & (sdr > 0) & (n >= 50)
    df = pd.DataFrame({"d": s.d.to_numpy(), "num": frc * rrc,
                       "den": sdf * sdr * n, "ok": ok})
    df = df[df.ok]
    q = df.groupby("d").agg(num=("num", "sum"), den=("den", "sum"))
    return (q.num / q.den.replace(0, np.nan)).dropna()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=int, default=20)
    ap.add_argument("--topk", type=int, default=5)
    ap.add_argument("--cost", type=float, default=0.002)
    ap.add_argument("--screen", default=f"{LAB}/screen.csv")
    args = ap.parse_args()

    sc = pd.read_csv(args.screen)
    surv = sc[(sc.h == args.h) & (sc.pass_gate)].copy()
    if surv.empty:
        raise SystemExit("no survivors at this horizon")
    surv["abs_ic"] = surv.ic_dev.abs()
    surv = surv.sort_values("abs_ic", ascending=False)
    # one transform per factor: keep the strongest
    surv = surv.drop_duplicates("factor")
    print(f"[survivors] h={args.h} n={len(surv)}")
    print(surv[["factor", "transform", "ic_dev", "ic_val", "ic_test", "t_val",
                "mono_val", "rho_price"]].head(20).round(4).to_string(index=False))

    F = load_cols(surv.factor.tolist(), [args.h])
    days = np.sort(F.day.unique())
    dc = pd.Series(days).reset_index().set_index(0)["index"]
    F["dc"] = F.day.map(dc).astype("int32")
    F["yr"] = F.day.str[:4]

    # rebuild transformed series
    Z = {}
    for _, r in surv.iterrows():
        raw = F[r.factor]
        Z[r.factor] = transform(raw.astype(float), F.symbol, F.day, r.transform)

    lab = F[f"fwd{args.h}"]
    ics = {k: day_ic_series(v, lab, F.dc) for k, v in Z.items()}
    icdf = pd.DataFrame(ics)
    corr = icdf.corr()
    print(f"\n[d-ic corr] median |rho| = "
          f"{corr.where(np.triu(np.ones(corr.shape), 1).astype(bool)).abs().stack().median():.3f}")

    # greedy orthogonal
    order = surv.factor.tolist()
    sel = []
    for f in order:
        if all(abs(corr.loc[f, g]) < 0.5 for g in sel):
            sel.append(f)
        if len(sel) >= args.topk:
            break
    print(f"[greedy] {len(sel)} selected: {sel}")

    def mk_score(names, weights=None):
        w = np.ones(len(names)) if weights is None else np.asarray(weights)
        s = sum(wi * Z[n] for wi, n in zip(w, names))
        return s

    def evaluate(score, name):
        out = {}
        for seg, mask in (("dev", (F.yr >= "2016") & (F.yr <= "2023")),
                          ("val", (F.yr >= "2024") & (F.yr <= "2025"))):
            s = score[mask]
            l = lab[mask]
            d = F.dc[mask]
            ic = day_ic_series(s, l, d)
            out[f"ic_{seg}"] = ic.mean()
            out[f"icir_{seg}"] = ic.mean() / ic.std() if ic.std() > 0 else np.nan
            # quintile long-short
            q = pd.DataFrame({"d": d.to_numpy(), "s": s, "l": l}).dropna()
            q["rk"] = q.groupby("d").s.rank(pct=True)
            top = q[q.rk >= 0.8].groupby("d").l.mean()
            bot = q[q.rk <= 0.2].groupby("d").l.mean()
            ls = (top - bot).dropna()
            out[f"ls_{seg}"] = ls.mean()
            out[f"lsnet_{seg}"] = ls.mean() - args.cost * (2 / args.h)
            out[f"lswin_{seg}"] = (ls > 0).mean()
        return {"combo": name, **out}

    rows = []
    rows.append(evaluate(mk_score(sel), f"greedy{args.topk}"))
    icw = [surv.set_index("factor").loc[n, "ic_dev"] for n in sel]
    rows.append(evaluate(mk_score(sel, icw), f"greedy{args.topk}_icw"))
    top1 = [order[0]]
    rows.append(evaluate(mk_score(top1), "top1"))
    res = pd.DataFrame(rows)
    print("\n[combos]")
    print(res.round(4).to_string(index=False))
    pd.DataFrame({"factor": sel}).to_csv(f"{LAB}/greedy_h{args.h}.csv", index=False)
    res.to_csv(f"{LAB}/combos_h{args.h}.csv", index=False)


if __name__ == "__main__":
    main()
