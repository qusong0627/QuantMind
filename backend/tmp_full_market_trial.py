"""临时手动实例：盘中试跑全市场快照循环（验证后 kill；不进入 trade 服务）。"""

import asyncio
import logging

from backend.services.live_trading.services.tdx_full_market_feed import (
    _status,
    run_tdx_full_market_feed_task,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
)


async def main() -> None:
    task = asyncio.create_task(run_tdx_full_market_feed_task())
    while True:
        await asyncio.sleep(15)
        seg = _status()
        print(
            "[trial]",
            {k: seg.get(k) for k in ("rounds", "last_rows", "written",
                                     "last_round_s", "last_at", "last_error")},
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(main())
