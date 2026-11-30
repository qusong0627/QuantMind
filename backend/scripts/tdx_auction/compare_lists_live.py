"""Compare the 50+15 lists and blacklisted names with the 10:08 live snapshot."""

from __future__ import annotations

import pandas as pd

LIVE = "/data/tdx_risk_screen_out/live_20261130_1007.parquet"
T5 = "/data/tdx_risk_screen_out/top50_t5_ml7_20261127_ex_blacklist.csv"
T10 = "/data/tdx_risk_screen_out/top50_t10_default_20261127_ex_blacklist.csv"
BLACK = [
    "300604.SZ",
    "688200.SH",
    "300567.SZ",
    "300857.SZ",
    "301040.SZ",
    "688037.SH",
    "688012.SH",
    "688038.SH",
    "688420.SH",
    "688702.SH",
    "603986.SH",
    "688048.SH",
    "301308.SZ",
    "300489.SZ",
    "603356.SH",
    "300965.SZ",
    "300423.SZ",
    "688148.SH",
]


def main() -> None:
    live = pd.read_parquet(LIVE)[["symbol", "name", "zaf", "now", "volume", "traded"]]
    live = live.rename(
        columns={
            "name": "name_live",
            "zaf": "zaf_now",
            "now": "now_live",
            "volume": "volume_live",
            "traded": "traded_live",
        }
    )
    market = live[live.traded_live]
    print(
        "market median",
        round(market.zaf_now.median(), 3),
        "mean",
        round(market.zaf_now.mean(), 3),
        "up",
        int((market.zaf_now > 0).sum()),
        "/",
        len(market),
    )

    for label, path in [("T+5", T5), ("T+10", T10)]:
        df = pd.read_csv(path).merge(live, on="symbol", how="left")
        print(f"\n=== {label} ===")
        print(
            "n",
            len(df),
            "median",
            round(df.zaf_now.median(), 3),
            "mean",
            round(df.zaf_now.mean(), 3),
            "up",
            int((df.zaf_now > 0).sum()),
            "/",
            len(df),
            "vs market median",
            round(df.zaf_now.median() - market.zaf_now.median(), 3),
        )
        print("top5:")
        print(
            df.sort_values("zaf_now", ascending=False)[
                ["rank", "symbol", "Name", "zaf_now", "now_live"]
            ]
            .head(5)
            .to_string(index=False)
        )
        print("bottom5:")
        print(
            df.sort_values("zaf_now")[["rank", "symbol", "Name", "zaf_now", "now_live"]]
            .head(5)
            .to_string(index=False)
        )

    b = live[live.symbol.isin(BLACK)]
    print("\n=== blacklisted 18 (excluded from T+5) ===")
    print(
        "median",
        round(b.zaf_now.median(), 3),
        "mean",
        round(b.zaf_now.mean(), 3),
        "up",
        int((b.zaf_now > 0).sum()),
        "/",
        len(b),
    )
    print(
        b.sort_values("zaf_now", ascending=False)[
            ["symbol", "name_live", "zaf_now", "now_live"]
        ].to_string(index=False)
    )


if __name__ == "__main__":
    main()
