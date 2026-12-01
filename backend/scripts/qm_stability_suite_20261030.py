"""QMT 管道桥多方位稳定性测试（2026-10-30）。

覆盖：
  A. 查询延迟分布：20 次 query_orders，p50/p95/max
  B. 突发挂单：15 笔买入限价（挂不上）连续提交，测受理成功率/延迟
  C. 批量撤单：对 B 的 15 笔一次性全撤，测撤单成功率/延迟
  D. 成交-撤单竞态：买 100 @ ask1 后立刻撤，终态必须是 FILLED 或 CANCELLED（不能悬空）
  E. 管道健康：每 2s 采一次 pos_age/order_age/trade_age/queue_len，观察抖动

安全约束：
  - 挂单价一律在桥侧 ±5% 偏离闸内且不成交（601398 昨收×0.98）；
  - 成交竞态用 002851（100 股，市价买，约 ¥7.9k）；
  - 任何超时不重试，只查询核对；结束时把所有挂单撤干净。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time
import urllib.request
from typing import Any

import redis as redis_lib
from backend.services.live_trading.services.qmt_exec_client import (
    QmtExecClient,
    QmtExecError,
)

BRIDGE_URL = os.getenv("TDX_BRIDGE_URL", "http://192.168.31.250:8550").rstrip("/")
BRIDGE_TOKEN = os.getenv("TDX_BRIDGE_TOKEN", "")
TAG = "stab2-" + time.strftime("%Y%m%d-%H%M%S")
BURST_SYMBOL = "601398.SH"
RACE_SYMBOL = "002851.SZ"
BURST_N = 15


def _http(path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{BRIDGE_URL}{path}",
        data=data,
        headers={
            "Authorization": f"Bearer {BRIDGE_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
        return json.loads(resp.read().decode())


def _quote(symbol: str) -> dict:
    payload = _http(f"/api/v1/market/quote?code={symbol}&source=tdx")
    return (payload.get("data") or {}).get("data") or {}


def _metrics(r: Any) -> dict:
    try:
        raw = r.hgetall("qm:qmt:pipe:metrics")
        return {
            k: raw.get(k)
            for k in (
                "pos_age_s",
                "order_age_s",
                "trade_age_s",
                "queue_len",
                "last_error",
            )
        }
    except Exception:
        return {}


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(p / 100.0 * (len(ordered) - 1)))))
    return ordered[idx]


async def case_query_latency(c: QmtExecClient) -> dict:
    print("\n[A] query_orders ×20 延迟分布")
    lat, errs = [], 0
    for _ in range(20):
        t0 = time.monotonic()
        try:
            await c.query_orders()
            lat.append((time.monotonic() - t0) * 1000)
        except QmtExecError as exc:
            errs += 1
            print(f"   err {str(exc)[:80]}")
        await asyncio.sleep(0.15)
    res = {
        "case": "query_latency",
        "n": len(lat),
        "errors": errs,
        "p50_ms": round(statistics.median(lat), 1) if lat else None,
        "p95_ms": round(pct(lat, 95), 1) if lat else None,
        "max_ms": round(max(lat), 1) if lat else None,
    }
    print("  ", json.dumps(res, ensure_ascii=False))
    return res


async def case_burst_place(c: QmtExecClient, price: float) -> tuple[dict, list[dict]]:
    print(f"\n[B] 突发挂单 ×{BURST_N}（{BURST_SYMBOL} 买 100 @ {price}）")
    placed, lat = [], []
    for i in range(BURST_N):
        t0 = time.monotonic()
        try:
            r = await c.submit_order(
                symbol=BURST_SYMBOL,
                side="BUY",
                quantity=100,
                order_type="LIMIT",
                price=price,
                client_order_id=f"{TAG}-burst-{i}",
            )
            lat.append((time.monotonic() - t0) * 1000)
            placed.append({"i": i, "order_id": r.get("order_id")})
            print(f"   #{i} {round(lat[-1], 1)}ms -> {r.get('order_id')}")
        except QmtExecError as exc:
            print(f"   #{i} 失败 {exc.code}: {str(exc)[:90]}")
            placed.append({"i": i, "error": f"{exc.code}: {str(exc)[:120]}"})
        await asyncio.sleep(0.35)
    res = {
        "case": "burst_place",
        "requested": BURST_N,
        "accepted": sum(1 for p in placed if p.get("order_id")),
        "p50_ms": round(statistics.median(lat), 1) if lat else None,
        "max_ms": round(max(lat), 1) if lat else None,
    }
    print("  ", json.dumps(res, ensure_ascii=False))
    return res, placed


async def case_bulk_cancel(c: QmtExecClient, placed: list[dict]) -> dict:
    ids = [p["order_id"] for p in placed if p.get("order_id")]
    print(f"\n[C] 批量撤单 ×{len(ids)}")
    ok, fail, lat = 0, 0, []
    for oid in ids:
        t0 = time.monotonic()
        try:
            await c.cancel_order(order_id=str(oid), symbol=BURST_SYMBOL)
            ok += 1
            lat.append((time.monotonic() - t0) * 1000)
        except QmtExecError as exc:
            fail += 1
            print(f"   cancel {oid} 失败: {str(exc)[:90]}")
        await asyncio.sleep(0.25)
    # 终态核对
    await asyncio.sleep(1.0)
    status: dict[str, int] = {}
    try:
        for o in await c.query_orders():
            if str(o.get("order_id")) in {str(i) for i in ids}:
                status[str(o.get("status"))] = status.get(str(o.get("status")), 0) + 1
    except QmtExecError as exc:
        print(f"   终态查询失败: {str(exc)[:80]}")
    res = {
        "case": "bulk_cancel",
        "requested": len(ids),
        "ok": ok,
        "fail": fail,
        "p50_ms": round(statistics.median(lat), 1) if lat else None,
        "max_ms": round(max(lat), 1) if lat else None,
        "final_status": status,
    }
    print("  ", json.dumps(res, ensure_ascii=False))
    return res


async def case_cancel_race(c: QmtExecClient) -> dict:
    print(f"\n[D] 成交-撤单竞态（{RACE_SYMBOL} 市价买 100 后立刻撤）")
    t0 = time.monotonic()
    try:
        r = await c.submit_order(
            symbol=RACE_SYMBOL,
            side="BUY",
            quantity=100,
            order_type="MARKET",
            price=0.0,
            client_order_id=f"{TAG}-race",
        )
    except QmtExecError as exc:
        res = {"case": "cancel_race", "error": f"{exc.code}: {str(exc)[:120]}"}
        print("  ", json.dumps(res, ensure_ascii=False))
        return res
    accept_ms = (time.monotonic() - t0) * 1000
    oid = r.get("order_id")
    cancelled = False
    try:
        await c.cancel_order(order_id=str(oid), symbol=RACE_SYMBOL)
        cancelled = True
    except QmtExecError as exc:
        print(f"   撤单返回 {str(exc)[:90]}")
    final = "UNKNOWN"
    for _ in range(20):
        await asyncio.sleep(0.4)
        try:
            for o in await c.query_orders():
                if str(o.get("order_id")) == str(oid):
                    final = str(o.get("status") or "")
                    break
        except QmtExecError:
            pass
        if final in ("FILLED", "CANCELLED", "REJECTED"):
            break
    res = {
        "case": "cancel_race",
        "order_id": oid,
        "accept_ms": round(accept_ms, 1),
        "cancel_ok": cancelled,
        "final_status": final,
        "expected": "FILLED 或 CANCELLED（不允许悬空）",
    }
    print("  ", json.dumps(res, ensure_ascii=False))
    return res


async def case_health(c: QmtExecClient, r: Any, seconds: float = 20.0) -> dict:
    print(f"\n[E] 管道健康采样 {seconds:.0f}s")
    samples = []
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        samples.append(_metrics(r))
        await asyncio.sleep(2.0)
    pos = [float(s.get("pos_age_s") or 0) for s in samples if s.get("pos_age_s")]
    queue = [int(float(s.get("queue_len") or 0)) for s in samples if s.get("queue_len")]
    errs = [s.get("last_error") for s in samples if s.get("last_error")]
    res = {
        "case": "health",
        "samples": len(samples),
        "pos_age_max_s": round(max(pos), 1) if pos else None,
        "queue_max": max(queue) if queue else None,
        "last_error": errs[-1] if errs else "",
    }
    print("  ", json.dumps(res, ensure_ascii=False))
    return res


async def main(live: bool) -> int:
    client = QmtExecClient.from_env()
    await client.refresh_settings()
    r = redis_lib.Redis(host="redis", port=6379, db=5, decode_responses=True)
    print("mode:", "LIVE" if live else "DRY-RUN", "TAG:", TAG)
    q = _quote(BURST_SYMBOL)
    pre = float(q.get("prev_close") or 0)
    price = round(pre * 0.98, 2)
    print(f"{BURST_SYMBOL} pre={pre} 挂单价={price}")
    if not live:
        print("PLAN: A query×20 / B burst×15 / C cancel×15 / D race / E health 20s")
        return 0

    results = []
    results.append(await case_query_latency(client))
    burst_res, placed = await case_burst_place(client, price)
    results.append(burst_res)
    results.append(await case_bulk_cancel(client, placed))
    results.append(await case_cancel_race(client))
    results.append(await case_health(client, r, 20.0))

    print("\n=== 汇总 ===")
    for res in results:
        print(json.dumps(res, ensure_ascii=False))
    with open("/tmp/qm_stability_suite_20261030.json", "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=1, default=str)
    print("结果 -> /tmp/qm_stability_suite_20261030.json")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    args = ap.parse_args()
    raise SystemExit(asyncio.run(main(args.live)))
