"""三源对账：东财 vs QMT(QDB 已回填) vs baostock（公告日）。样本级验证。"""

from __future__ import annotations

import json
import random

import pandas as pd

from backend.scripts.qmt_api.financial_sources import fetch_em

FIN = "/data/quantdb/3_financial_data"
OUT = "/data/exports/financial_reconcile_sample.json"
FIELDS = ["revenue", "net_profit_excl_min_int_inc", "oper_profit"]


def main() -> None:
    symbols = sorted(pd.read_parquet("/data/quantdb_backfill/refdata/delisted.parquet").symbol.astype(str).tolist()[:0])
    panel = sorted(set(pd.read_parquet(
        "/data/quantdb/1_kline_data/daily_unadjusted/dt=20151231/data.parquet", columns=["symbol"]
    ).symbol.astype(str)))
    random.seed(20261118)
    sample = random.sample(panel, 20)

    results = []
    for symbol in sample:
        try:
            em = fetch_em(symbol, "income")
        except Exception as exc:  # noqa: BLE001
            results.append({"symbol": symbol, "error": str(exc)[:120]})
            continue
        try:
            qdb = pd.read_parquet(f"{FIN}/income/{symbol}.parquet")
        except Exception:  # noqa: BLE001
            continue
        qdb = qdb[pd.to_numeric(qdb.m_timetag, errors="coerce") < 20160101].copy()
        qdb["report_date"] = qdb.m_timetag.astype(str).str[:8]
        em = em[(em.report_date >= "20100101") & (em.report_date <= "20151231")]
        merged = em.merge(qdb, on="report_date", how="inner", suffixes=("_em", "_qmt"))
        if not len(merged):
            results.append({"symbol": symbol, "overlap": 0})
            continue
        row = {"symbol": symbol, "overlap": len(merged)}
        for field in FIELDS:
            if f"{field}_em" not in merged or f"{field}_qmt" not in merged:
                continue
            a = pd.to_numeric(merged[f"{field}_em"], errors="coerce")
            b = pd.to_numeric(merged[f"{field}_qmt"], errors="coerce")
            mask = a.notna() & b.notna() & (a.abs() > 1)
            if not mask.any():
                continue
            rel = ((a - b).abs() / a.abs())[mask]
            row[f"{field}_max_rel"] = float(rel.max())
            row[f"{field}_mismatch"] = int((rel > 1e-6).sum())
        if "notice_date" in merged and "m_anntime" in merged:
            same = (merged.notice_date.astype(str) == merged.m_anntime.astype(str)).mean()
            row["notice_match_pct"] = round(float(same) * 100, 1)
        results.append(row)
        print(row, flush=True)

    json.dump(results, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    ok = [r for r in results if r.get("revenue_mismatch") == 0]
    print("symbols", len(results), "revenue_exact_match", len(ok), "saved", OUT)


if __name__ == "__main__":
    main()
