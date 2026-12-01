"""Stage 4: ST-onset event study (full price universe, no financial survivorship).

Events: first ST day per symbol from st_pit (2016-01-04..2026-10-21).
Returns: next-day open entry, T+20/60/120/250 close exit; if the symbol stops
trading before the horizon, use the last available close and flag truncation.
Benchmark: equal-weight all symbols with a valid return on the same entry date.

Read-only.
"""

from __future__ import annotations

import json
import os

import duckdb
import numpy as np
import pandas as pd

PRICE_GLOB = "/data/quantdb/1_kline_data/daily_backward/dt=*/data.parquet"
DELISTED_GLOB = "/data/quantdb/1_kline_data/daily_backward_delisted/dt=*/data.parquet"
ST_PIT = "/data/quantdb/2_base_sector/st_pit/st_pit.parquet"
OUT_DIR = "/data/tdx_risk_screen_out"
HORIZONS = (20, 60, 120, 250)


def load_st_events() -> pd.DataFrame:
    st = pd.read_parquet(ST_PIT)
    st["time"] = pd.to_datetime(st["time"].astype(str), format="%Y%m%d", errors="coerce")
    st = st[st["is_st"].astype(bool)].sort_values(["symbol", "time"])
    first = st.groupby("symbol", as_index=False)["time"].min().rename(columns={"time": "first_st"})
    return first.dropna()


