"""评分校准（P2-2）：分数桶 → 后续实现结果是否单调。

**回答的问题**：A/B/C 分数真的对应不同的未来表现吗？如果 A 桶的事后超额
不如 B 桶，评分体系本身需要重估。

支持对象与结果口径：
- ``daily_selection``：同日 ``dimensions.realized.detail.mean_excess``（T+1..T+H）；
- ``strategy`` / ``account`` / ``live_account``：
  ``dimensions.performance.detail.excess_annual``（窗口年化超额）；
- 其他对象：缺 ``--outcome-key`` 时跳过（不伪造结果）。

输出写 ``eval_calibration``（幂等：按 object_type/object_id/as_of/window/bucket）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

BUCKETS = (
    ("<60", 0.0, 60.0),
    ("60-70", 60.0, 70.0),
    ("70-85", 70.0, 85.0),
    (">=85", 85.0, 101.0),
)
DEFAULT_OUTCOME = {
    "daily_selection": ("realized", "mean_excess"),
    "strategy": ("performance", "excess_annual"),
    "account": ("performance", "excess_annual"),
    "live_account": ("performance", "excess_annual"),
}


def _as_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _outcome(row: dict[str, Any], dim_key: str, metric_key: str) -> float | None:
    dims = row.get("dimensions") or {}
    detail = ((dims.get(dim_key) or {}).get("detail") or {})
    return _as_float(detail.get(metric_key))


def _spearman(a: np.ndarray, b: np.ndarray) -> float | None:
    if a.size < 3:
        return None
    ra = np.argsort(np.argsort(a)).astype(float)
    rb = np.argsort(np.argsort(b)).astype(float)
    if ra.std() == 0 or rb.std() == 0:
        return None
    return float(np.corrcoef(ra, rb)[0, 1])


def calibrate_rows(
    rows: list[dict[str, Any]],
    *,
    dim_key: str,
    metric_key: str,
) -> dict[str, Any]:
    """评分行 → 分桶统计 + 单调性（纯函数）。"""
    pairs: list[tuple[float, float]] = []
    for row in rows:
        score = _as_float(row.get("score"))
        outcome = _outcome(row, dim_key, metric_key)
        if score is None or outcome is None:
            continue
        pairs.append((score, outcome))
    if len(pairs) < 10:
        return {
            "sufficient": False,
            "reason": f"有效配对 {len(pairs)} < 10",
            "n": len(pairs),
        }
    scores = np.asarray([p[0] for p in pairs], dtype=float)
    outcomes = np.asarray([p[1] for p in pairs], dtype=float)
    bucket_rows: list[dict[str, Any]] = []
    for name, lo, hi in BUCKETS:
        mask = (scores >= lo) & (scores < hi)
        vals = outcomes[mask]
        bucket_rows.append(
            {
                "bucket": name,
                "n": int(vals.size),
                "mean_forward": round(float(vals.mean()), 6) if vals.size else None,
                "hit_rate": round(float(np.mean(vals > 0)), 4) if vals.size else None,
            }
        )
    populated = [b for b in bucket_rows if b["n"] > 0 and b["mean_forward"] is not None]
    means = [float(b["mean_forward"]) for b in populated]
    monotonic = (
        all(b >= a for a, b in zip(means, means[1:], strict=False))
        if len(means) >= 2
        else False
    )
    rho = _spearman(scores, outcomes)
    return {
        "sufficient": True,
        "n": len(pairs),
        "spearman": round(rho, 4) if rho is not None else None,
        "monotonic": bool(monotonic),
        "buckets": bucket_rows,
        "outcome": f"{dim_key}.{metric_key}",
        "note": "分桶按分数升序；monotonic=桶均值不下降",
    }


async def load_rows(
    object_type: str, *, days: int = 180, limit: int = 5000
) -> list[dict[str, Any]]:
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    since = date.today() - timedelta(days=max(30, int(days)))
    async with get_session(read_only=True) as session:
        rows = (
            await session.execute(
                _text(
                    "SELECT object_type, object_id, snapshot_date, score, grade, "
                    "dimensions, inputs_version FROM eval_scores "
                    "WHERE object_type = :ot AND snapshot_date >= :since "
                    "ORDER BY snapshot_date DESC LIMIT :n"
                ),
                {"ot": object_type, "since": since, "n": max(1, int(limit))},
            )
        ).mappings().all()
    return [dict(r) for r in rows]


async def save_calibration(
    *,
    object_type: str,
    as_of: date,
    window_days: int,
    result: dict[str, Any],
) -> int:
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    if not result.get("sufficient"):
        return 0
    written = 0
    async with get_session() as session:
        for bucket in result.get("buckets") or []:
            await session.execute(
                _text(
                    "INSERT INTO eval_calibration "
                    "(object_type, object_id, as_of, window_days, score_bucket, "
                    "n_objects, mean_forward, hit_rate, spearman, monotonic, detail) "
                    "VALUES (:ot, :oid, :asof, :wd, :bucket, :n, :mean, :hit, "
                    ":rho, :mono, CAST(:detail AS jsonb)) "
                    "ON CONFLICT (object_type, object_id, as_of, window_days, score_bucket) "
                    "DO UPDATE SET n_objects=EXCLUDED.n_objects, "
                    "mean_forward=EXCLUDED.mean_forward, hit_rate=EXCLUDED.hit_rate, "
                    "spearman=EXCLUDED.spearman, monotonic=EXCLUDED.monotonic, "
                    "detail=EXCLUDED.detail"
                ),
                {
                    "ot": object_type,
                    "oid": "*",
                    "asof": as_of,
                    "wd": int(window_days),
                    "bucket": bucket["bucket"],
                    "n": int(bucket.get("n") or 0),
                    "mean": bucket.get("mean_forward"),
                    "hit": bucket.get("hit_rate"),
                    "rho": result.get("spearman"),
                    "mono": bool(result.get("monotonic")),
                    "detail": json.dumps(result, ensure_ascii=False, default=str),
                },
            )
            written += 1
        await session.commit()
    return written


async def run(
    object_type: str, *, days: int = 180, save: bool = False, close: bool = True
) -> dict[str, Any]:
    from backend.shared.database_manager_v2 import close_database

    try:
        rows = await load_rows(object_type, days=days)
        dim_key, metric_key = DEFAULT_OUTCOME.get(
            object_type, ("realized", "mean_excess")
        )
        result = calibrate_rows(rows, dim_key=dim_key, metric_key=metric_key)
        written = (
            await save_calibration(
                object_type=object_type,
                as_of=date.today(),
                window_days=days,
                result=result,
            )
            if save
            else 0
        )
        return {
            "object_type": object_type,
            "rows": len(rows),
            **result,
            "saved_rows": written,
        }
    finally:
        if close:
            await close_database()


def main() -> int:
    parser = argparse.ArgumentParser(description="评分校准（P2-2）")
    parser.add_argument(
        "--object-type",
        default="daily_selection",
        choices=sorted(DEFAULT_OUTCOME),
    )
    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--save", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = asyncio.run(run(args.object_type, days=args.days, save=args.save))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(
            f"校准 {result['object_type']}：n={result.get('n')} "
            f"spearman={result.get('spearman')} monotonic={result.get('monotonic')}"
        )
        for bucket in result.get("buckets") or []:
            print(
                f"  {bucket['bucket']}: n={bucket['n']} "
                f"mean={bucket.get('mean_forward')} hit={bucket.get('hit_rate')}"
            )
    return 0 if result.get("sufficient") else 1


if __name__ == "__main__":
    raise SystemExit(main())
