"""Stage 6: news risk-event tags vs forward returns (proxy for EXTERNSTR flags).

Tags: 立案调查 / 财务造假 / 退市风险 / 警示函 / 问询函 / 处罚 / 违规 / 内幕交易
Event date: earliest enriched_at (Asia/Shanghai) per (symbol, tag).
Forward returns: next-day open entry, T+5/10/20 close, size-quintile adjusted.

Read-only.
"""

from __future__ import annotations

import json
import os
import sys

import numpy as np
import pandas as pd
import psycopg2
from scipy import stats

sys.path.insert(0, "/app/backend/scripts/tdx_risk_screen")
from validate_safevalue import add_forward_returns, load_prices  # noqa: E402

OUT_DIR = "/data/tdx_risk_screen_out"
DETAIL = "/data/quantdb/2_base_sector/instrument_detail/instrument_detail.parquet"
TAGS = ["立案调查", "财务造假", "退市风险", "警示函", "问询函", "处罚", "违规", "内幕交易"]
EXCLUDE_TITLE = ["此前", "曾因", "曾被", "回顾", "盘点"]


def load_events() -> pd.DataFrame:
    conn = psycopg2.connect(
        host=os.getenv("DB_HOST", "db"), port=os.getenv("DB_PORT", "5432"),
        dbname=os.getenv("DB_NAME", "quantmind"), user=os.getenv("DB_USER", "quantmind"),
        password=os.getenv("DB_PASSWORD", "quantmind"),
    )
    q = """
        SELECT enriched_at AT TIME ZONE 'Asia/Shanghai' AS ts, tickers, event_tags, title
        FROM news_article_enrichment
        WHERE event_tags && %s AND tickers IS NOT NULL AND array_length(tickers, 1) > 0
          AND enriched_at >= '2026-08-01'
    """
    df = pd.read_sql(q, conn, params=(TAGS,))
    print("raw risk articles", len(df))
    rows = []
    for _, r in df.iterrows():
        for t in r["tickers"]:
            if not isinstance(t, str) or "." not in t:
                continue
            for tag in r["event_tags"]:
                if tag not in TAGS:
                    continue
                title = str(r["title"] or "")
                if any(x in title for x in EXCLUDE_TITLE):
                    continue
                rows.append({"symbol": t, "tag": tag, "ts": r["ts"], "title": title})
    ev = pd.DataFrame(rows)
    ev["date"] = pd.to_datetime(ev["ts"]).dt.date
    ev = ev.sort_values("ts").drop_duplicates(["symbol", "tag", "date"], keep="first")
    print("exploded events", len(ev), ev.symbol.nunique(), "symbols")
    print(ev.groupby("tag").size().sort_values(ascending=False).to_string())
    return ev


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    ev = load_events()
    print("loading prices ...")
    px = load_prices("2026-07-01", "2026-12-31")
    fwd = add_forward_returns(px, (5, 10, 20))
    fwd["signal_date"] = pd.to_datetime(fwd["signal_date"])

    detail = pd.read_parquet(DETAIL, columns=["Symbol", "Name", "Zsz", "SafeValue", "IsSTGP"])
    detail = detail.rename(columns={"Symbol": "symbol"})
    for c in ["Zsz", "SafeValue", "IsSTGP"]:
        detail[c] = pd.to_numeric(detail[c], errors="coerce")
    detail["is_st"] = detail["IsSTGP"].fillna(0).astype(int) == 1
    mv = detail.dropna(subset=["Zsz"]).copy()
    mv["size_q"] = pd.qcut(mv["Zsz"], 5, labels=False, duplicates="drop")

    # event rows merged to forward returns; map weekend/holiday event dates to next trading day
    cal = np.array(sorted(fwd["signal_date"].unique()))
    ev["signal_date"] = pd.to_datetime(
        [cal[np.searchsorted(cal, np.datetime64(d), side="left")] if np.searchsorted(cal, np.datetime64(d), side="left") < len(cal) else pd.NaT
         for d in ev["date"]]
    )
    ev = ev.dropna(subset=["signal_date"])
    evf = ev.merge(fwd, on=["symbol", "signal_date"], how="inner")
    print("events with forward data", len(evf), "unique events", evf[["symbol", "tag", "signal_date"]].drop_duplicates().shape[0])

    # benchmark per date: all symbols' returns from fwd
    bm = fwd.groupby("signal_date").agg(bm5=("r5", "mean"), bm10=("r10", "mean"), bm20=("r20", "mean"),
                                        n=("symbol", "size"))
    evf = evf.merge(bm, on="signal_date", how="left")
    evf = evf.merge(mv[["symbol", "size_q", "Name", "SafeValue", "is_st"]], on="symbol", how="left")

    # size-quintile benchmark on same date
    allq = fwd.merge(mv[["symbol", "size_q"]], on="symbol", how="inner")
    qb = allq.groupby(["signal_date", "size_q"]).agg(q5=("r5", "mean"), q10=("r10", "mean"), q20=("r20", "mean"))
    evf = evf.merge(qb, left_on=["signal_date", "size_q"], right_index=True, how="left")

    result = {}
    print("\n=== risk tag outcomes ===")
    for tag, g in evf.groupby("tag"):
        g = g.drop_duplicates(["symbol", "signal_date"])
        rows = []
        for h in (5, 10, 20):
            col = f"r{h}"
            d = g.dropna(subset=[col])
            exc = (d[col] - d[f"bm{h}"]).dropna()
            excq = (d[col] - d[f"q{h}"]).dropna()
            t, p = stats.ttest_1samp(excq, 0) if len(excq) > 2 else (np.nan, np.nan)
            rows.append({
                "T+": h, "n": len(d), "mean": d[col].mean(), "median": d[col].median(),
                "win": (d[col] > 0).mean(), "lt_minus10": (d[col] < -0.10).mean(),
                "excess_ew": exc.mean(), "excess_size": excq.mean(), "t_size": t, "p_size": p,
            })
        print(f"\n--- {tag} (events={len(g)}, symbols={g.symbol.nunique()})")
        tab = pd.DataFrame(rows).round(4)
        print(tab.to_string(index=False))
        result[tag] = tab.to_dict(orient="records")

    # pooled: any risk tag
    pooled = evf.drop_duplicates(["symbol", "signal_date"])
    print(f"\n=== pooled any risk tag (events={len(pooled)}, symbols={pooled.symbol.nunique()}) ===")
    rows = []
    for h in (5, 10, 20):
        col = f"r{h}"
        d = pooled.dropna(subset=[col])
        exc = (d[col] - d[f"bm{h}"]).dropna()
        excq = (d[col] - d[f"q{h}"]).dropna()
        t, p = stats.ttest_1samp(excq, 0)
        rows.append({"T+": h, "n": len(d), "mean": d[col].mean(), "median": d[col].median(),
                     "win": (d[col] > 0).mean(), "lt_minus10": (d[col] < -0.10).mean(),
                     "excess_ew": exc.mean(), "excess_size": excq.mean(), "t_size": t, "p_size": p})
    pooled_tab = pd.DataFrame(rows).round(4)
    print(pooled_tab.to_string(index=False))
    result["ANY"] = pooled_tab.to_dict(orient="records")

    # top names per tag
    print("\n=== sample 立案调查 events ===")
    s = evf[evf.tag == "立案调查"].drop_duplicates(["symbol", "signal_date"]).sort_values("signal_date", ascending=False)
    print(s[["signal_date", "symbol", "Name", "SafeValue", "is_st", "title"]].head(25).to_string(index=False))

    evf.to_parquet(os.path.join(OUT_DIR, "news_risk_events.parquet"), index=False)
    with open(os.path.join(OUT_DIR, "news_risk_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)


if __name__ == "__main__":
    main()
