#!/usr/bin/env python3
"""Evaluate entry-delay / exit-timing variants on the extracted tables.

Vectorised: every signal is joined once with the price rows of its next three
trading days, then each variant is a column-wise sell-fill computation.
Variants are paired by construction (same signals, same entry fill).
"""
from __future__ import annotations

import argparse
import glob

import numpy as np
import pandas as pd

TIMES = ["0931", "0945", "1000", "1030", "1100", "1130", "1330", "1400", "1450", "1500"]
COST_COMM = 0.00025
COST_MIN = 5.0
COST_STAMP = 0.0005
COST_TRANSFER = 0.00001
SPLIT = "20250101"


def load(out):
    sig = pd.concat([pd.read_parquet(f) for f in
                     sorted(glob.glob(f"{out}/signals/date=*.parquet"))], ignore_index=True)
    px = pd.concat([pd.read_parquet(f) for f in
                    sorted(glob.glob(f"{out}/prices/date=*.parquet"))], ignore_index=True)
    return sig, px


def fees_buy(n):
    return np.maximum(n * COST_COMM, COST_MIN) + n * COST_TRANSFER


def fees_sell(n):
    return np.maximum(n * COST_COMM, COST_MIN) + n * COST_STAMP + n * COST_TRANSFER


def bid_fill(df, t, qty):
    """Walk 50% bid depth; return (filled, notional). Vectorised."""
    done = np.zeros(len(df))
    cost = np.zeros(len(df))
    for i in range(1, 6):
        px = df[f"{t}_bp{i}"].to_numpy(dtype=float)
        vol = df[f"{t}_bv{i}"].to_numpy(dtype=float)
        ok = np.isfinite(px) & (px > 0) & np.isfinite(vol) & (vol > 0)
        room = np.maximum(qty - done, 0.0)
        take = np.where(ok, np.minimum(np.where(ok, vol, 0.0), room), 0.0)
        done += take
        cost += take * np.where(ok, px, 0.0)
    return done, cost


def exit_ret(df, t, qty, entry_np):
    """Net return selling `qty` at clock time t, remainder marked at mid."""
    done, cost = bid_fill(df, t, qty)
    mid = df[f"{t}_mid"].to_numpy(dtype=float)
    rest = np.maximum(qty - done, 0.0)
    rest_val = np.where(np.isfinite(mid), rest * mid, 0.0)
    proceeds = cost + rest_val
    fbuy = fees_buy(entry_np)
    net = proceeds - fees_sell(proceeds) - entry_np - fbuy
    out = net / (entry_np + fbuy)
    out = np.where(np.isfinite(mid), out, np.nan)   # no snapshot -> no trade
    return out


def attach(sig, px, delay):
    """Signals with a valid entry fill + the price row of day+1/+2/+3."""
    s = sig[sig[f"buy{delay}_ok"].astype(bool)].copy()
    s = s.sort_values(["day", "bucket", "symbol"]).drop_duplicates(
        ["day", "symbol"], keep="first").reset_index(drop=True)
    s["entry_np"] = s[f"buy{delay}_np"]
    s["entry_qty"] = s[f"buy{delay}_qty"]
    s = s[(s.entry_qty > 0) & np.isfinite(s.entry_qty)]
    days = sorted(px.day.unique())
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    have = set(days)
    nxt = {}
    for d in days:
        try:
            i = cal.index(d)
        except ValueError:
            continue
        chain = []
        for k in range(1, 4):
            if i + k < len(cal) and cal[i + k] in have:
                chain.append(cal[i + k])
            else:
                break
        nxt[d] = chain
    s["nxt1"] = s.day.map(lambda d: nxt.get(d, [None] * 3)[0] if nxt.get(d) else None)
    s["nxt2"] = s.day.map(lambda d: nxt.get(d, [None, None, None])[1] if len(nxt.get(d, [])) > 1 else None)
    s["nxt3"] = s.day.map(lambda d: nxt.get(d, [None, None, None])[2] if len(nxt.get(d, [])) > 2 else None)
    s = s[s.nxt1.notna()].copy()
    cols = ["symbol", "prev_close", "limit_dn"] + \
           [f"{t}_{k}" for t in TIMES for k in
            (["mid"] + [f"bp{i}" for i in range(1, 6)] + [f"bv{i}" for i in range(1, 6)])]
    for k in (1, 2, 3):
        m = px[cols + ["day"]].rename(columns={"day": f"nxt{k}"})
        m = m.rename(columns={c: f"d{k}_{c}" for c in cols if c != "symbol"})
        s = s.merge(m, left_on=[f"nxt{k}", "symbol"], right_on=[f"nxt{k}", "symbol"],
                    how="left")
    return s


