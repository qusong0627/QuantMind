"""Stage 3: long-history validation of the fundamental/delisting-risk legs.

Reconstructs from local PIT financials:
  - 连亏三年 (three consecutive annual losses)
  - 低营收 (annual revenue below the formula's board-specific thresholds)
  - negative equity
Then measures forward 1y returns, ST transition within 12 months, and
disappearance/delisting within 24 months.

Read-only. Uses:
  /data/quantdb/3_financial_data/income/*.parquet
  /data/quantdb/3_financial_data/balance/*.parquet
  /data/quantdb/2_base_sector/st_history.parquet
  /data/quantdb/1_kline_data/daily_backward{,_delisted}
"""

from __future__ import annotations

import glob
import json
import os
from collections import defaultdict

import duckdb
import numpy as np
import pandas as pd

INCOME_GLOB = "/data/quantdb/3_financial_data/income/*.parquet"
BALANCE_GLOB = "/data/quantdb/3_financial_data/balance/*.parquet"
ST_HISTORY = "/data/quantdb/2_base_sector/st_history.parquet"
PRICE_GLOB = "/data/quantdb/1_kline_data/daily_backward/dt=*/data.parquet"
DELISTED_GLOB = "/data/quantdb/1_kline_data/daily_backward_delisted/dt=*/data.parquet"
OUT_DIR = "/data/tdx_risk_screen_out"


def board_of(symbol: str) -> str:
    code = symbol.split(".")[0]
    if code.startswith(("300", "301")):
        return "chinext"
    if code.startswith("688"):
        return "star"
    if code.startswith(("8", "4", "92")):
        return "bse"
    return "main"


def load_annual_financials() -> pd.DataFrame:
    inc = pd.read_parquet(glob.glob(INCOME_GLOB), columns=["Symbol", "m_timetag", "m_anntime", "revenue",
                                                         "net_profit_excl_min_int_inc"])
    inc = inc.rename(columns={"Symbol": "symbol", "net_profit_excl_min_int_inc": "net_profit"})
    inc["period"] = inc["m_timetag"].astype(str)
    inc = inc[inc["period"].str.endswith("1231")].copy()
    inc["year"] = inc["period"].str[:4].astype(int)
    inc["ann_date"] = pd.to_datetime(inc["m_anntime"].astype(str), format="%Y%m%d", errors="coerce")
    # first announcement only (PIT); if duplicated, keep earliest
    inc = inc.sort_values(["symbol", "year", "ann_date"]).drop_duplicates(["symbol", "year"], keep="first")
    inc = inc.dropna(subset=["ann_date", "revenue", "net_profit"])

    bal = pd.read_parquet(glob.glob(BALANCE_GLOB), columns=["Symbol", "m_timetag", "tot_assets", "tot_liab",
                                                           "total_equity"])
    bal = bal.rename(columns={"Symbol": "symbol"})
    bal["period"] = bal["m_timetag"].astype(str)
    bal = bal[bal["period"].str.endswith("1231")].copy()
    bal["year"] = bal["period"].str[:4].astype(int)
    bal = bal.drop_duplicates(["symbol", "year"], keep="last")
    df = inc.merge(bal[["symbol", "year", "tot_assets", "tot_liab", "total_equity"]], on=["symbol", "year"], how="left")
    df["board"] = df["symbol"].map(board_of)
    return df.sort_values(["symbol", "year"]).reset_index(drop=True)


