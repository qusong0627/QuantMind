"""全市场除权除息因子导出（Redis RPC）。

用法（容器内）：

    python -m backend.scripts.qmt_api.export_dividends --tag qmt_dividends --start 20200101
    python -m backend.scripts.qmt_api.export_dividends --limit 50 --workers 4

说明：``get_divid_factors`` 传日期区间会触发逐日 K 线探测（约 2.5s/码），
不传日期直接读全量因子（约 0.05s/码），所以本脚本先取全量、再在本地按区间过滤。
"""

from __future__ import annotations

import argparse
import os
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from .client import QmtError, client
from .models import dividend_rows

OUT_DIR = "/data/exports"


def fetch_universe(http, limit: int = 0) -> list[tuple[str, str]]:
    result = http.call("get_stock_list", {"market": 5, "list_type": 1}, source="tdx")
    value = result.get("Value") if isinstance(result, dict) else result
    items = [(str(i["Code"]), str(i.get("Name") or "")) for i in (value or [])]
    return items[:limit] if limit else items


def fetch_one(rpc, code: str) -> list[dict]:
    try:
        payload = rpc.call("get_divid_factors", {"stock_code": code})
    except QmtError as exc:
        print(f"{code} 失败: {exc.code} {str(exc)[:80]}", flush=True)
        return []
    return dividend_rows(code, payload)


def main() -> None:
    parser = argparse.ArgumentParser(description="QMT 除权除息因子全市场导出")
    parser.add_argument("--start", default="20200101")
    parser.add_argument("--end", default="")
    parser.add_argument("--codes", default="", help="逗号分隔；缺省用全 A 清单")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--tag", default="qmt_dividends")
    parser.add_argument("--outdir", default=OUT_DIR)
    args = parser.parse_args()

    http = client("http")
    rpc = client("rpc")
    if args.codes:
        universe = [(c.strip(), "") for c in args.codes.split(",") if c.strip()]
    else:
        universe = fetch_universe(http, args.limit)
    print(f"universe={len(universe)} workers={args.workers}", flush=True)

    rows: list[dict] = []
    name_of = dict(universe)
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for index, part in enumerate(pool.map(lambda item: fetch_one(rpc, item[0]), universe), start=1):
            rows.extend(part)
            if index % 200 == 0:
                print(f"{index}/{len(universe)} rows={len(rows)}", flush=True)

    df = pd.DataFrame(rows)
    if len(df):
        df.insert(1, "name", df["code"].map(name_of).fillna(""))
        mask = df["ex_date"] >= args.start
        if args.end:
            mask &= df["ex_date"] <= args.end
        df = df[mask].sort_values(["ex_date", "code"], ignore_index=True)

    os.makedirs(args.outdir, exist_ok=True)
    parquet_path = os.path.join(args.outdir, f"{args.tag}.parquet")
    csv_path = os.path.join(args.outdir, f"{args.tag}.csv")
    df.to_parquet(parquet_path, index=False)
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    if len(df):
        print(f"rows={len(df)} codes={df['code'].nunique()} "
              f"range={df['ex_date'].min()}~{df['ex_date'].max()}")
        print(f"top_dividend={df.nlargest(3, 'dividend')[['code', 'name', 'ex_date', 'dividend']].to_dict('records')}")
    else:
        print("rows=0（区间内无除权事件）")
    print(f"csv={csv_path} parquet={parquet_path}")


if __name__ == "__main__":
    main()
