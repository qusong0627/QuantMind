"""Stage 2: SafeValue predictive power with ST / size controls.

Loads stage-1 parquet outputs. Read-only.
"""

from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd
from scipy import stats

OUT_DIR = "/data/tdx_risk_screen_out"
DETAIL = "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet"


def load_base() -> pd.DataFrame:
    panel = pd.read_parquet(os.path.join(OUT_DIR, "safevalue_panel.parquet"))
    fwd = pd.read_parquet(os.path.join(OUT_DIR, "forward_returns.parquet"))
    df = panel.merge(fwd, left_on=["date", "symbol"], right_on=["signal_date", "symbol"], how="inner")
    detail = pd.read_parquet(DETAIL, columns=["Symbol", "Name", "IsSTGP", "Zsz", "J_yysy", "J_jly", "J_jzc"])
    detail = detail.rename(columns={"Symbol": "symbol"})
    for c in ["IsSTGP", "Zsz", "J_yysy", "J_jly", "J_jzc"]:
        detail[c] = pd.to_numeric(detail[c], errors="coerce")
    df = df.merge(detail, on="symbol", how="left")
    df["is_st"] = df["IsSTGP"].fillna(0).astype(int) == 1
    df["group"] = np.select(
        [df["is_st"] & (df["safe_value"] < 50), ~df["is_st"] & (df["safe_value"] < 50), df["is_st"]],
        ["ST_low", "nonST_low", "ST_other"],
        default="nonST_ok",
    )
    # size quintile as of the snapshot (current market cap; rank once per symbol)
    mv = df.drop_duplicates("symbol")[["symbol", "Zsz"]].dropna()
    mv["size_q"] = pd.qcut(mv["Zsz"], 5, labels=False, duplicates="drop")
    df = df.merge(mv[["symbol", "size_q"]], on="symbol", how="left")
    return df


def time_series_test(df: pd.DataFrame, group_col: str, ret_col: str) -> pd.DataFrame:
    rows = []
    for d, g in df.dropna(subset=[ret_col]).groupby("date"):
        means = g.groupby(group_col)[ret_col].mean()
        for name, val in means.items():
            rows.append({"date": d, "group": name, "ret": val})
    ts = pd.DataFrame(rows)
    out = []
    for name, g in ts.groupby("group"):
        x = g["ret"].dropna()
        t, p = stats.ttest_1samp(x, 0) if len(x) > 2 else (np.nan, np.nan)
        out.append(
            {
                "group": name,
                "n_dates": len(x),
                "mean": x.mean(),
                "median": x.median(),
                "std": x.std(),
                "t": t,
                "p": p,
                "positive_dates": (x > 0).mean(),
            }
        )
    return pd.DataFrame(out).sort_values("mean")


def excess_vs_size(df: pd.DataFrame, ret_col: str) -> pd.DataFrame:
    rows = []
    for (d, q), g in df.dropna(subset=[ret_col, "size_q"]).groupby(["date", "size_q"]):
        bench = g[ret_col].mean()
        for name, gb in g.groupby("group"):
            rows.append({"date": d, "size_q": q, "group": name, "excess": gb[ret_col].mean() - bench, "n": len(gb)})
    ex = pd.DataFrame(rows)
    out = []
    for name, g in ex.groupby("group"):
        x = g["excess"].dropna()
        t, p = stats.ttest_1samp(x, 0) if len(x) > 2 else (np.nan, np.nan)
        out.append({"group": name, "n_obs": len(x), "mean_excess": x.mean(), "t": t, "p": p,
                    "positive_rate": (x > 0).mean()})
    return pd.DataFrame(out).sort_values("mean_excess")


def ic_by_date(df: pd.DataFrame, ret_col: str) -> pd.DataFrame:
    rows = []
    for d, g in df.dropna(subset=[ret_col, "safe_value"]).groupby("date"):
        if len(g) < 100:
            continue
        rho, p = stats.spearmanr(g["safe_value"], g[ret_col])
        rows.append({"date": d, "ic": rho, "p": p, "n": len(g)})
    return pd.DataFrame(rows)


def decile_table(df: pd.DataFrame, ret_col: str) -> pd.DataFrame:
    x = df.dropna(subset=[ret_col, "safe_value"]).copy()
    x["decile"] = x.groupby("date")["safe_value"].transform(
        lambda s: pd.qcut(s.rank(method="first"), 10, labels=False)
    )
    out = x.groupby("decile").agg(n=("symbol", "size"), mean=(ret_col, "mean"), median=(ret_col, "median"),
                                  win=(ret_col, lambda s: (s > 0).mean()))
    return out.round(4)


def main() -> None:
    df = load_base()
    print("rows", len(df), "symbols", df.symbol.nunique())
    print(df.groupby(["date"]).size().describe().to_string())
    print("\n=== group counts (latest date) ===")
    print(df[df.date == df.date.max()].groupby("group").size().to_string())

    result = {}
    for h in (5, 10, 20):
        col = f"r{h}"
        t = time_series_test(df, "group", col)
        print(f"\n=== T+{h} group daily mean returns ===")
        print(t.round(4).to_string(index=False))
        result[f"T+{h}_groups"] = t.round(6).to_dict(orient="records")

        e = excess_vs_size(df, col)
        print(f"--- T+{h} excess vs same size quintile")
        print(e.round(4).to_string(index=False))
        result[f"T+{h}_size_excess"] = e.round(6).to_dict(orient="records")

        ic = ic_by_date(df, col)
        tstat, pval = stats.ttest_1samp(ic["ic"], 0) if len(ic) > 2 else (np.nan, np.nan)
        print(f"--- T+{h} rank IC mean={ic['ic'].mean():.4f} median={ic['ic'].median():.4f} "
              f"t={tstat:.2f} p={pval:.4f} n_dates={len(ic)} positive={(ic['ic']>0).mean():.2f}")
        result[f"T+{h}_ic"] = {
            "mean": round(float(ic["ic"].mean()), 6),
            "median": round(float(ic["ic"].median()), 6),
            "t": round(float(tstat), 3) if np.isfinite(tstat) else None,
            "p": round(float(pval), 6) if np.isfinite(pval) else None,
            "n_dates": int(len(ic)),
            "positive_rate": round(float((ic["ic"] > 0).mean()), 4),
        }

        d = decile_table(df, col)
        print(f"--- T+{h} deciles (0=lowest SafeValue)")
        print(d.to_string())
        result[f"T+{h}_deciles"] = d.reset_index().to_dict(orient="records")

    # ST vs non-ST breakdown of low-safe group
    latest = df[df.date == df.date.max()]
    print("\n=== latest snapshot low-safe breakdown ===")
    print(latest.groupby(["is_st", "group"]).agg(n=("symbol", "size"), mean_mv=("Zsz", "mean"),
                                                 median_mv=("Zsz", "median")).to_string())

    with open(os.path.join(OUT_DIR, "safevalue_stage2.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)


if __name__ == "__main__":
    main()
