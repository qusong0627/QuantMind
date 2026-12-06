"""逐票补全行业 PIT 缺口（zzshare ths_stock_boards(history=True)）。

板级 level2 已覆盖 4,189 只；本脚本只对 PIT universe 中未覆盖的股票逐票补，
缓存 _stock_intervals.parquet，断点续跑；不修改上游 l1_factors。
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import duckdb
import pandas as pd

REPO = Path(__file__).resolve().parents[2]
import sys
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from backend.scripts.build_industry_pit import materialize, _suffix


def _universe_symbols(root: Path) -> list[str]:
    pit = root / "5_technical_derived" / "pit_universe" / "pit_universe.parquet"
    with duckdb.connect() as con:
        rows = con.execute(
            "SELECT DISTINCT symbol FROM read_parquet(?) ORDER BY symbol", [str(pit)]
        ).fetchall()
    return [str(r[0]) for r in rows]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quantdb", default="/data/quantdb")
    ap.add_argument("--asof", default="2026-12-04")
    ap.add_argument("--sleep", type=float, default=1.35)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    root = Path(args.quantdb)
    out_dir = root / "2_base_sector" / "industry_pit"
    board_path = out_dir / "_intervals.parquet"
    gap_path = out_dir / "_stock_intervals.parquet"
    if not board_path.is_file():
        raise SystemExit(f"缺板级 intervals: {board_path}")
    board = pd.read_parquet(board_path)
    gap = pd.read_parquet(gap_path) if gap_path.is_file() else board.iloc[0:0].copy()
    universe = set(_universe_symbols(root))
    covered = set(board["symbol"].astype(str)) | set(gap["symbol"].astype(str))
    missing = sorted(universe - covered)
    if args.limit:
        missing = missing[: args.limit]
    print(f"universe={len(universe)} board_covered={len(covered)} missing={len(missing)}")
    if not missing:
        print("no gap; materialize with existing intervals")
        allx = pd.concat([board, gap], ignore_index=True)
        audit = materialize(allx, root / "5_technical_derived" / "pit_universe" / "pit_universe.parquet", out_dir / "industry_pit.parquet")
        print(json.dumps(audit, ensure_ascii=False, indent=2))
        return

    token = os.environ.get("ZZSHARE_TOKEN") or Path(os.path.expanduser("~/.config/zzshare/token")).read_text().strip()
    from zzshare.client import DataApi
    api = DataApi(token=token, timeout=(10, 60), max_retries=2)
    rows: list[dict] = []
    done = 0
    try:
        for idx, symbol in enumerate(missing, 1):
            time.sleep(max(0.0, args.sleep))
            try:
                resp = api.ths_stock_boards(stock_code=symbol, kind="industry", history=True)
                items = resp.get("items") if isinstance(resp, dict) else []
                stock_rows = []
                for item in items or []:
                    code = str(item.get("plate_code") or "")
                    is_l2 = (
                        code.startswith(("881", "884"))
                        or (code.startswith("T") and len(code) == 5)
                    )
                    is_l1 = code.startswith("T") and len(code) == 3
                    if not (is_l2 or is_l1):
                        continue
                    stock_rows.append({
                        "symbol": _suffix(item.get("stock_code") or symbol),
                        "industry_code": code,
                        "industry_name": str(item.get("plate_name") or ""),
                        "industry_level": 2 if is_l2 else 1,
                        "time_in": item.get("time_in"),
                        "time_out": item.get("time_out"),
                    })
                # 优先 level2；只有 level1 时才用门类兜底
                if any(r["industry_level"] == 2 for r in stock_rows):
                    stock_rows = [r for r in stock_rows if r["industry_level"] == 2]
                rows.extend(stock_rows)
                done += 1
            except Exception as exc:  # noqa: BLE001
                print(f"[{idx}/{len(missing)}] {symbol} failed: {type(exc).__name__}: {str(exc)[:160]}")
                if "Rate limit" in str(exc):
                    time.sleep(15)
            if idx % 25 == 0:
                print(f"[{idx}/{len(missing)}] rows={len(rows)}")
                if rows:
                    _save_gap(board, gap, rows, gap_path)
                    rows = []
    finally:
        api.close()
        if rows:
            _save_gap(board, gap, rows, gap_path)

    gap = pd.read_parquet(gap_path) if gap_path.is_file() else gap
    allx = pd.concat([board, gap], ignore_index=True)
    audit = materialize(allx, root / "5_technical_derived" / "pit_universe" / "pit_universe.parquet", out_dir / "industry_pit.parquet")
    print(json.dumps(audit, ensure_ascii=False, indent=2))


def _save_gap(board: pd.DataFrame, gap: pd.DataFrame, rows: list[dict], path: Path) -> None:
    add = pd.DataFrame(rows)
    add["time_in"] = pd.to_datetime(add["time_in"], errors="coerce")
    add["time_out"] = pd.to_datetime(add["time_out"], errors="coerce")
    add = add.dropna(subset=["time_in"])
    allx = pd.concat([gap, add], ignore_index=True).drop_duplicates(
        ["symbol", "industry_code", "time_in", "time_out"]
    )
    allx.to_parquet(path, index=False)


if __name__ == "__main__":
    main()
