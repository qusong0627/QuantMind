"""Build current screen lists (2026-11-27 snapshot) for the TDX risk formula.

Outputs (under /data/tdx_risk_screen_out):
  - current_xg1_safevalue_lt50.csv     active XG1 reproducible leg
  - current_fundamental_flags.csv      XG2-style fundamental legs (annual 2025)
  - current_screen_summary.json
Read-only on source data.
"""

from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd

OUT_DIR = "/data/tdx_risk_screen_out"
DETAIL = "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet"


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    fin = pd.read_parquet(os.path.join(OUT_DIR, "annual_flags.parquet"))
    latest = fin[fin.year == 2025].copy()

    detail = pd.read_parquet(DETAIL)
    detail = detail.rename(columns={"Symbol": "symbol"})
    for c in ["Zsz", "Ltsz", "SafeValue", "IsSTGP", "IsQuitGP", "J_yysy", "J_jly", "J_jzc", "J_zzc", "J_ldfz",
              "PB_MRQ", "StaticPE_TTM", "DYRatio"]:
        if c in detail.columns:
            detail[c] = pd.to_numeric(detail[c], errors="coerce")
    keep = ["symbol", "Name", "SafeValue", "IsSTGP", "IsQuitGP", "J_yysy", "J_jly", "J_jzc", "J_zzc", "J_ldfz",
            "Zsz", "Ltsz", "PB_MRQ", "StaticPE_TTM", "DYRatio", "rs_hyname", "MainBusiness", "ReportDate"]
    detail = detail[[c for c in keep if c in detail.columns]]

    cur = latest.merge(detail, on="symbol", how="inner")
    cur["is_st"] = cur["IsSTGP"].fillna(0).astype(int) == 1
    cur["low_safe"] = cur["SafeValue"] < 50
    cur["ps"] = cur["Zsz"] * 1e8 / cur["revenue"].replace(0, np.nan)
    cur["low_ps"] = np.where(cur["board"] == "chinext", cur["ps"] > 40, cur["ps"] > 50)
    cur["combo"] = cur["three_year_loss"].fillna(False) & cur["low_rev_formula"].fillna(False)

    def reasons(r: pd.Series) -> str:
        out = []
        if r["low_safe"]:
            out.append(f"SAFESCORE<50({r['SafeValue']:.0f})")
        if r["three_year_loss"]:
            out.append("连亏三年")
        if r["low_rev_formula"]:
            out.append(f"低营收({r['revenue']/1e8:.2f}亿)")
        if r["low_ps"]:
            out.append(f"高市销({r['ps']:.1f})")
        if r["neg_equity"]:
            out.append("净资产为负")
        if r["high_debt"]:
            out.append(f"高负债({r['debt_ratio']*100:.0f}%)")
        return " + ".join(out)

    cur["reasons"] = cur.apply(reasons, axis=1)
    cols = ["symbol", "Name", "SafeValue", "is_st", "revenue", "net_profit", "total_equity", "debt_ratio",
            "Zsz", "ps", "three_year_loss", "low_rev_formula", "low_rev_official", "low_ps", "neg_equity",
            "high_debt", "low_safe", "combo", "reasons"]

    xg1 = cur[cur["low_safe"]].sort_values(["is_st", "Zsz"], ascending=[False, True])
    xg1[cols].to_csv(os.path.join(OUT_DIR, "current_xg1_safevalue_lt50.csv"), index=False, encoding="utf-8-sig")

    fund = cur[cur["three_year_loss"].fillna(False) | cur["low_rev_formula"].fillna(False) | cur["low_ps"] |
               cur["neg_equity"].fillna(False)].sort_values(["is_st", "Zsz"], ascending=[False, True])
    fund[cols].to_csv(os.path.join(OUT_DIR, "current_fundamental_flags.csv"), index=False, encoding="utf-8-sig")

    union = cur[cur["low_safe"] | cur["combo"] | cur["low_ps"] | cur["neg_equity"].fillna(False)]
    union[cols].to_csv(os.path.join(OUT_DIR, "current_union_screen.csv"), index=False, encoding="utf-8-sig")

    summary = {
        "snapshot": "2026-11-27",
        "market_n": int(len(cur)),
        "xg1_safe_lt50": {
            "n": int(len(xg1)), "pct": round(len(xg1) / len(cur) * 100, 2),
            "st_n": int(xg1["is_st"].sum()), "st_rate": round(float(xg1["is_st"].mean()), 4),
            "loss_n": int((xg1["net_profit"] < 0).sum()), "loss_rate": round(float((xg1["net_profit"] < 0).mean()), 4),
            "neg_equity_n": int((xg1["total_equity"] < 0).sum()),
            "median_mv_yi": round(float(xg1["Zsz"].median()), 2),
        },
        "fundamental_flags": {
            "three_year_loss_n": int(cur["three_year_loss"].fillna(False).sum()),
            "low_rev_formula_n": int(cur["low_rev_formula"].fillna(False).sum()),
            "low_ps_n": int(cur["low_ps"].fillna(False).sum()),
            "neg_equity_n": int(cur["neg_equity"].fillna(False).sum()),
            "high_debt_n": int(cur["high_debt"].fillna(False).sum()),
            "combo_n": int(cur["combo"].fillna(False).sum()),
            "fundamental_union_n": int(len(fund)),
        },
        "union_n": int(len(union)),
        "union_st_rate": round(float(union["is_st"].mean()), 4),
        "union_loss_rate": round(float((union["net_profit"] < 0).mean()), 4),
    }
    with open(os.path.join(OUT_DIR, "current_screen_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\nXG1 top 20:")
    print(xg1[["symbol", "Name", "SafeValue", "is_st", "revenue", "net_profit", "Zsz", "reasons"]].head(20).to_string(index=False))
    print("\nfundamental union top 20:")
    print(fund[["symbol", "Name", "SafeValue", "is_st", "revenue", "net_profit", "Zsz", "reasons"]].head(20).to_string(index=False))


if __name__ == "__main__":
    main()
