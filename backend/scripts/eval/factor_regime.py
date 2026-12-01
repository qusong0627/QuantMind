"""因子 regime 稳定性（P1-1）：日 IC 按市场状态分桶。

直接复用 ``regime_buckets.bucket_of`` 的弱区谓词（唯一实现）与
``regime_daily_store.load_states_sync`` 的时间线；本模块只负责
「因子日期归一 → 分桶 → 评分」。

纪律：无 regime 时间线 / 市场无指数口径 → 缺省 + note，不拿沪深300 顶替；
桶内不足 15 天不下「弱区」结论（与模型卡同一门槛）。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from backend.shared.market_regime import REGIME_INDEX_BY_MARKET, STATES
from backend.shared.regime_buckets import MIN_BUCKET_DAYS, bucket_of, is_weak_bucket


def _iso_day(raw: Any) -> str:
    text = str(raw)
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return text[:10]


def regime_ic_block(
    ic_by_date: Iterable[Any],
    *,
    market: str = "CN",
    states: dict[str, str] | None = None,
) -> dict[str, Any]:
    """日 IC（``{date,value}`` 或 ``(date,value)``）→ 牛/熊/震荡分桶 + 弱区。"""
    market_key = str(market or "CN").upper()
    if market_key not in REGIME_INDEX_BY_MARKET:
        return {
            "available": False,
            "market": market_key,
            "reason": f"{market_key} 无 regime 指数口径（不拿 000300 冒充）",
        }
    if not states:
        try:
            from backend.shared.regime_daily_store import load_states_sync

            states = load_states_sync(market_key)
        except Exception as exc:  # noqa: BLE001 — 区块缺省，评分照常
            return {
                "available": False,
                "market": market_key,
                "reason": f"regime 时间线不可读: {type(exc).__name__}: {exc}",
            }
    if not states:
        return {
            "available": False,
            "market": market_key,
            "reason": "qm_regime_daily 无行（回填未跑：regime_backfill.py）",
        }
    points = []
    for item in ic_by_date or []:
        if isinstance(item, dict):
            day, value = item.get("date"), item.get("value")
        else:
            day, value = item[0], item[1]
        if day is None or value is None:
            continue
        try:
            points.append((_iso_day(day), float(value)))
        except (TypeError, ValueError):
            continue
    if not points:
        return {
            "available": False,
            "market": market_key,
            "reason": "因子日 IC 序列为空",
        }
    buckets = {state: bucket_of(points, states, state) for state in STATES}
    covered = [s for s, b in buckets.items() if int(b.get("n_days") or 0) >= MIN_BUCKET_DAYS]
    weak = [s for s, b in buckets.items() if is_weak_bucket(b)]
    matched = sum(
        1 for day, _v in points if states.get(day) is not None
    )
    return {
        "available": True,
        "market": market_key,
        "buckets": buckets,
        "covered_states": covered,
        "weak_states": weak,
        "n_points": len(points),
        "n_matched": matched,
        "coverage": round(matched / len(points), 4) if points else None,
        "min_bucket_days": MIN_BUCKET_DAYS,
        "note": (
            "按信号日 join qm_regime_daily；未匹配日期不计入任何桶。"
            "弱区谓词：mean_ic≤0 且 n_days≥15。"
        ),
    }


def score_regime_block(block: dict[str, Any]) -> tuple[float | None, bool, dict[str, Any]]:
    """regime 稳定性分数（0-100）与红线（≥2 个有效桶 IC≤0）。"""
    from backend.shared.eval_scoring import score_from_thresholds

    if not block.get("available"):
        return None, False, {
            "insufficient": True,
            "note": block.get("reason"),
            "market": block.get("market"),
        }
    covered = block.get("covered_states") or []
    if len(covered) < 2:
        return None, False, {
            "insufficient": True,
            "note": (
                f"有效状态桶不足（{len(covered)} < 2；每桶需 ≥{block.get('min_bucket_days')} 天）"
            ),
            "buckets": block.get("buckets"),
        }
    means = [
        float(block["buckets"][s]["mean_ic"])
        for s in covered
        if block["buckets"][s].get("mean_ic") is not None
    ]
    min_mean = min(means) if means else None
    spread = (max(means) - min(means)) if len(means) >= 2 else None
    mean_score = score_from_thresholds(
        min_mean, [(-0.02, 0.0), (0.0, 30.0), (0.02, 60.0), (0.05, 85.0), (0.10, 100.0)]
    )
    spread_score = score_from_thresholds(
        -float(spread or 0.0),
        [(-0.20, 0.0), (-0.10, 40.0), (-0.05, 70.0), (0.0, 100.0)],
    )
    total = round(0.7 * float(mean_score or 0.0) + 0.3 * float(spread_score or 0.0), 2)
    weak = block.get("weak_states") or []
    red = len(weak) >= 2
    detail = {
        "insufficient": False,
        "market": block.get("market"),
        "buckets": block.get("buckets"),
        "covered_states": covered,
        "weak_states": weak,
        "min_segment_mean_ic": min_mean,
        "spread": spread,
        "coverage": block.get("coverage"),
        "mean_score": mean_score,
        "spread_score": spread_score,
    }
    if red:
        detail["red_line"] = (
            f"弱区状态 ≥2（{'、'.join(weak)}）：因子只在单一 regime 有效，不能当全天候信号"
        )
    return total, red, detail
