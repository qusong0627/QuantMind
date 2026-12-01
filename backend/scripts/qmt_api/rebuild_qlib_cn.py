"""分块重建 CN Qlib 缓存（含 2010-2015）。

用法：
  python -m backend.scripts.qmt_api.rebuild_qlib_cn --stage base
  python -m backend.scripts.qmt_api.rebuild_qlib_cn --stage features --offset 0 --limit 800
"""

from __future__ import annotations

import argparse
import os

from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
from backend.services.engine.qlib_data_builder import QlibDataBuilder, _resolve_cn_data_dir
from backend.shared.qlib_paths import resolve_qlib_provider_uri


def main() -> None:
    parser = argparse.ArgumentParser(description="重建 CN Qlib 缓存")
    parser.add_argument("--stage", default="features", choices=("base", "features"))
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    qlib_dir = resolve_qlib_provider_uri("CN")
    builder = QlibDataBuilder(QuantDBDataHub(str(_resolve_cn_data_dir())), qlib_dir=str(qlib_dir), market="CN")
    print("qlib_dir", qlib_dir, flush=True)

    if args.stage == "base":
        print("calendar", builder.build_calendar())
        print("instruments", builder.build_instruments())
        return

    # 标的清单：daily_unadjusted 最新分区
    import glob

    parts = sorted(glob.glob("/data/quantdb/1_kline_data/daily_unadjusted/dt=*/data.parquet"))
    import pandas as pd

    symbols = sorted(pd.read_parquet(parts[-1], columns=["symbol"]).symbol.astype(str).unique())
    symbols = symbols[args.offset:]
    if args.limit:
        symbols = symbols[: args.limit]
    print("symbols", len(symbols), flush=True)
    result = builder.build_features(symbols=symbols, incremental=False)
    print(result, flush=True)


if __name__ == "__main__":
    main()
