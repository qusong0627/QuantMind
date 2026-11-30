"""Print blacklist reasons for the ML7 T+5 original top-50 exclusions."""

from __future__ import annotations

import sys
from datetime import date

import pandas as pd

sys.path.insert(0, "/app")
from backend.shared.exclusion_list import load_exclusion_list  # noqa: E402

ROOT = (
    "/app/models/users/default/10000001/mdl_cn_train_20261123074451_caca88d1_fb1bd4c0"
)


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
        raise SystemExit("no blacklist")
    today = date.today().isoformat()
    df = pd.read_parquet(f"{ROOT}/pred_daily/dt=20261127/data.parquet")
    df["symbol"] = df["symbol"].map(to_suffix)
    top = df.dropna(subset=["score"]).nlargest(50, "score")
    for _, r in top.iterrows():
        hit = ex.explain(r["symbol"], today=today)
        if hit and r["symbol"] in ex.symbols(today=today):
            print(
                f"{r['symbol']} score={r['score']:.4f} sources={','.join(hit.sources)} "
                f"flags={','.join(hit.flags)} reason={hit.reason[:160]}"
            )


if __name__ == "__main__":
    main()