def frame_for(s, k):
    """Re-label d{k}_* columns to the plain names so bid_fill works."""
    cols = {}
    for t in TIMES:
        for c in ["mid"] + [f"bp{i}" for i in range(1, 6)] + [f"bv{i}" for i in range(1, 6)]:
            cols[f"{t}_{c}"] = s[f"d{k}_{t}_{c}"]
    return pd.DataFrame(cols, index=s.index)


def report(rows, label, base_col):
    d = rows["ret"] - rows[base_col]
    day = rows["day"]
    out = []
    for name, m in (("all", pd.Series(True, index=rows.index)),
                    ("dev", day < SPLIT), ("oos", day >= SPLIT)):
        sub = d[m]
        if len(sub) < 20:
            out.append(f"{name}:n={len(sub)}")
            continue
        sd = sub.std(ddof=1)
        t = sub.mean() / (sd / np.sqrt(len(sub))) if sd > 0 else np.nan
        out.append(f"{name} n={len(sub)} {sub.mean():+.2%} t={t:+.2f}")
    print(f"  {label:24s} " + " | ".join(out))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/out/routeb_v1")
    ap.add_argument("--delay", type=int, default=1)
    args = ap.parse_args()
    sig, px = load(args.out)
    print(f"[data] signals={len(sig)} px_rows={len(px)} days={px.day.nunique()}")
    s = attach(sig, px, args.delay)
    print(f"[data] usable signals={len(s)} with d+1 price={s['d1_0945_mid'].notna().sum()}")

    rows = pd.DataFrame({"day": s.day, "symbol": s.symbol})
    qty = s.entry_qty.to_numpy(dtype=float)
    enp = s.entry_np.to_numpy(dtype=float)
    rows["base"] = exit_ret(frame_for(s, 1), "0945", qty, enp)
    for t in TIMES:
        rows[t] = exit_ret(frame_for(s, 1), t, qty, enp)
    rows["T2_1500"] = exit_ret(frame_for(s, 2), "1500", qty, enp)
    rows["T3_1500"] = exit_ret(frame_for(s, 3), "1500", qty, enp)

    ok = np.isfinite(rows["base"])
    print(f"\n[baseline] next-day 09:45: n={ok.sum()} mean={rows.loc[ok,'base'].mean():+.2%} "
          f"median={rows.loc[ok,'base'].median():+.2%} hit={(rows.loc[ok,'base']>0).mean():.0%}")

    print("\n[exit time] difference vs 09:45 (paired; dev=2023-24, oos=2025)")
    for t in TIMES:
        mask = np.isfinite(rows[t]) & np.isfinite(rows["base"])
        report(rows[mask].assign(ret=rows.loc[mask, t]), f"next-day {t}", "base")
    for c in ("T2_1500", "T3_1500"):
        mask = np.isfinite(rows[c]) & np.isfinite(rows["base"])
        report(rows[mask].assign(ret=rows.loc[mask, c]), c, "base")

    print("\n[sell when market bad] exit = first check with breadth < thr, else last check of day+3")
    CHECKS = ["0945", "1000", "1030", "1100", "1330", "1400", "1450", "1500"]
    br = px.groupby("day").apply(
        lambda g: [float((g[f"{t}_mid"] > g.prev_close).mean()) for t in CHECKS])
    mat = {}
    for k in (1, 2, 3):
        f = frame_for(s, k)
        for t in CHECKS:
            mat[(k, t)] = exit_ret(f, t, qty, enp)
    for thr in (0.35, 0.40, 0.45, 0.50):
        bad = {}
        for d, vals in br.items():
            hit = np.where(np.asarray(vals) < thr)[0]
            bad[d] = int(hit[0]) if len(hit) else -1
        ret = np.full(len(s), np.nan)
        lvl = np.zeros(len(s), dtype=int)
        for k in (1, 2, 3):
            bi = s[f"nxt{k}"].map(bad).fillna(-1).astype(int).to_numpy()
            take = (lvl == 0) & (bi >= 0)
            if take.any():
                idx = np.where(take)[0]
                for ci, t in enumerate(CHECKS):
                    sel = idx[bi[idx] == ci]
                    ret[sel] = mat[(k, t)][sel]
                lvl[idx] = k
        # never turned bad: force exit at the last check of the last available day
        for k in (3, 2, 1):
            take = (lvl == 0) & s[f"nxt{k}"].notna().to_numpy()
            if take.any():
                ret[take] = mat[(k, "1500")][take]
                lvl[take] = k
        r = pd.DataFrame({"day": s.day, "symbol": s.symbol, "ret": ret, "lvl": lvl})
        mask = np.isfinite(r.ret) & np.isfinite(rows["base"])
        sub = r[mask]
        d = sub.ret - rows.loc[mask, "base"]
        j = pd.DataFrame({"day": sub.day, "diff": d})
        print(f"  breadth<{thr:.2f}".ljust(24) +
              f" n={len(j)} all {j['diff'].mean():+.2%} t={j['diff'].mean()/(j['diff'].std(ddof=1)/np.sqrt(len(j))):+.2f} | "
              f"dev {j.loc[j.day<SPLIT,'diff'].mean():+.2%} | oos {j.loc[j.day>=SPLIT,'diff'].mean():+.2%} | "
              f"exit d+1={np.mean(sub.lvl==1):.0%} d+2={np.mean(sub.lvl==2):.0%} d+3={np.mean(sub.lvl==3):.0%}")

    print("\n[entry delay] (exit fixed at next-day 09:45)")
    b = pd.DataFrame({"day": s.day, "symbol": s.symbol, "base": rows["base"].to_numpy()})
    for dl in (2, 3, 10, 20):
        a = attach(sig, px, dl)
        r = pd.DataFrame({"day": a.day, "symbol": a.symbol,
                          "ret": exit_ret(frame_for(a, 1), "0945",
                                          a.entry_qty.to_numpy(float),
                                          a.entry_np.to_numpy(float))})
        j = b.merge(r, on=["day", "symbol"], how="inner")
        j = j[np.isfinite(j.base) & np.isfinite(j.ret)]
        d = j.ret - j.base
        print(f"  buy t+{dl*3}s".ljust(26) +
              f" n={len(j)} all {d.mean():+.2%} t={d.mean()/(d.std(ddof=1)/np.sqrt(len(d))):+.2f} | "
              f"dev {d[j.day<SPLIT].mean():+.2%} | oos {d[j.day>=SPLIT].mean():+.2%}")

    print("\n[per-day signal count]")
    g = s.groupby("day").size().reindex(
        sorted(set(px.day.unique()) & set(s.day)), fill_value=0)
    print(f"  days_with_signals={g.size} median={g.median():.0f} p90={g.quantile(0.9):.0f} "
          f"max={g.max()}")
    print("  by year:", g.groupby(g.index.str[:4]).agg(["size", "median", "max"]).to_dict())

    rows.to_parquet(f"{args.out}/eval_rows.parquet", index=False)
    print(f"\n[out] {args.out}/eval_rows.parquet")


if __name__ == "__main__":
    main()
