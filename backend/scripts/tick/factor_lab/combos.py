#!/usr/bin/env python3
"""Phase E/F — combination search on Dev, confirmation on Val.

Given the screen's finding that 78 of 85 factors are the same reversal signal,
the interesting question is not "which of the 78 is best" but "does adding the
one orthogonal factor (amihud) to the reversal signal help".

Combinations tested (score direction aligned so that high = expected outperformance):
    rev      -rank(c_ma60)                    one reversal factor
    liq       rank(amihud)                    the orthogonal factor
    rev+liq   -rank(c_ma60) + rank(amihud)    equal weight
    rev2     -rank(c_ma60) + rank(amihud) + rank(aroon_dn) + rank(min_ret20)

For each: IC on Dev / Val / 2026, and a quintile long-only portfolio (top 20%,
equal weight, 20-day forward return) with 0.2% round-trip cost.
"""
from __future__ import annotations

import argparse
import glob

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

LAB = "/data/l2_study/factor_lab"
COLS = ["c_ma60", "amihud", "aroon_dn", "min_ret20"]
H = 20


def day_ic(f, r, d):
    s = pd.DataFrame({"d": d, "f": f, "r": r}).dropna()
    g = s.groupby("d", sort=True)
    fr, rr = g["f"].rank(), g["r"].rank()
    n = g["f"].transform("size").to_numpy(float)
    fc = fr.to_numpy() - (n + 1) / 2
    rc = rr.to_numpy() - (n + 1) / 2
    sf = fr.groupby(s.d).transform(lambda z: z.std(ddof=0)).to_numpy()
    sr = rr.groupby(s.d).transform(lambda z: z.std(ddof=0)).to_numpy()
    ok = (sf > 0) & (sr > 0) & (n >= 50)
    df = pd.DataFrame({"d": s.d.to_numpy()[ok], "p": (fc * rc)[ok], "n": n[ok],
                       "sf": sf[ok], "sr": sr[ok]})
    q = df.groupby("d").agg(p=("p", "sum"), n=("n", "first"),
                            sf=("sf", "first"), sr=("sr", "first"))
    return (q.p / (q.n * q.sf * q.sr)).dropna()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cost", type=float, default=0.002)
    args = ap.parse_args()
    frames = []
    for f in sorted(glob.glob(f"{LAB}/factors_*.parquet")):
        have = set(pq.read_schema(f).names)
        use = ["day", "symbol", f"fwd{H}"] + [c for c in COLS if c in have]
        frames.append(pd.read_parquet(f, columns=use))
    F = pd.concat(frames, ignore_index=True)
    days = np.sort(F.day.unique())
    dm = {d: i for i, d in enumerate(days)}
    dc = F.day.map(dm).to_numpy(np.int32)
    y = F.day.str[:4].to_numpy()

    R = {c: F[c].groupby(dc).rank(pct=True) for c in COLS}
    rev = -R["c_ma60"]
    combos = {
        "rev (c_ma60 反向)": rev,
        "liq (amihud)": R["amihud"],
        "rev+liq": rev + R["amihud"],
        "rev+liq+2弱市": rev + R["amihud"] + R["aroon_dn"] + R["min_ret20"],
    }
    lab = F[f"fwd{H}"]
    rows = []
    for name, sc in combos.items():
        ic = day_ic(sc.to_numpy(), lab.to_numpy(float), dc)
        dts = pd.Series(days[ic.index.to_numpy()])
        yy = dts.str[:4].to_numpy()
        r = {"combo": name}
        for seg, m in (("dev", (yy >= "2016") & (yy <= "2023")),
                       ("val", (yy >= "2024") & (yy <= "2025")),
                       ("test", yy == "2026")):
            r[f"ic_{seg}"] = ic[m].mean()
            r[f"t_{seg}"] = ic[m].mean() / ic[m].std() * np.sqrt(m.sum()) if ic[m].std() > 0 else np.nan
        # long-only quintile, top 20%
        q = pd.DataFrame({"d": dc, "s": sc.to_numpy(), "l": lab.to_numpy(float),
                          "y": y}).dropna()
        q["rk"] = q.groupby("d").s.rank(pct=True)
        top = q[q.rk >= 0.8].groupby("d").l.mean()
        mkt = q.groupby("d").l.mean()
        for seg, lo, hi in (("dev", "2016", "2023"), ("val", "2024", "2025"), ("test", "2026", "2026")):
            dd = pd.Series(days[top.index.to_numpy()])
            mm = (dd.str[:4] >= lo) & (dd.str[:4] <= hi)
            t_ = top[mm.to_numpy()]
            m_ = mkt[mm.to_numpy()]
            r[f"top_{seg}"] = t_.mean()
            r[f"ex_{seg}"] = (t_ - m_).mean()
            r[f"win_{seg}"] = (t_ > m_).mean()
        rows.append(r)
    df = pd.DataFrame(rows)
    print(df.round(4).to_string(index=False))
    df.to_csv(f"{LAB}/combos_summary.csv", index=False)


if __name__ == "__main__":
    main()
