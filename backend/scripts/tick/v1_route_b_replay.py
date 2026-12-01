#!/usr/bin/env python3
"""V1 Route-B sample replay (assumption-based, NOT strict V1).

Multi-day, sampled shards. All V1 numbers are fixed; missing inputs are
explicitly assumed:
- fees: commission 0.025% (min 5), stamp 0.05% sell, transfer 0.001%;
- market gate: breadth proxy from sampled symbols (no index-minute data);
- sector gate: OFF (no PIT sector membership);
- Route A: not run (no initial base positions);
- final untouched sample: not available (2025 L2 missing); this is development.

Route B: same candidate B + confirmation as the engine pilot; buy at t+3s with
50% visible ask depth; sell next trading day at 09:45 with 50% visible bid
depth; T+1; limit-up buy skip / limit-down sell carry; 2.5% per position,
max 12 positions, 1M cash.
"""
from __future__ import annotations

import glob
import os
import random
import time

import numpy as np
import pandas as pd

DAYS = ["20241021", "20241022", "20241023", "20241024", "20241025"]
SHARDS = [0, 1]  # fixed shards, all symbols inside; stable across days
SYMS_PER_SHARD = None
DELAY = 1
COST_COMM = 0.00025
COST_MIN = 5.0
COST_STAMP = 0.0005
COST_TRANSFER = 0.00001
INIT = 1_000_000.0
POS = 0.025
MAXPOS = 12
BASE = "/media/zbox/nas-toshiba/l2-warehouse/parquet"
DAILY = "/data/quantdb/1_kline_data/daily_unadjusted"


