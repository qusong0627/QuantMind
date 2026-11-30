"""T+5 model top-50 after excluding the platform trade blacklist (CN).

Primary: fused189 LightGBM T+5 (189选50). Also builds the default T+10 list for
comparison. Read-only.
"""

from __future__ import annotations

import sys
from datetime import date

import pandas as pd

sys.path.insert(0, "/app")
from backend.shared.exclusion_list import load_exclusion_list  # noqa: E402

T5_MODEL = "mdl_cust_train_20261124110327_935d2072_224e7901"
T10_MODEL = "mdl_cust_train_20261124082024_31938a2e_79a3578d"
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


def load_pred(model: str) -> pd.DataFrame:
    p = f"{MODEL_ROOT}/{model}/pred_daily/dt={PRED_DATE}/data.parquet"
    df = pd.read_parquet(p)
    df["symbol"] = df["symbol"].map(to_suffix)
    return (
        df.dropna(subset=["score"])
        .sort_values("score", ascending=False)
        .reset_index(drop=True)
    )


def build(
    model: str, name: str, blacklist: frozenset[str]
) -> tuple[pd.DataFrame, pd.DataFrame]:
    df = load_pred(model)
    df["orig_rank"] = range(1, len(df) + 1)
    detail = pd.read_parquet(DETAIL).rename(columns={"Symbol": "symbol"})
    for c in ["IsSTGP", "Zsz", "SafeValue"]:
        detail[c] = pd.to_numeric(detail[c], errors="coerce")
    detail["is_st"] = detail["IsSTGP"].fillna(0).astype(int) == 1
    detail = detail[["symbol", "Name", "is_st", "Zsz", "SafeValue", "rs_hyname"]]
    auc = pd.read_parquet(AUCTION)[
        ["symbol", "now", "zaf", "volume", "amount", "traded"]
    ]
    df = df.merge(detail, on="symbol", how="left").merge(auc, on="symbol", how="left")
    df["auction_amount_yi"] = df["amount"] / 1e8

    filtered = df[~df.symbol.isin(blacklist)].head(50).copy()
    filtered["rank"] = range(1, len(filtered) + 1)
    filtered["model_label"] = name
    filtered = filtered[
        [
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
            "model_label",
        ]
    ]
    return df, filtered


def main() -> None:
    ex = load_exclusion_list("CN")
    if ex is None:
        raise SystemExit("排除名单未导入，无法排除黑名单")
    today = date.today().isoformat()
    blacklist = ex.symbols(today=today)
    print(
        "blacklist",
        len(blacklist),
        "asof",
        ex.asof,
        "blocking_now",
        ex.meta(today=today)["blocking_now"],
    )

    t5_all, t5 = build(T5_MODEL, "T5", blacklist)
    t10_all, t10 = build(T10_MODEL, "T10", blacklist)

    # original (unfiltered) top50 and the excluded names
    orig5 = t5_all.head(50)
    excluded5 = orig5[orig5.symbol.isin(blacklist)]
    print(
        f"\nT5 original top50 blacklisted={len(excluded5)}; replacements from orig_rank "
        f"{int(t5.orig_rank.max())}"
    )
    print(excluded5[["orig_rank", "symbol", "Name", "score"]].to_string(index=False))
    print("\nT5 after blacklist top50:")
    print(t5.to_string(index=False))
    print(
        "\nT5 stats: ST",
        int(t5.is_st.sum()),
        "no-auction",
        int((~t5.traded.fillna(False)).sum()),
        "median cap",
        round(t5.Zsz.median(), 1),
        "median zaf",
        round(t5.zaf.median(), 3),
        "median auction amt(万)",
        round(t5.auction_amount_yi.median() * 1e4, 1),
    )
    print("T5 industries:")
    print(t5.rs_hyname.value_counts().head(12).to_string())

    orig10 = t10_all.head(50)
    excluded10 = orig10[orig10.symbol.isin(blacklist)]
    print(f"\nT10 original top50 blacklisted={len(excluded10)}")
    print("\nT10 after blacklist top15:")
    print(t10.head(15).to_string(index=False))
    print(
        "T10 stats: ST",
        int(t10.is_st.sum()),
        "no-auction",
        int((~t10.traded.fillna(False)).sum()),
        "median cap",
        round(t10.Zsz.median(), 1),
        "median zaf",
        round(t10.zaf.median(), 3),
        "median auction amt(万)",
        round(t10.auction_amount_yi.median() * 1e4, 1),
    )

    t5.to_csv(
        f"{OUT}/top50_t5_20261127_ex_blacklist.csv", index=False, encoding="utf-8-sig"
    )
    t10.to_csv(
        f"{OUT}/top50_t10_default_20261127_ex_blacklist.csv",
        index=False,
        encoding="utf-8-sig",
    )
    print(f"\nsaved {OUT}/top50_t5_20261127_ex_blacklist.csv and T10 counterpart")


if __name__ == "__main__":
    main()
