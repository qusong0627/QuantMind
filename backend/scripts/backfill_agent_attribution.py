#!/usr/bin/env python3
"""把对账单回灌的 orders 补上 agent 归属（2026-12-01 数据事故的恢复工具）。

两段来源，优先级从高到低：

1. **精确**（--exact）：arena 文件台账 ``logs/live_trade_*.jsonl`` 的
   ``fill_confirm`` 行同时带 ``order_id``（= 券商委托编号）与 ``agent``——
   直接按 ``orders.exchange_order_id`` 回填。仅覆盖旧栈退役（09-29）之前。

2. **推定**（--heuristic）：迁移后的委托只存在于券商侧（无备注），但每个 agent 的
   决策日志 ``agent_data_astock/<agent>/log/<date>/log.jsonl`` 含每一轮的
   ``{"action":"BUY/SELL","code":...}`` 决策块。按「同一交易日、同代码同方向、
   决策时间早于成交且间隔 ≤ 4h、就近优先、一个决策只认一单」匹配。

   推定的行在 remarks 追加 ``[归属:决策日志推定]``，精确匹配的追加
   ``[归属:文件台账精确]``；未匹配的保持无归属（可能是人工/守护/强平单）。
   ⚠ 推定为启发式，不是柜台凭证——按「无实测不外推」纪律，消费方须视其为**待验证**。

用法（容器内）::

    docker exec quantmind python3 backend/scripts/backfill_agent_attribution.py            # dry-run
    docker exec quantmind python3 backend/scripts/backfill_agent_attribution.py --apply    # 写库

幂等：只处理 ``agent 为空`` 的 orders；重跑不会覆盖已归属的行。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_MARK_IMPORT = "对账单回灌(20261201)"
_MAX_GAP = timedelta(hours=4)
_TOLERANCE = timedelta(minutes=5)


def _extract_json_blocks(text: str) -> list:
    """提取 ```json ... ``` 围栏内可解析的 JSON（对象或数组，块内允许对象包数组）。"""
    out: list = []
    idx = 0
    while True:
        start = text.find("```json", idx)
        if start < 0:
            return out
        body_start = text.find("\n", start)
        if body_start < 0:
            return out
        end = text.find("```", body_start + 1)
        if end < 0:
            return out
        try:
            out.append(json.loads(text[body_start + 1:end].strip()))
        except ValueError:
            pass
        idx = end + 3


def _walk_decision_items(node):
    """递归找 {action, code} 形状的决策项。"""
    if isinstance(node, dict):
        if "action" in node and "code" in node:
            yield node
            return
        for v in node.values():
            yield from _walk_decision_items(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_decision_items(v)


def _logs_dir() -> Path:
    from backend.services.agent_arena.arena_config import logs_dir
    return logs_dir()


def _astock_dir() -> Path:
    from backend.services.agent_arena.arena_config import data_root
    return data_root() / "agent_data_astock"


def load_exact_map() -> dict[str, str]:
    """live_trade_*.jsonl → {委托编号: agent}。"""
    out: dict[str, str] = {}
    for path in glob.glob(str(_logs_dir() / "live_trade_*.jsonl")):
        try:
            lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
        except OSError:
            continue
        for ln in lines:
            try:
                o = json.loads(ln)
            except ValueError:
                continue
            oid, agent = str(o.get("order_id") or "").strip(), str(o.get("agent") or "").strip()
            if oid and agent:
                out[oid] = agent
    return out


def load_decision_events(days: set[str]) -> list[dict]:
    """→ [{ts, agent, action, code}]（BUY/SELL only，按 ts 升序）。"""
    events: list[dict] = []
    for path in glob.glob(str(_astock_dir() / "*" / "log" / "*" / "log.jsonl")):
        parts = Path(path).parts
        agent, day = parts[-4], parts[-2]
        if day not in days:
            continue
        try:
            lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
        except OSError:
            continue
        for ln in lines:
            try:
                o = json.loads(ln)
            except ValueError:
                continue
            ts = str(o.get("timestamp") or "")
            try:
                # 统一按北京墙钟（naive）比较：orders.submitted_at/filled_at 同为 naive
                t = datetime.fromisoformat(ts).replace(tzinfo=None)
            except ValueError:
                continue
            text = "\n".join(
                str(m.get("content") or "")
                for m in (o.get("new_messages") or [])
                if m.get("role") == "assistant"
            )
            for blk in _extract_json_blocks(text):
                for item in _walk_decision_items(blk):
                    action = str(item.get("action") or "").strip().upper()
                    code = str(item.get("code") or "").strip()
                    if action in ("BUY", "SELL") and code:
                        events.append({"ts": t, "agent": agent, "action": action, "code": code})
    events.sort(key=lambda e: e["ts"])
    return events


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="回填 orders.agent（精确+推定）")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--exact", action="store_true", help="只做文件台账精确匹配")
    ap.add_argument("--heuristic", action="store_true", help="只做决策日志推定")
    args = ap.parse_args(argv)
    do_exact = args.exact or not args.heuristic
    do_heur = args.heuristic or not args.exact

    import psycopg2

    conn = psycopg2.connect(
        host=os.getenv("DB_HOST", "db"), port=int(os.getenv("DB_PORT", "5432")),
        user=os.getenv("DB_USER", "quantmind"), password=os.getenv("DB_PASSWORD", ""),
        dbname=os.getenv("DB_NAME", "quantmind"),
    )
    exact_hit = heur_hit = 0
    try:
        with conn, conn.cursor() as cur:
            if do_exact:
                exact = load_exact_map()
                cur.execute(
                    "select order_id, exchange_order_id from orders "
                    "where remarks = %s and coalesce(agent,'') = ''", (_MARK_IMPORT,))
                for oid, ext in cur.fetchall():
                    agent = exact.get(str(ext or "").strip())
                    if not agent:
                        continue
                    exact_hit += 1
                    if args.apply:
                        cur.execute(
                            "update orders set agent=%s, remarks=%s, updated_at=now() "
                            "where order_id=%s",
                            (agent, f"{_MARK_IMPORT}[归属:文件台账精确]", oid))
                print(f"[精确] 文件台账可归属 {exact_hit} 单（来源 {len(exact)} 条文件成交）")

            if do_heur:
                cur.execute(
                    "select order_id, exchange_order_id, symbol, side, submitted_at, filled_at "
                    "from orders where remarks like %s and coalesce(agent,'') = ''",
                    (f"{_MARK_IMPORT}%",))
                rows = cur.fetchall()
                days = {str(r[5] or r[4])[:10] for r in rows if (r[5] or r[4])}
                events = load_decision_events(days)
                print(f"[推定] 待归属 {len(rows)} 单，扫描 {len(days)} 个交易日、{len(events)} 条 BUY/SELL 决策")
                used: set[int] = set()
                for oid, _ext, sym, side, sub, fil in rows:
                    t = fil or sub
                    if not t:
                        continue
                    action = "BUY" if str(side).lower() == "buy" else "SELL"
                    best, best_idx = None, -1
                    for i, e in enumerate(events):
                        if i in used or e["action"] != action or e["code"] != sym:
                            continue
                        gap = t - e["ts"]
                        if timedelta(0) - _TOLERANCE <= gap <= _MAX_GAP:
                            if best is None or e["ts"] > best["ts"]:
                                best, best_idx = e, i
                    if not best:
                        continue
                    used.add(best_idx)
                    heur_hit += 1
                    if args.apply:
                        cur.execute(
                            "update orders set agent=%s, remarks=%s, updated_at=now() "
                            "where order_id=%s",
                            (best["agent"], f"{_MARK_IMPORT}[归属:决策日志推定] → {best['ts']:%H:%M}", oid))
                print(f"[推定] 匹配成功 {heur_hit}/{len(rows)} 单")
            if args.apply:
                conn.commit()
    finally:
        conn.close()
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] 精确 {exact_hit} + 推定 {heur_hit} = {exact_hit + heur_hit} 单已归属")
    if not args.apply:
        print("确认无误后加 --apply 写库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
