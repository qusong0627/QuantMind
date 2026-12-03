"""250 桥行情接口压测（收盘后执行；并发梯度 × 延迟分位 / 错误率 / 限流命中）。

设计：
  - 接口 1：get_market_snapshot（单票五档快照）
  - 接口 2：get_pricevol（1500 只批量）
  - 并发梯度 1/5/10/20，每档 100 请求，线程池
  - 全程按请求记录延迟；统计 p50/p95/p99/max、成功/失败/HTTP429
  - 每档结束记录桥 health 的 rate budget 水位（若可读）

安全：只读接口；收盘后执行（15:00 后），与 15:31 tdx_ingest 档错开；
压测结束等待令牌桶恢复（约 60-120s）后复查 health。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import redis as redis_lib

BRIDGE_URL = os.getenv("TDX_BRIDGE_URL", "http://192.168.31.250:8550").rstrip("/")
TOKEN = os.getenv("TDX_BRIDGE_TOKEN", "")

LEVELS = (1, 5, 10, 20)
REQUESTS = 100
SNAPSHOT_CODE = "600036.SH"
PRICEVOL_CODES = [f"{i:06d}.SZ" for i in range(1, 1501)]


class _PrimarySourceMonitor(threading.Thread):
    """压测期间采样盘中主源健康：热集 feed 心跳 + 快照新鲜度（每 2s）。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.stop_flag = False
        self.feed_ages: list[float] = []
        self.snap_max_ages: list[float] = []
        try:
            self.r0 = redis_lib.Redis(host="redis", port=6379, db=0, socket_timeout=2)
            self.r3 = redis_lib.Redis(host="redis", port=6379, db=3, socket_timeout=2)
        except Exception:  # noqa: BLE001
            self.r0 = self.r3 = None

    def run(self) -> None:
        while not self.stop_flag:
            try:
                if self.r0 is not None:
                    v = self.r0.get("qm:sched:hb:tdx_hot_set_feed")
                    if v:
                        self.feed_ages.append(time.time() - float(v))
                if self.r3 is not None:
                    keys = list(self.r3.scan_iter("market:snapshot:*", count=200))[:30]
                    now = time.time()
                    ages = []
                    for k in keys:
                        ts = self.r3.hget(k, "timestamp")
                        if ts:
                            ages.append(now - float(ts))
                    if ages:
                        self.snap_max_ages.append(max(ages))
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2.0)

    def summary(self) -> str:
        def _stat(vals: list[float]) -> str:
            if not vals:
                return "n/a"
            return (
                f"n={len(vals)} max={max(vals):.0f}s "
                f"p50={sorted(vals)[len(vals)//2]:.0f}s"
            )

        return (
            f"主源影响: feed心跳age {_stat(self.feed_ages)} | "
            f"快照最大age {_stat(self.snap_max_ages)}"
        )


def _call(method: str, params: dict) -> tuple[float, int, bool]:
    """返回 (延迟ms, http状态, 业务成功)。"""
    data = json.dumps({"method": method, "params": params}).encode()
    req = urllib.request.Request(
        BRIDGE_URL + "/api/v1/tdx/call",
        data=data,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            body = json.loads(resp.read().decode())
            ok = bool(body.get("success"))
            return (time.perf_counter() - t0) * 1000.0, resp.status, ok
    except urllib.error.HTTPError as exc:
        return (time.perf_counter() - t0) * 1000.0, exc.code, False
    except Exception:  # noqa: BLE001
        return (time.perf_counter() - t0) * 1000.0, -1, False


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return float("nan")
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(round(p / 100.0 * (len(s) - 1)))))
    return round(s[k], 1)


def _burst(name: str, method: str, params: dict, concurrency: int, n: int) -> None:
    t0 = time.perf_counter()
    lat: list[float] = []
    ok = 0
    code429 = 0
    fail = 0
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(_call, method, params) for _ in range(n)]
        for f in futures:
            ms, code, success = f.result()
            lat.append(ms)
            if success:
                ok += 1
            elif code == 429:
                code429 += 1
            else:
                fail += 1
    elapsed = time.perf_counter() - t0
    print(
        f"[{name}] c={concurrency} n={n} qps={n/elapsed:.1f} "
        f"ok={ok} 429={code429} fail={fail} "
        f"p50={_pct(lat,50)}ms p95={_pct(lat,95)}ms p99={_pct(lat,99)}ms "
        f"max={round(max(lat),1)}ms"
    )


def _health_budget() -> str:
    try:
        req = urllib.request.Request(
            BRIDGE_URL + "/api/v1/health",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            body = json.loads(resp.read().decode())
        for key in ("tdx", "rate", "budget"):
            seg = body.get(key)
            if isinstance(seg, dict):
                picked = {
                    k: seg.get(k)
                    for k in (
                        "day_count",
                        "day_limit",
                        "day_remaining",
                        "denied_sec",
                        "denied_day",
                    )
                    if k in seg
                }
                if picked:
                    return f"{key}: {picked}"
        return "health 可读（无预算字段）"
    except Exception as exc:  # noqa: BLE001
        return f"health 不可读: {exc}"


def main() -> None:
    print(f"bridge={BRIDGE_URL}  time={time.strftime('%Y-%m-%d %H:%M:%S')}")
    monitor = _PrimarySourceMonitor()
    monitor.start()
    try:
        for level in LEVELS:
            _burst("get_market_snapshot", "get_market_snapshot", {"stock_code": SNAPSHOT_CODE}, level, REQUESTS)
            time.sleep(1.0)
        print("budget after snapshot:", _health_budget())
        for level in LEVELS:
            _burst("get_pricevol(1500)", "get_pricevol", {"stock_list": PRICEVOL_CODES}, level, REQUESTS)
            time.sleep(1.0)
        print("budget after pricevol:", _health_budget())
        # L2 capture / 深度面接口（单票）
        for level in (1, 5, 10):
            _burst("get_more_info", "get_more_info", {"stock_code": SNAPSHOT_CODE}, level, 50)
            time.sleep(1.0)
        for level in (1, 5, 10):
            _burst("get_exday_data", "get_exday_data", {"stock_code": SNAPSHOT_CODE, "count": 1}, level, 50)
            time.sleep(1.0)
        print("budget after l2-face:", _health_budget())
    finally:
        monitor.stop_flag = True
        monitor.join(timeout=5)
        print(monitor.summary())
    print("done; 等待令牌桶恢复后复查 health 再执行 15:31 档")


if __name__ == "__main__":
    main()