def load_prices() -> pd.DataFrame:
    con = duckdb.connect()
    q = f"""
        SELECT symbol, time, open, close
        FROM read_parquet('{PRICE_GLOB}', hive_partitioning=1)
        WHERE time >= DATE '2015-06-01'
    """
    df = con.execute(q).df()
    q2 = f"""
        SELECT symbol, time, open, close
        FROM read_parquet('{DELISTED_GLOB}', hive_partitioning=1)
        WHERE time >= DATE '2015-06-01'
    """
    df = pd.concat([df, con.execute(q2).df()], ignore_index=True)
    df["time"] = pd.to_datetime(df["time"])
    return df.drop_duplicates(["symbol", "time"]).sort_values(["symbol", "time"]).reset_index(drop=True)


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    events = load_st_events()
    print("ST events", len(events), events.first_st.min(), events.first_st.max())
    print(events.groupby(events.first_st.dt.year).size().to_string())

    print("loading prices ...")
    px = load_prices()
    print("price rows", len(px), "symbols", px.symbol.nunique(), px.time.min(), px.time.max())
    by_symbol = {s: g.reset_index(drop=True) for s, g in px.groupby("symbol")}
    data_end = px["time"].max()

    rows = []
    for _, ev in events.iterrows():
        g = by_symbol.get(ev.symbol)
        rec = {"symbol": ev.symbol, "first_st": ev.first_st}
        if g is None:
            rows.append(rec)
            continue
        pos = int(np.searchsorted(g["time"].values, np.datetime64(ev.first_st), side="left"))
        if pos >= len(g):
            rows.append(rec)
            continue
        # pre-onset 60d return: close 60 bars before -> close on first ST day
        pre = g.iloc[max(0, pos - 60)]
        rec["pre60"] = g.iloc[pos]["close"] / pre["close"] - 1.0 if pos >= 60 else np.nan
        # entry next trading day open
        if pos + 1 >= len(g):
            rows.append(rec)
            continue
        entry = g.iloc[pos + 1]
        rec["entry_date"] = entry["time"]
        rec["entry_open"] = entry["open"]
        last_close = g.iloc[-1]["close"]
        last_date = g.iloc[-1]["time"]
        for h in HORIZONS:
            j = pos + 1 + h
            if j < len(g):
                rec[f"r{h}"] = g.iloc[j]["close"] / entry["open"] - 1.0
                rec[f"trunc{h}"] = False
            else:
                # stopped trading before horizon: mark-to-last
                rec[f"r{h}"] = last_close / entry["open"] - 1.0
                rec[f"trunc{h}"] = True
        rec["last_price_date"] = last_date
        rec["delist_24m"] = bool(last_date <= ev.first_st + pd.Timedelta(days=730) and last_date <= data_end - pd.Timedelta(days=30))
        rows.append(rec)
    ev = pd.DataFrame(rows)
    print("event outcomes built", len(ev), "with entry", ev.entry_date.notna().sum())

    # Benchmark: equal-weight return per entry date, computed from the full price panel.
    # Build per-symbol forward returns for entry dates only via group iteration.
    entry_dates = set(ev["entry_date"].dropna().unique())
    bench_rows = []
    for s, g in by_symbol.items():
        times = g["time"].values
        if len(g) < 2:
            continue
        for ed in entry_dates:
            # find first bar at/after entry date; entry date is already a trading day for the event symbol
            pos = int(np.searchsorted(times, np.datetime64(ed), side="left"))
            if pos >= len(g):
                continue
            entry_open = g.iloc[pos]["open"]
            rec = {"entry_date": ed, "symbol": s}
            for h in HORIZONS:
                j = pos + h
                rec[f"b{h}"] = g.iloc[j]["close"] / entry_open - 1.0 if j < len(g) else np.nan
            bench_rows.append(rec)
    bench = pd.DataFrame(bench_rows)
    print("benchmark rows", len(bench))
    bm = bench.groupby("entry_date").agg(**{f"bm{h}": (f"b{h}", "mean") for h in HORIZONS},
                                          n=("symbol", "size"))
    ev = ev.merge(bm, left_on="entry_date", right_index=True, how="left")

    out = []
    for h in HORIZONS:
        col = f"r{h}"
        sub = ev.dropna(subset=[col])
        x = sub[col]
        exc = (sub[col] - sub[f"bm{h}"]).dropna()
        out.append({
            "horizon": f"T+{h}",
            "n": len(x),
            "mean": x.mean(),
            "median": x.median(),
            "win": (x > 0).mean(),
            "lt_minus30": (x < -0.30).mean(),
            "excess_vs_ew": exc.mean(),
            "excess_t": exc.mean() / exc.std(ddof=1) * np.sqrt(len(exc)) if len(exc) > 2 else np.nan,
            "truncated": sub[f"trunc{h}"].mean(),
            "delist_24m": sub["delist_24m"].mean(),
        })
    res = pd.DataFrame(out)
    print("\n=== ST onset outcomes (first ST day, entry next open) ===")
    print(res.round(4).to_string(index=False))

    # by year of onset
    ev["year"] = ev["first_st"].dt.year
    yearly = ev.groupby("year").agg(n=("symbol", "size"), r250=("r250", "mean"), med250=("r250", "median"),
                                   excess250=("r250", "mean"), delist=("delist_24m", "mean"),
                                   pre60=("pre60", "mean")).reset_index()
    # recompute excess by year properly
    yearly["excess250"] = ev.dropna(subset=["r250"]).groupby("year").apply(
        lambda g: (g["r250"] - g["bm250"]).mean(), include_groups=False).values
    print("\n=== by onset year ===")
    print(yearly.round(4).to_string(index=False))

    # pre-onset return
    print("\npre60 mean/median", ev.pre60.mean(), ev.pre60.median(), "negative rate", (ev.pre60 < 0).mean())

    ev.to_parquet(os.path.join(OUT_DIR, "st_onset.parquet"), index=False)
    with open(os.path.join(OUT_DIR, "st_onset_summary.json"), "w", encoding="utf-8") as fh:
        json.dump({"overall": res.round(6).to_dict(orient="records"),
                   "yearly": yearly.round(6).to_dict(orient="records"),
                   "pre60": {"mean": float(ev.pre60.mean()), "median": float(ev.pre60.median()),
                             "negative_rate": float((ev.pre60 < 0).mean())}},
                  fh, ensure_ascii=False, indent=2, default=str)


if __name__ == "__main__":
    main()
