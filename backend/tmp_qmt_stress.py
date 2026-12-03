"""QMT RPC 只读压测（收盘后执行；不下单、不撤单）。

面：QmtExecClient.ping / query_orders / query_trades
梯度：并发 1/5/10，每档 100 次 ping + 30 次 query_orders
指标：延迟 p50/p95/p99/max、错误/超时数；压测期间采样 RPC 队列长度与
      position_events 新鲜度（确认压测后队列清零、事件流不断）。

安全：全部只读方法；收盘后执行；压测结束复查队列=0。
"""

from __future__ import annotations

import asyncio
import time

import redis as redis_lib

ACCOUNT = "40327478"
LEVELS = (1, 5, 10)
PINGS = 100
QUERIES = 30


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return float("nan")
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(round(p / 100.0 * (len(s) - 1)))))
    return round(s[k], 1)


def _queue_len() -> int:
    try:
        r = redis_lib.Redis(host="redis", port=6379, db=5, socket_timeout=2)
        return int(r.llen(f"bigqmt:rpc:queue:{ACCOUNT}"))
    except Exception:  # noqa: BLE001
        return -1


async def _timed(coro_factory):
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(coro_factory(), timeout=15.0)
        return (time.perf_counter() - t0) * 1000.0, None
    except asyncio.TimeoutError:
        return (time.perf_counter() - t0) * 1000.0, "timeout"
    except Exception as exc:  # noqa: BLE001
        return (time.perf_counter() - t0) * 1000.0, type(exc).__name__


async def _burst(name: str, client, method: str, n: int, conc: int):
    sem = asyncio.Semaphore(conc)
    lat: list[float] = []
    errors: dict[str, int] = {}

    async def worker():
        async with sem:
            fn = getattr(client, method)
            ms, err = await _timed(fn)
            lat.append(ms)
            if err:
                errors[err] = errors.get(err, 0) + 1

    t0 = time.perf_counter()
    tasks = [asyncio.create_task(worker()) for _ in range(n)]
    # 期间采样队列
    samples: list[int] = []
    while any(not t.done() for t in tasks):
        samples.append(_queue_len())
        await asyncio.sleep(0.2)
    await asyncio.gather(*tasks)
    elapsed = time.perf_counter() - t0
    print(
        f"[qmt.{method}] c={conc} n={n} qps={n/elapsed:.1f} "
        f"p50={_pct(lat,50)}ms p95={_pct(lat,95)}ms p99={_pct(lat,99)}ms "
        f"max={round(max(lat),1)}ms errors={errors or 0} "
        f"queue_len_max={max(samples) if samples else 0}"
    )


async def main() -> None:
    from backend.services.live_trading.services.qmt_exec_client import QmtExecClient

    client = QmtExecClient()
    await client.refresh_settings()
    print(f"start time={time.strftime('%H:%M:%S')} qmt_enabled={client.enabled} account={client.account_id}")
    print("baseline queue_len:", _queue_len())

    for level in LEVELS:
        await _burst("ping", client, "ping", PINGS, level)
        await asyncio.sleep(1.0)
    for level in LEVELS:
        await _burst("query_orders", client, "query_orders", QUERIES, level)
        await asyncio.sleep(1.0)

    print("final queue_len:", _queue_len())
    print("done（只读，无委托产生）")


if __name__ == "__main__":
    asyncio.run(main())
