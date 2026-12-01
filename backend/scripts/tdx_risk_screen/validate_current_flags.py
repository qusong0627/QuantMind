"""Stage 5: current fundamental-flag screen vs forward returns.

Uses the latest annual report (2025) for current-listed stocks plus the 27-day
SafeValue panel and forward returns from stage 1. No delisted-stock survivorship
issue for *current* flags, but only a 27-day outcome window.

Read-only.
"""

from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd
from scipy import stats

OUT_DIR = "/data/tdx_risk_screen_out"
DETAIL = "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet"


def main() -> None:
    fin = pd.read_parquet(os.path.join(OUT_DIR, "annual_flags.parquet"))
    latest = fin[fin.year == 2025].copy()
    print("2025 annual rows", len(latest))

    detail = pd.read_parquet(DETAIL, columns=["Symbol", "Name", "SafeValue", "IsSTGP", "Zsz", "J_yysy", "J_jly", "J_jzc"])
    detail = detail.rename(columns={"Symbol": "symbol"})
    for c in ["SafeValue", "IsSTGP", "Zsz", "J_yysy", "J_jly", "J_jzc"]:
        detail[c] = pd.to_numeric(detail[c], errors="coerce")
    detail["is_st"] = detail["IsSTGP"].fillna(0).astype(int) == 1
    detail["low_safe"] = detail["SafeValue"] < 50

    cur = latest.merge(detail, on="symbol", how="inner")
    cur["ps"] = cur["Zsz"] * 1e8 / cur["revenue"].replace(0, np.nan)
    cur["low_ps"] = np.where(cur["board"] == "chinext", cur["ps"] > 40, cur["ps"] > 50)
    cur["combo"] = cur["three_year_loss"].fillna(False) & cur["low_rev_formula"].fillna(False)
    cur["combo_debt"] = cur["combo"] & cur["high_debt"].fillna(False)
    print("current rows", len(cur))
    print("flags:", {c: int(cur[c].fillna(False).sum()) for c in
                     ["three_year_loss", "low_rev_formula", "low_rev_official", "neg_equity", "high_debt", "low_ps", "low_safe", "combo", "combo_debt"]})

    # forward returns
    panel = pd.read_parquet(os.path.join(OUT_DIR, "safevalue_panel.parquet"))
    fwd = pd.read_parquet(os.path.join(OUT_DIR, "forward_returns.parquet"))
    px = panel.merge(fwd, left_on=["date", "symbol"], right_on=["signal_date", "symbol"], how="inner")
    px = px.merge(cur[["symbol", "three_year_loss", "low_rev_formula", "low_rev_official", "neg_equity",
                       "high_debt", "low_ps", "low_safe", "combo", "combo_debt", "is_st", "Zsz", "board"]],
                  on="symbol", how="inner")
    print("merged rows", len(px), "symbols", px.symbol.nunique())
    # size quintile
    mv = px.drop_duplicates("symbol")[["symbol", "Zsz"]].dropna()
    mv["size_q"] = pd.qcut(mv["Zsz"], 5, labels=False, duplicates="drop")
    px = px.merge(mv[["symbol", "size_q"]], on="symbol", how="left")

    result = {}
    for flag in ["three_year_loss", "low_rev_formula", "low_rev_official", "neg_equity", "high_debt",
                 "low_ps", "low_safe", "combo", "combo_debt"]:
        rows = []
        for h in (5, 10, 20):
            col = f"r{h}"
            d = px.dropna(subset=[col, flag])
            d = d.assign(_flag=d[flag].fillna(False).astype(bool))
            # excess vs same date + same size quintile
            bench = d.groupby(["date", "size_q"])[col].transform("mean")
            d = d.assign(excess=d[col] - bench)
            f = d[d["_flag"]]
            nf = d[~d["_flag"]]
            exc = f["excess"].dropna()
            t, p = stats.ttest_1samp(exc, 0) if len(exc) > 2 else (np.nan, np.nan)
            rows.append({
                "horizon": f"T+{h}", "n_signal": len(f), "n_control": len(nf),
                "signal_mean": f[col].mean(), "control_mean": nf[col].mean(),
                "signal_median": f[col].median(), "control_median": nf[col].median(),
                "signal_win": (f[col] > 0).mean(), "control_win": (nf[col] > 0).mean(),
                "signal_lt_minus10": (f[col] < -0.10).mean(), "control_lt_minus10": (nf[col] < -0.10).mean(),
                "size_excess": exc.mean(), "excess_t": t, "excess_p": p,
            })
        result[flag] = pd.DataFrame(rows).round(5).to_dict(orient="records")
        print(f"\n=== {flag} ===")
        print(pd.DataFrame(rows).round(4).to_string(index=False))

    # profile of current flags
    print("\n=== current profile by flag ===")
    prof = []
    for flag in ["three_year_loss", "low_rev_formula", "low_rev_official", "neg_equity", "high_debt",
                 "low_ps", "low_safe", "combo", "combo_debt"]:
        f = cur[cur[flag].fillna(False)]
        prof.append({"flag": flag, "n": len(f), "st_rate": f.is_st.mean(), "median_mv": f.Zsz.median(),
                     "median_rev": f.revenue.median() / 1e8, "median_debt": f.debt_ratio.median(),
                     "low_safe_rate": f.low_safe.mean()})
    print(pd.DataFrame(prof).round(4).to_string(index=False))

    # list current combo names
    cols = ["symbol", "Name", "SafeValue", "is_st", "revenue", "net_profit", "total_equity", "debt_ratio", "Zsz"]
    print("\n=== current three_year_loss & low_rev_formula names ===")
    print(cur[cur["combo"]][cols].sort_values("Zsz").head(50).to_string(index=False))

    with open(os.path.join(OUT_DIR, "current_flags_summary.json"), "w", encoding="utf-8") as fh:
        json.dump({"flags": result, "profile": pd.DataFrame(prof).round(6).to_dict(orient="records")},
                  fh, ensure_ascii=False, indent=2, default=str)


if __name__ == "__main__":
    main()
