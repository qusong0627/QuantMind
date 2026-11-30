"""Top-50 for the ML7 NativeTFT T+5 model after excluding the CN trade blacklist."""

from __future__ import annotations

import sys
from datetime import date

import pandas as pd

sys.path.insert(0, "/app")
from backend.shared.exclusion_list import load_exclusion_list  # noqa: E402

MODEL = "mdl_cn_train_20261123074451_caca88d1_fb1bd4c0"
MODEL_ROOT = "/app/models/users/default/10000001"
PRED_DATE = "20261127"
DETAIL = "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet"
AUCTION = "/data/tdx_risk_screen_out/auction_20261130.parquet"
OUT = "/data/tdx_risk_screen_out"


def to_suffix(code: str) -> str:
    code = str(code).strip()
    if "." in code:
        return code
    if code.startswith(("SH", "SZ", "BJ")):
        return f"{code[2:]}.{code[:2]}"
    return code


def main() -> None:
    ex = load_exclusion_list("CN")
    if ex is None:
        raise SystemExit("排除名单未导入")
    blacklist = ex.symbols(today=date.today().isoformat())
    print("blacklist", len(blacklist), "asof", ex.asof)

    df = pd.read_parquet(f"{MODEL_ROOT}/{MODEL}/pred_daily/dt={PRED_DATE}/data.parquet")
    df["symbol"] = df["symbol"].map(to_suffix)
    df = (
        df.dropna(subset=["score"])
        .sort_values("score", ascending=False)
        .reset_index(drop=True)
    )
    df["orig_rank"] = range(1, len(df) + 1)

    detail = pd.read_parquet(DETAIL).rename(columns={"Symbol": "symbol"})
    for c in ["IsSTGP", "Zsz", "SafeValue"]:
        detail[c] = pd.to_numeric(detail[c], errors="coerce")
    detail["is_st"] = detail["IsSTGP"].fillna(0).astype(int) == 1
    detail = detail[["symbol", "Name", "is_st", "Zsz", "SafeValue", "rs_hyname"]]
    auc = pd.read_parquet(AUCTION)[
        ["symbol", "name", "now", "zaf", "volume", "amount", "traded"]
    ]
    df = df.merge(detail, on="symbol", how="left").merge(auc, on="symbol", how="left")
    df["Name"] = df["Name"].fillna(df["name"])
    df["is_st"] = df["is_st"].fillna(
        df["Name"].astype(str).str.contains("ST", case=False, na=False)
    )
    df["auction_amount_yi"] = df["amount"] / 1e8

    orig = df.head(50)
    excluded = orig[orig.symbol.isin(blacklist)]
    kept = df[~df.symbol.isin(blacklist)].head(50).copy()
    kept["rank"] = range(1, len(kept) + 1)
    cols = [
        "rank",
        "orig_rank",
        "symbol",
        "Name",
        "score",
        "now",
        "zaf",
        "auction_amount_yi",
        "traded",
        "is_st",
        "Zsz",
        "rs_hyname",
        "SafeValue",
    ]
    kept = kept[cols]

    print(
        f"\noriginal top50 blacklisted={len(excluded)}; replacements reach orig_rank {int(kept.orig_rank.max())}"
    )
    print(excluded[["orig_rank", "symbol", "Name", "score"]].to_string(index=False))
    print("\n=== ML7 NativeTFT T+5 top50 (blacklist excluded) ===")
    print(kept.to_string(index=False))
    print(
        "\nST",
        int(kept.is_st.sum()),
        "no-auction",
        int((~kept.traded.fillna(False)).sum()),
        "median cap",
        round(kept.Zsz.median(), 1),
        "median zaf",
        round(kept.zaf.median(), 3),
        "median auction amt(万)",
        round(kept.auction_amount_yi.median() * 1e4, 1),
    )
    print(kept.rs_hyname.value_counts().head(12).to_string())

    kept.to_csv(
        f"{OUT}/top50_t5_ml7_20261127_ex_blacklist.csv",
        index=False,
        encoding="utf-8-sig",
    )
    print(f"saved {OUT}/top50_t5_ml7_20261127_ex_blacklist.csv")


if __name__ == "__main__":
    main()
