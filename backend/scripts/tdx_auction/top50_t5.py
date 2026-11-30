"""Build the T+5 model top-50 list for 2026-11-27 predictions.

Primary model: fused189 LightGBM T+5 (189选50), the T+5 sibling of the default
T+10 model. Also compares with the registry default T+10 model's top-50.
Read-only.
"""

from __future__ import annotations

import json
import os

import pandas as pd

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
    return df.rename(columns={"score": "score"})


def top(df: pd.DataFrame, n: int = 50) -> pd.DataFrame:
    d = df.dropna(subset=["score"]).copy()
    d["score_pct"] = d["score"].rank(pct=True)
    d = d.sort_values("score", ascending=False).head(n).copy()
    d["rank"] = range(1, len(d) + 1)
    return d


def main() -> None:
    t5 = top(load_pred(T5_MODEL))
    t10 = top(load_pred(T10_MODEL))
    print(
        "T5 pred rows",
        len(load_pred(T5_MODEL)),
        "T10 pred rows",
        len(load_pred(T10_MODEL)),
    )

    detail = pd.read_parquet(DETAIL)
    detail = detail.rename(columns={"Symbol": "symbol"})
    for c in ["IsSTGP", "Zsz", "SafeValue"]:
        detail[c] = pd.to_numeric(detail[c], errors="coerce")
    detail["is_st"] = detail["IsSTGP"].fillna(0).astype(int) == 1
    detail = detail[["symbol", "Name", "is_st", "Zsz", "SafeValue", "rs_hyname"]]

    auc = pd.read_parquet(AUCTION)
    auc = auc[["symbol", "now", "zaf", "volume", "amount", "traded"]]

    out = t5.merge(detail, on="symbol", how="left").merge(auc, on="symbol", how="left")
    out["auction_amount_yi"] = out["amount"] / 1e8
    out["in_t10_top50"] = out["symbol"].isin(set(t10["symbol"]))
    cols = [
        "rank",
        "symbol",
        "Name",
        "score",
        "score_pct",
        "now",
        "zaf",
        "auction_amount_yi",
        "traded",
        "is_st",
        "Zsz",
        "rs_hyname",
        "SafeValue",
        "in_t10_top50",
    ]
    out = out[cols]

    print("\n=== T+5 top50 ===")
    print(out.to_string(index=False))
    print(
        "\nST count",
        int(out.is_st.sum()),
        " no-auction",
        int((~out.traded.fillna(False)).sum()),
    )
    print("overlap with T+10 top50", int(out.in_t10_top50.sum()), "/50")
    print("\nindustries")
    print(out.rs_hyname.value_counts().head(12).to_string())
    print("\nscore stats", out.score.describe().round(4).to_dict())

    os.makedirs(OUT, exist_ok=True)
    out.to_csv(
        os.path.join(OUT, "top50_t5_20261127.csv"), index=False, encoding="utf-8-sig"
    )
    t10_full = t10.merge(detail, on="symbol", how="left").merge(
        auc, on="symbol", how="left"
    )
    t10_full["auction_amount_yi"] = t10_full["amount"] / 1e8
    t10_full[
        [
            "rank",
            "symbol",
            "Name",
            "score",
            "now",
            "zaf",
            "auction_amount_yi",
            "is_st",
            "Zsz",
            "rs_hyname",
        ]
    ].to_csv(
        os.path.join(OUT, "top50_t10_default_20261127.csv"),
        index=False,
        encoding="utf-8-sig",
    )
    print("\nsaved top50_t5_20261127.csv and top50_t10_default_20261127.csv")


if __name__ == "__main__":
    main()