def add_three_year_flags(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["loss"] = df["net_profit"] < 0
    grp = df.groupby("symbol")["loss"]
    # shift within symbol after sorting by year
    df["loss_lag1"] = grp.shift(1)
    df["loss_lag2"] = grp.shift(2)
    df["three_year_loss"] = df["loss"] & df["loss_lag1"].fillna(False) & df["loss_lag2"].fillna(False)
    # revenue thresholds — formula as written (万元 -> 元)
    th = np.where(df["board"] == "chinext", 40000 * 1e4, 18000 * 1e4)
    df["low_rev_formula"] = df["revenue"] < th
    # official current delisting threshold (sensitivity): main 3亿, chinext/star 1亿
    th2 = np.where(df["board"].isin(["chinext", "star"]), 1e8, 3e8)
    df["low_rev_official"] = df["revenue"] < th2
    df["neg_equity"] = df["total_equity"] < 0
    df["debt_ratio"] = df["tot_liab"] / df["tot_assets"].replace(0, np.nan)
    df["high_debt"] = df["debt_ratio"] > 0.8
    return df


def load_trading_calendar() -> np.ndarray:
    con = duckdb.connect()
    q = f"SELECT DISTINCT time FROM read_parquet('{PRICE_GLOB}', hive_partitioning=1) ORDER BY time"
    cal = con.execute(q).df()["time"].values
    return cal


def load_price_lookup() -> dict[str, pd.DataFrame]:
    con = duckdb.connect()
    q = f"SELECT symbol, time, open, close FROM read_parquet('{PRICE_GLOB}', hive_partitioning=1)"
    df = con.execute(q).df()
    try:
        q2 = f"SELECT symbol, time, open, close FROM read_parquet('{DELISTED_GLOB}', hive_partitioning=1)"
        df = pd.concat([df, con.execute(q2).df()], ignore_index=True)
    except Exception as exc:  # noqa: BLE001
        print("delisted load skipped", exc)
    df["time"] = pd.to_datetime(df["time"])
    df = df.drop_duplicates(["symbol", "time"]).sort_values(["symbol", "time"])
    return {s: g.reset_index(drop=True) for s, g in df.groupby("symbol")}


def load_st_history() -> pd.DataFrame:
    st = pd.read_parquet(ST_HISTORY, columns=["symbol", "date", "is_st"])
    st["date"] = pd.to_datetime(st["date"])
    st = st[st["is_st"].astype(int) == 1]
    return st.sort_values(["symbol", "date"]).reset_index(drop=True)


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    print("loading annual financials ...")
    fin = add_three_year_flags(load_annual_financials())
    print("annual rows", len(fin), "symbols", fin.symbol.nunique(), "years", fin.year.min(), fin.year.max())
    print(fin.groupby("year").size().tail(15).to_string())
    for c in ["three_year_loss", "low_rev_formula", "low_rev_official", "neg_equity", "high_debt"]:
        print(c, int(fin[c].fillna(False).sum()))

    print("loading calendar and prices ...")
    cal = load_trading_calendar()
    cal = pd.to_datetime(cal)
    prices = load_price_lookup()
    print("symbols with prices", len(prices))

    print("loading ST history ...")
    st = load_st_history()
    st_by_symbol = {s: g["date"].values for s, g in st.groupby("symbol")}
    print("ST symbols", len(st_by_symbol))

    # signal date = first trading day after annual announcement
    fin = fin[fin["ann_date"] >= pd.Timestamp("2010-01-01")].copy()
    fin["signal_date"] = pd.to_datetime(
        [cal[np.searchsorted(cal.values, np.datetime64(d), side="right")]
         if np.searchsorted(cal.values, np.datetime64(d), side="right") < len(cal) else pd.NaT
         for d in fin["ann_date"]]
    )
    fin = fin.dropna(subset=["signal_date"])
    print("signals", len(fin), fin.signal_date.min(), fin.signal_date.max())

    # forward 250-trading-day return per signal
    rows = []
    for _, r in fin.iterrows():
        g = prices.get(r.symbol)
        if g is None or len(g) < 30:
            continue
        pos = int(np.searchsorted(g["time"].values, np.datetime64(r.signal_date), side="left"))
        if pos >= len(g):
            continue
        entry = g.iloc[pos]
        j = pos + 250
        ret = (g.iloc[j]["close"] / entry["open"] - 1.0) if j < len(g) else np.nan
        # additionally, 120d
        j2 = pos + 120
        ret120 = (g.iloc[j2]["close"] / entry["open"] - 1.0) if j2 < len(g) else np.nan
        rows.append({"idx": r.name, "fwd250": ret, "fwd120": ret120, "entry_date": entry["time"]})
    fwd = pd.DataFrame(rows).set_index("idx")
    fin = fin.join(fwd, how="left")

    # ST within 12 months
    st_flags = []
    for _, r in fin.iterrows():
        arr = st_by_symbol.get(r.symbol)
        if arr is None:
            st_flags.append(False)
        else:
            lo = np.datetime64(r.signal_date)
            hi = np.datetime64(r.signal_date + pd.Timedelta(days=365))
            st_flags.append(bool(((arr >= lo) & (arr <= hi)).any()))
    fin["st_12m"] = st_flags

    # delisting / disappearance within 24 months: last observable price date
    last_dates = {s: g["time"].max() for s, g in prices.items()}
    fin["last_price_date"] = fin["symbol"].map(last_dates)
    fin["delist_24m"] = fin.apply(
        lambda r: bool(pd.notna(r["last_price_date"]) and r["last_price_date"] <= r["signal_date"] + pd.Timedelta(days=730)),
        axis=1,
    )

    # report cohorts
    fin["flag_any"] = fin[["three_year_loss", "low_rev_formula", "neg_equity"]].any(axis=1)
    fin["flag_any_official"] = fin[["three_year_loss", "low_rev_official", "neg_equity"]].any(axis=1)
    fin["year_bucket"] = pd.cut(fin["year"], [2009, 2015, 2019, 2022, 2026], labels=["2010-2015", "2016-2019", "2020-2022", "2023-2025"])

    def summarize(col: str, ret: str = "fwd250") -> pd.DataFrame:
        d = fin.dropna(subset=[ret])
        out = []
        for name, g in d.groupby(col):
            out.append({
                "flag": name, "n": len(g), "mean": g[ret].mean(), "median": g[ret].median(),
                "win": (g[ret] > 0).mean(), "lt_minus30": (g[ret] < -0.30).mean(),
                "st_12m": g["st_12m"].mean(), "delist_24m": g["delist_24m"].mean(),
            })
        return pd.DataFrame(out)

    result = {}
    print("\n=== annual cohort outcomes by flag (fwd250) ===")
    for col in ["three_year_loss", "low_rev_formula", "low_rev_official", "neg_equity", "flag_any", "flag_any_official"]:
        t = summarize(col)
        print(f"--- {col}")
        print(t.round(4).to_string(index=False))
        result[col] = t.round(6).to_dict(orient="records")

    # 连亏三年 x 低营收 combo
    fin["combo"] = fin["three_year_loss"].fillna(False) & fin["low_rev_formula"].fillna(False)
    print("--- three_year_loss & low_rev_formula")
    print(summarize("combo").round(4).to_string(index=False))

    # yearly
    print("\n=== yearly flag_any outcomes ===")
    y = fin.dropna(subset=["fwd250"]).groupby(["year", "flag_any"]).agg(
        n=("symbol", "size"), mean=("fwd250", "mean"), st_12m=("st_12m", "mean"),
        delist_24m=("delist_24m", "mean")).reset_index()
    print(y.round(4).to_string(index=False))

    # save full panel (without price frames)
    fin.to_parquet(os.path.join(OUT_DIR, "annual_flags.parquet"), index=False)
    with open(os.path.join(OUT_DIR, "annual_flags_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)


if __name__ == "__main__":
    main()
