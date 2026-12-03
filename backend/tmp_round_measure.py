"""实测：通达信全市场快照一轮的端到端耗时（脚本清单→get_pricevol→Redis 写）。

用于评估「10 秒一轮全市场热快照」方案可行性。只读取数 + 写 Redis 快照（收盘后无害）。
"""

import json
import os
import time
import urllib.request

import redis as redis_lib

BRIDGE = os.getenv("TDX_BRIDGE_URL", "http://192.168.31.250:8550")
TOKEN = os.getenv("TDX_BRIDGE_TOKEN", "")


def call(method: str, params: dict) -> dict:
    req = urllib.request.Request(
        BRIDGE + "/api/v1/tdx/call",
        data=json.dumps({"method": method, "params": params}).encode(),
        headers={
            "Authorization": "Bearer " + TOKEN,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
        return json.loads(resp.read().decode())


def main() -> None:
    t0 = time.perf_counter()
    lst = call("get_stock_list", {"market": 5, "list_type": 1})
    codes = [
        str(x.get("Code"))
        for x in ((lst.get("result") or {}).get("Value") or [])
        if x.get("Code")
    ]
    t_list = (time.perf_counter() - t0) * 1000
    print(f"stock_list: {len(codes)} codes, {t_list:.0f}ms")

    t0 = time.perf_counter()
    pv = call("get_pricevol", {"stock_list": codes})
    vals = (pv.get("result") or {}).get("Value") or {}
    t_pv = (time.perf_counter() - t0) * 1000
    print(f"get_pricevol: {len(vals)} rows, {t_pv:.0f}ms")

    r = redis_lib.Redis(host="redis", port=6379, db=3, socket_timeout=5)
    sample = list(vals.items())[:600]
    t0 = time.perf_counter()
    pipe = r.pipeline(transaction=False)
    for code, v in sample:
        key = "market:snapshot:" + str(code).replace(".", "").lower()
        pipe.hset(
            key,
            mapping={
                "Now": str(v.get("Now")),
                "LastClose": str(v.get("LastClose")),
                "Volume": str(v.get("Volume")),
                "source": "tdx_bridge",
                "timestamp": str(int(time.time())),
            },
        )
        pipe.expire(key, 120)
    pipe.execute()
    t_redis = (time.perf_counter() - t0) * 1000
    print(f"redis write {len(sample)} keys: {t_redis:.0f}ms")
    print(f"ONE ROUND total: {t_list + t_pv + t_redis:.0f}ms")


if __name__ == "__main__":
    main()
