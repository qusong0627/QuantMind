"""P1.2：PIT universe × 因子源覆盖率审计。

用法：
  python backend/scripts/audit_pit_factor_coverage.py \
    --pit-universe /data/quantdb/5_technical_derived/pit_universe/pit_universe.parquet \
    --factor-panel '/data/quantdb/6_ml_datasets/l1_factors/dt=*/data.parquet' \
    --out /data/quantdb/5_technical_derived/pit_universe/coverage_audit.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import duckdb


def audit(pit_path: str, factor_glob: str) -> dict:
    con = duckdb.connect()
    try:
        rows = con.execute(
            """
            WITH u AS (
                SELECT symbol, trade_date, delisted, in_all_a, in_liquid_a
                FROM read_parquet(?)
            ), f AS (
                SELECT symbol, CAST(date AS DATE) AS trade_date,
                       max(mom_ret_5d) AS mom_ret_5d,
                       max(fun_float_mv) AS fun_float_mv,
                       max(ind_ret_5) AS ind_ret_5
                FROM read_parquet(?)
                GROUP BY 1, 2
            )
            SELECT count(*) AS pit_rows,
                   sum(CASE WHEN u.delisted THEN 1 ELSE 0 END) AS delisted_rows,
                   sum(CASE WHEN u.delisted AND f.symbol IS NOT NULL THEN 1 ELSE 0 END) AS delisted_covered,
                   sum(CASE WHEN f.symbol IS NOT NULL THEN 1 ELSE 0 END) AS covered_rows,
                   sum(CASE WHEN u.in_liquid_a THEN 1 ELSE 0 END) AS liquid_rows,
                   sum(CASE WHEN u.in_liquid_a AND f.symbol IS NOT NULL THEN 1 ELSE 0 END) AS liquid_covered,
                   sum(CASE WHEN u.delisted AND f.mom_ret_5d IS NOT NULL THEN 1 ELSE 0 END) AS delisted_mom5,
                   sum(CASE WHEN u.delisted AND f.fun_float_mv IS NOT NULL THEN 1 ELSE 0 END) AS delisted_mv,
                   sum(CASE WHEN u.delisted AND f.ind_ret_5 IS NOT NULL THEN 1 ELSE 0 END) AS delisted_ind5
            FROM u LEFT JOIN f USING (symbol, trade_date)
            """,
            [pit_path, factor_glob],
        ).fetchone()
        yearly = con.execute(
            """
            WITH u AS (
                SELECT symbol, trade_date, delisted, in_liquid_a FROM read_parquet(?)
            ), f AS (
                SELECT DISTINCT symbol, CAST(date AS DATE) AS trade_date FROM read_parquet(?)
            )
            SELECT year(trade_date) AS y,
                   count(*) AS rows,
                   sum(CASE WHEN f.symbol IS NOT NULL THEN 1 ELSE 0 END) AS covered,
                   sum(CASE WHEN delisted THEN 1 ELSE 0 END) AS delisted_rows,
                   sum(CASE WHEN delisted AND f.symbol IS NOT NULL THEN 1 ELSE 0 END) AS delisted_covered,
                   sum(CASE WHEN in_liquid_a THEN 1 ELSE 0 END) AS liquid_rows,
                   sum(CASE WHEN in_liquid_a AND f.symbol IS NOT NULL THEN 1 ELSE 0 END) AS liquid_covered
            FROM u LEFT JOIN f USING (symbol, trade_date) GROUP BY 1 ORDER BY 1
            """,
            [pit_path, factor_glob],
        ).fetchall()
    finally:
        con.close()
    (pit_rows, delisted_rows, delisted_cov, covered, liquid_rows, liquid_cov,
     delisted_mom5, delisted_mv, delisted_ind5) = (int(x or 0) for x in rows)
    def _pct(a: int, b: int) -> float:
        return round(100.0 * a / b, 2) if b else 0.0
    return {
        "pit_rows": pit_rows,
        "covered_rows": covered,
        "coverage_pct": _pct(covered, pit_rows),
        "delisted_rows": delisted_rows,
        "delisted_covered": delisted_cov,
        "delisted_coverage_pct": _pct(delisted_cov, delisted_rows),
        "delisted_mom_ret_5d_pct": _pct(delisted_mom5, delisted_rows),
        "delisted_fun_float_mv_pct": _pct(delisted_mv, delisted_rows),
        "delisted_ind_ret_5_pct": _pct(delisted_ind5, delisted_rows),
        "liquid_rows": liquid_rows,
        "liquid_covered": liquid_cov,
        "liquid_coverage_pct": _pct(liquid_cov, liquid_rows),
        "yearly": [
            {
                "year": int(y), "rows": int(r), "covered": int(c),
                "coverage_pct": _pct(int(c), int(r)),
                "delisted_rows": int(dr), "delisted_covered": int(dc),
                "delisted_coverage_pct": _pct(int(dc), int(dr)),
                "liquid_rows": int(lr), "liquid_covered": int(lc),
                "liquid_coverage_pct": _pct(int(lc), int(lr)),
            }
            for y, r, c, dr, dc, lr, lc in yearly
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pit-universe", default="/data/quantdb/5_technical_derived/pit_universe/pit_universe.parquet")
    ap.add_argument("--factor-panel", default="/data/quantdb/6_ml_datasets/l1_factors/dt=*/data.parquet")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    report = audit(args.pit_universe, args.factor_panel)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n")


if __name__ == "__main__":
    main()