def sec_of_day(ms):
    h = ms // 10_000_000
    m = (ms // 100_000) % 100
    s = (ms // 1000) % 100
    return h * 3600 + m * 60 + s + (ms % 1000) / 1000.0


def limit_pct(sym):
    s = sym.split(".")[0]
    if s.startswith(("300", "301", "688", "689")):
        return 0.20
    if s.startswith(("4", "8", "92")):
        return 0.30
    return 0.10


def load_day(day, rng):
    frames = []
    for sh in SHARDS:
        sf = f"{BASE}/snapshot/date={day}/shard_{sh:03d}.parquet"
        tf = f"{BASE}/trades/date={day}/shard_{sh:03d}.parquet"
        if not (os.path.exists(sf) and os.path.exists(tf)):
            continue
        s = pd.read_parquet(sf, columns=(
            ["wd_code", "time_ms", "成交价", "当日累计成交量", "当日成交额"]
            + [f"申买价{i}" for i in range(1, 6)]
            + [f"申卖价{i}" for i in range(1, 6)]
            + [f"申买量{i}" for i in range(1, 6)]
            + [f"申卖量{i}" for i in range(1, 6)]))
        syms = sorted(s.wd_code.dropna().unique())
        if SYMS_PER_SHARD is not None and len(syms) > SYMS_PER_SHARD:
            syms = rng.sample(syms, SYMS_PER_SHARD)
        keep = set(syms)
        s = s[s.wd_code.isin(keep)].copy()
        s["sec"] = s.time_ms.map(sec_of_day)
        s = s[((s.sec >= 9.5 * 3600) & (s.sec <= 11.5 * 3600)) |
              ((s.sec >= 13 * 3600) & (s.sec <= 15 * 3600))]
        for c in [f"申买价{i}" for i in range(1, 6)] + [f"申卖价{i}" for i in range(1, 6)]:
            s[c] = s[c] / 10000.0
        s = s[(s["申买价1"] > 0) & (s["申卖价1"] > 0)]
        s["bucket"] = (s.sec // 3).astype(int)
        s = s.sort_values(["wd_code", "bucket"], kind="mergesort").drop_duplicates(
            ["wd_code", "bucket"], keep="last")
        s["mid"] = (s["申买价1"] + s["申卖价1"]) / 2
        s["spread"] = (s["申卖价1"] - s["申买价1"]) / s.mid
        s["imb1"] = ((s["申买量1"].fillna(0) - s["申卖量1"].fillna(0)) /
                     (s["申买量1"].fillna(0) + s["申卖量1"].fillna(0) + 1e-9))
        s["ask5"] = s[[f"申卖量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)
        s["bid5"] = s[[f"申买量{i}" for i in range(1, 6)]].fillna(0).sum(axis=1)

        t = pd.read_parquet(tf, columns=["wd_code", "time_ms", "price_yuan",
                                         "qty", "dir", "is_valid"])
        t = t[t.wd_code.isin(keep) & t.is_valid & t.dir.isin(["B", "S"])].copy()
        t["sec"] = t.time_ms.map(sec_of_day)
        t = t[((t.sec >= 9.5 * 3600) & (t.sec <= 11.5 * 3600)) |
              ((t.sec >= 13 * 3600) & (t.sec <= 15 * 3600))]
        t["bucket"] = (t.sec // 3).astype(int)
        t["amt"] = t.price_yuan * t.qty
        t["buy"] = t.dir.eq("B")
        t["bamt"] = t.amt.where(t.buy, 0.0)
        t["samt"] = t.amt.where(~t.buy, 0.0)
        ta = t.groupby(["wd_code", "bucket"], sort=False).agg(
            bamt=("bamt", "sum"), samt=("samt", "sum")).reset_index()
        s = s.merge(ta, on=["wd_code", "bucket"], how="left")
        s["bamt"] = s.bamt.fillna(0.0); s["samt"] = s.samt.fillna(0.0)
        g = s.groupby("wd_code", sort=False)
        s["bamt"] = g["bamt"].shift(1).fillna(0.0)
        s["samt"] = g["samt"].shift(1).fillna(0.0)
        g = s.groupby("wd_code", sort=False)
        for n, name in ((5, "F15"), (20, "F60")):
            b = g["bamt"].transform(lambda x, n=n: x.rolling(n, min_periods=1).sum())
            a = g["samt"].transform(lambda x, n=n: x.rolling(n, min_periods=1).sum())
            s[name] = (b - a) / (b + a + 1e-9)
        s["ret5m"] = g["mid"].pct_change(100)
        s["low30"] = g["mid"].transform(lambda x: x.rolling(600, min_periods=100).min())
        s["high30s"] = g["mid"].transform(
            lambda x: x.rolling(10, min_periods=5).max().shift(1))
        s["amt5m"] = g["bamt"].transform(lambda x: x.rolling(100, min_periods=1).sum()) + \
                     g["samt"].transform(lambda x: x.rolling(100, min_periods=1).sum())
        s["amt5m_prev"] = g["amt5m"].shift(100)
        s["spread_pct"] = g["spread"].transform(
            lambda x: x.rolling(400, min_periods=50).rank(pct=True))
        s["activity"] = s.amt5m / (g["amt5m"].transform(
            lambda x: x.rolling(1200, min_periods=200).mean()) + 1e-9)
        s["day"] = day
        frames.append(s)
    if not frames:
        return None
    return pd.concat(frames, ignore_index=True)


def load_daily_history(end_day, symbols):
    """Daily context for all days <= end_day, computed once.

    Same columns and same start anchor (20180101) as the original per-day
    reader; ma20/ma60 only look backwards, so precomputing on the full
    history and slicing at `prev` is identical to recomputing per call.
    """
    frames = []
    for p in sorted(glob.glob(f"{DAILY}/dt=*")):
        d = os.path.basename(p).split("=")[1]
        if not ("20180101" <= d <= end_day):
            continue
        f = p + "/data.parquet"
        if not os.path.exists(f):
            continue
        x = pd.read_parquet(f, columns=["symbol", "close", "high", "low"])
        x = x[x.symbol.isin(symbols)]
        if len(x):
            x["day"] = d
            frames.append(x)
    if not frames:
        return pd.DataFrame(
            columns=["symbol", "close", "day", "ma20", "ma60", "ma20_prev5"])
    p = pd.concat(frames, ignore_index=True).sort_values(
        ["symbol", "day"], kind="mergesort")
    g = p.groupby("symbol", sort=False)
    p["ma20"] = g["close"].transform(lambda x: x.rolling(20, min_periods=20).mean())
    p["ma60"] = g["close"].transform(lambda x: x.rolling(60, min_periods=60).mean())
    p["ma20_prev5"] = g["ma20"].shift(5)
    return p


def daily_ctx(hist, prev):
    last = hist[hist.day == prev].set_index("symbol").copy()
    last["prev_close"] = last["close"]
    return last


def shard_symbols():
    """Union of symbols present in the configured shards across all days."""
    syms = set()
    for day in DAYS:
        for sh in SHARDS:
            sf = f"{BASE}/snapshot/date={day}/shard_{sh:03d}.parquet"
            if not os.path.exists(sf):
                continue
            syms |= set(pd.read_parquet(sf, columns=["wd_code"]).wd_code
                        .dropna().unique())
    return syms


def main():
    t0 = time.time()
    out_dir = os.environ.get("ROUTE_B_OUT", "/tmp/route_b_out")
    os.makedirs(out_dir, exist_ok=True)
    rng = random.Random(41)
    cal = pd.read_parquet(
        "/data/quantdb/2_base_sector/trading_calendar/trading_days.parquet")
    cal = sorted(str(x) for x in cal[cal.IsTradingDay == 1].TradingDate.tolist())
    hist_end = cal[cal.index(DAYS[-1]) - 1]
    syms_all = shard_symbols()
    hist = load_daily_history(hist_end, syms_all)
    print(f"[prep] shard_symbols={len(syms_all)} hist_rows={len(hist)} "
          f"hist_end={hist_end} t={time.time()-t0:.0f}s", flush=True)
    cash = INIT
    pos = {}
    eq_rows = []
    trades = []
    buys = []
    unfilled = 0
    partial_sells = 0
    for day in DAYS:
        t_day = time.time()
        s = load_day(day, rng)
        if s is None:
            continue
        prev = cal[cal.index(day) - 1]
        ctx = daily_ctx(hist, prev)
        s = s.merge(ctx[["ma20", "ma60", "ma20_prev5", "prev_close"]],
                    left_on="wd_code", right_index=True, how="left")
        # market breadth proxy at each bucket (sampled universe)
        br = s.groupby("bucket").apply(
            lambda x: float((x.mid > x.prev_close).mean())).rename("up_ratio").reset_index()
        s = s.merge(br, on="bucket", how="left")
        # price limits for buy/sell
        s["pct"] = s.wd_code.map(limit_pct)
        s["limit_up"] = (s.prev_close * (1 + s.pct)).round(2)
        s["limit_dn"] = (s.prev_close * (1 - s.pct)).round(2)
        # exits at 09:45 for positions from prior day
        tb = int(9.75 * 3600 // 3)
        exits = s[s.bucket == tb]
        for sym in list(pos.keys()):
            due = pos[sym]["exit_day"]
            if due and due > day:  # not yet due (or already sold); "" = last-day buy
                continue
            q = s[(s.wd_code == sym) & (s.bucket >= tb)].sort_values("bucket").head(1)
            if q.empty:
                continue
            q = q.iloc[0]
            if not np.isfinite(q["申买价1"]) or q["申买价1"] <= 0:
                continue
            if q["申买价1"] <= q.limit_dn + 0.005:
                continue
            px_levels = [q[f"申买价{i}"] for i in range(1, 6)]
            vol_levels = [q[f"申买量{i}"] * 0.5 for i in range(1, 6)]
            p = pos[sym]
            qty = p["qty"]; cost = 0.0; done = 0.0
            for px, v in zip(px_levels, vol_levels):
                if not np.isfinite(px) or px <= 0 or v <= 0:
                    continue
                take = min(v, qty - done)
                if take <= 0:
                    break
                done += take; cost += take * px
            if done <= 0:
                continue
            proceeds = cost
            fee = max(proceeds * COST_COMM, COST_MIN) + proceeds * COST_STAMP + \
                  proceeds * COST_TRANSFER
            cash += proceeds - fee
            trades.append({"day": day, "symbol": sym, "qty": done,
                           "entry": p["entry"], "exit": cost / done,
                           "ret": cost / done / p["entry"] - 1,
                           "fee": fee})
            remainder = qty - done
            if remainder > 1e-9:
                # depth ran out: carry the tail and retry on the next bar/day
                pos[sym] = {**p, "qty": remainder}
                partial_sells += 1
            else:
                del pos[sym]
        # candidate B + confirmation
        up_ok = s.up_ratio >= 0.55
        s["b_ok"] = ((s.mid > s.ma60) & (s.ma20 > s.ma20_prev5) &
                     (s.ret5m < 0) & (s.mid > s.low30) &
                     (s.amt5m <= 0.8 * s.amt5m_prev) & up_ok)
        s["f15_2"] = s.groupby("wd_code", sort=False)["F15"].transform(
            lambda x: x.rolling(2, min_periods=2).apply(lambda y: (y >= 0.2).all()))
        s["imb_2"] = s.groupby("wd_code", sort=False)["imb1"].transform(
            lambda x: x.rolling(2, min_periods=2).apply(lambda y: (y >= 0.1).all()))
        s["confirm"] = (s.b_ok & (s.f15_2 > 0) & (s.F60 > 0) &
                        (s.imb_2 > 0) & (s.mid > s.high30s) &
                        (s.activity >= 1) & (s.spread_pct <= 0.75) &
                        (s.ask5 > 0))
        sig = s[s.confirm]
        snap = s.set_index(["wd_code", "bucket"])
        for _, r in sig.sort_values("bucket").iterrows():
            if r.wd_code in pos or len(pos) >= MAXPOS:
                continue
            key = (r.wd_code, int(r.bucket) + DELAY)
            if key not in snap.index:
                unfilled += 1; continue
            q = snap.loc[key]
            if isinstance(q, pd.DataFrame):
                q = q.iloc[-1]
            if q["申卖价1"] >= q.limit_up - 0.005:
                unfilled += 1; continue
            px_levels = [q[f"申卖价{i}"] for i in range(1, 6)]
            vol_levels = [q[f"申卖量{i}"] * 0.5 for i in range(1, 6)]
            budget = min(cash, INIT * POS)
            qty = 0.0; cost = 0.0
            for px, v in zip(px_levels, vol_levels):
                if not np.isfinite(px) or px <= 0 or v <= 0:
                    continue
                take = min(v, (budget - cost) / px)
                if take <= 0:
                    break
                qty += take; cost += take * px
            if qty <= 0:
                unfilled += 1; continue
            fee = max(cost * COST_COMM, COST_MIN) + cost * COST_TRANSFER
            if cost + fee > cash:
                unfilled += 1; continue
            cash -= cost + fee
            pos[r.wd_code] = {"qty": qty, "entry": cost / qty,
                              "exit_day": DAYS[DAYS.index(day) + 1]
                              if day != DAYS[-1] else ""}
            buys.append({"day": day, "symbol": r.wd_code, "bucket": int(r.bucket),
                         "qty": qty, "price": cost / qty, "notional": cost,
                         "fee": fee})
        # mark
        last = s[s.bucket == s.bucket.max()]
        mv = 0.0
        for sym, p in pos.items():
            q = last[last.wd_code == sym]
            mv += p["qty"] * (q.mid.iloc[0] if len(q) else p["entry"])
        eq_rows.append((day, cash + mv))
        pd.DataFrame(trades).to_csv(f"{out_dir}/trades.csv", index=False)
        pd.DataFrame(buys).to_csv(f"{out_dir}/buys.csv", index=False)
        pd.DataFrame(eq_rows, columns=["day", "equity"]).to_csv(
            f"{out_dir}/equity.csv", index=False)
        print(f"[{day}] signals={len(sig)} fills_total={len(trades)} "
              f"pos={len(pos)} cash={cash:,.0f} eq={cash+mv:,.0f} "
              f"day_t={time.time()-t_day:.0f}s total_t={time.time()-t0:.0f}s",
              flush=True)
    eq = pd.DataFrame(eq_rows, columns=["day", "equity"])
    tr = pd.DataFrame(trades)
    bx = pd.DataFrame(buys)
    bought = float(bx.notional.sum()) if len(bx) else 0.0
    buy_fee = float(bx.fee.sum()) if len(bx) else 0.0
    sold = float((tr.qty * tr.exit).sum()) if len(tr) else 0.0
    sell_fee = float(tr.fee.sum()) if len(tr) else 0.0
    open_mv = sum(p["qty"] * p["entry"] for p in pos.values())
    rebuilt = INIT - bought - buy_fee + sold - sell_fee
    print(f"\n[recon] buys={len(bx)} bought={bought:,.0f} buy_fee={buy_fee:,.0f} "
          f"sells={len(tr)} sold={sold:,.0f} sell_fee={sell_fee:,.0f} "
          f"open_pos={len(pos)} open_mv@entry={open_mv:,.0f} "
          f"cash_rebuilt={rebuilt:,.2f} cash={cash:,.2f} "
          f"diff={rebuilt - cash:,.4f} partial_sells={partial_sells}")
    print(f"\n[account] end={eq.equity.iloc[-1]:,.0f} "
          f"ret={eq.equity.iloc[-1]/INIT-1:+.2%} "
          f"dd={(eq.equity/eq.equity.cummax()-1).min():.2%} trades={len(tr)} "
          f"unfilled={unfilled} open_pos={len(pos)}")
    if len(tr):
        print(f"per-trade: mean={tr.ret.mean():+.2%} median={tr.ret.median():+.2%} "
              f"hit={(tr.ret>0).mean():.0%} fees={tr.fee.sum():,.0f} "
              f"gross={((tr.exit/tr.entry-1)*tr.qty*tr.entry).sum():,.0f}")
        print(tr.groupby("day").agg(n=("ret", "size"), mean=("ret", "mean"),
                                    hit=("ret", lambda x: (x > 0).mean()),
                                    fee=("fee", "sum")).to_string())
    print(f"[out] {out_dir}/trades.csv {out_dir}/equity.csv "
          f"total_t={time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
