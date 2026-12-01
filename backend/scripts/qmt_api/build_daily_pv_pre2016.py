#!/usr/bin/env python3
"""生成 2010-2015 的 RD-Agent daily_pv.h5（rd_mined 回填数据面）。

复用 ``RDLoopWrapper._generate_h5_from_parquet``（探测模式：use_cache=False，
直写目标路径，不落共享缓存）。输出 h5 列 = $open/$high/$low/$close/$volume/
$amount/$factor + L1/L2/富化列（L2 在 2016 前为空）。

用法::

    python -m backend.scripts.qmt_api.build_daily_pv_pre2016
"""

from __future__ import annotations

import logging
import sys
from datetime import date
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pv_pre2016")

OUT = Path("/data/quantdb_backfill/staging/daily_pv_pre2016.h5")


def main() -> None:
    from backend.services.engine.rd_agent.rd_loop_wrapper import RDLoopWrapper

    if OUT.exists():
        log.info("已存在：%s（%.1fGB）", OUT, OUT.stat().st_size / 1e9)
        return
    wrapper = RDLoopWrapper(market="a_share")
    ok = wrapper._generate_h5_from_parquet(  # noqa: SLF001
        "/data/quantdb",
        str(OUT),
        debug=False,
        start_date=date(2009, 1, 1),
        end_date=date(2015, 12, 31),
        use_cache=False,
    )
    if not ok or not OUT.exists():
        sys.exit("h5 生成失败")
    import pandas as pd

    with pd.HDFStore(OUT, "r") as store:
        df = store["data"]
    log.info("h5: %s 行 × %d 列，%s ~ %s", f"{len(df):,}", df.shape[1],
             df.index.get_level_values(0).min(), df.index.get_level_values(0).max())


if __name__ == "__main__":
    main()
