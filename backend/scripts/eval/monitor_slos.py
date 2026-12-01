"""监控 SLO 批处理（P2-4）：读取最新评分卡 → 逐对象评估 → 事件/降险建议。

用法：python backend/scripts/eval/monitor_slos.py [--apply-derisk] [--json]
默认只写事件与 Redis 建议键；``--apply-derisk`` 才会把治理对象状态置 de_risked
（仍不改交易参数；交易侧读取建议键需单独授权）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

OBJECT_TYPES = ("factor", "model", "strategy", "account", "live_account", "daily_selection")


async def load_latest_scores(*, limit: int = 2000) -> list[dict[str, Any]]:
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    async with get_session(read_only=True) as session:
        rows = (
            await session.execute(
                _text(
                    "SELECT DISTINCT ON (object_type, object_id) "
                    "object_type, object_id, snapshot_date, score, grade, "
                    "dimensions, inputs_version "
                    "FROM eval_scores WHERE object_type = ANY(:types) "
                    "AND snapshot_date = CURRENT_DATE "
                    "ORDER BY object_type, object_id, snapshot_date DESC, created_at DESC "
                    "LIMIT :n"
                ),
                {"types": list(OBJECT_TYPES), "n": max(1, int(limit))},
            )
        ).mappings().all()
    return [dict(r) for r in rows]


async def run(
    *,
    apply_derisk: bool = False,
    limit: int = 2000,
    write: bool = True,
    close: bool = True,
) -> dict[str, Any]:
    from backend.shared.database_manager_v2 import close_database
    from backend.shared.eval_monitor import evaluate_metrics, extract_metrics, record_breach

    try:
        rows = await load_latest_scores(limit=limit)
        results: list[dict[str, Any]] = []
        for row in rows:
            object_type = str(row["object_type"])
            object_id = str(row["object_id"])
            metrics = extract_metrics(
                object_type, row.get("dimensions") or {}, row.get("inputs_version") or {}
            )
            evaluation = evaluate_metrics(object_type, metrics)
            if evaluation.get("status") in {"warn", "breach"} and write:
                recorded = await record_breach(
                    object_type=object_type,
                    object_id=object_id,
                    tenant_id="default",
                    evaluation=evaluation,
                    apply_derisk=apply_derisk,
                )
            else:
                recorded = {
                    "status": evaluation.get("status"),
                    "recorded": False,
                    **({"dry_run": True} if not write else {}),
                }
            results.append(
                {
                    "object_type": object_type,
                    "object_id": object_id,
                    "score": row.get("score"),
                    "grade": row.get("grade"),
                    "metrics": metrics,
                    **evaluation,
                    **recorded,
                }
            )
        counts: dict[str, int] = {}
        for item in results:
            status = str(item.get("status") or "unrated")
            counts[status] = counts.get(status, 0) + 1
        return {
            "objects": len(results),
            "counts": counts,
            "breached": [r for r in results if r.get("status") == "breach"],
            "warned": [r for r in results if r.get("status") == "warn"],
            "results": results,
        }
    finally:
        if close:
            await close_database()


def main() -> int:
    parser = argparse.ArgumentParser(description="监控 SLO（P2-4）")
    parser.add_argument("--apply-derisk", action="store_true")
    parser.add_argument(
        "--no-write", action="store_true", help="只扫描不写治理事件/Redis（演练）"
    )
    parser.add_argument("--limit", type=int, default=2000)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    summary = asyncio.run(
        run(
            apply_derisk=args.apply_derisk,
            limit=args.limit,
            write=not args.no_write,
        )
    )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    else:
        print(
            f"SLO 扫描：{summary['objects']} 个对象；"
            + "；".join(f"{k}={v}" for k, v in summary["counts"].items())
        )
        for item in summary["breached"][:20]:
            print(
                f"  BREACH {item['object_type']}:{item['object_id']} "
                f"{item.get('breached')}"
            )
        for item in summary["warned"][:20]:
            print(
                f"  WARN   {item['object_type']}:{item['object_id']} "
                f"{item.get('warned')}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
