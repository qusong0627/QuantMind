"""模型评分卡（T-P4-05b-2，设计 §2.2）：模型产物 → 五维评分。

数据源：`models/production/<model_id>/metadata.json`——**两代 schema 兼容**：
新代 `metrics.{train,val,test}_{rank_ic,rank_icir}`；旧代 `performance_metrics.test.{mean_ic,icir}`
（alpha158 等存量模型，已实测归一）。

五维与证据（缺维按剩余权重归一，**缺省与「评过」在 detail 里可分辨**）：
- OOS 预测力（30）：metadata test RankIC/ICIR，红线 IC<0.02 或 ICIR<0.3；
- 分层能力（25）/ 稳健性（15）/ 滚动健康（15）/ 换手与成本（15）：
  由 `model_realized.resolve_dims` 按证据优先级实算——
  `pred.parquet(test)` → `metadata.eval_report` → `qm_model_inference_quality`
  → 如实缺省（note 说明缺的是什么）；四条红线见 `model_realized` 各 `score_*`。
  用了哪一级证据记在 `inputs_version.evidence`（降级必留痕）。
ensemble 模型（无 metrics）→ 全部维度缺省、不评分（组件模型各自评分）。

用法：python backend/scripts/eval/model_card.py [--model-id model_qlib] [--save] [--json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.scripts.eval.model_realized import (  # noqa: E402
    DIM_ORDER,
    OFF_DISK_NOTE,
    TIER_NONE,
    insufficient_dims,
    resolve_dims,
)
from backend.scripts.eval.model_audit import (  # noqa: E402
    audit_model_artifact,
    walkforward_stats,
)
from backend.scripts.eval.realized_stats import PredSchemaError  # noqa: E402
from backend.scripts.eval.target_metrics import resolve_target_mode  # noqa: E402
from backend.shared.eval_scoring import (  # noqa: E402
    DimensionScore,
    combine_dimension_scores,
    score_from_thresholds,
)
from backend.shared.eval_series import save_series  # noqa: E402

WEIGHTS = {
    "oos_predictive": 30.0,
    "stratification": 25.0,
    "robustness": 15.0,
    "rolling_health": 15.0,
    "turnover_cost": 15.0,
}
# 核心维：缺任一项不得评 A（剩余权重归一只会造出假 A）
CORE_DIMS = ("oos_predictive", "stratification")
PRODUCTION_DIR = PROJECT_ROOT / "models" / "production"


def extract_oos_metrics(meta: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """OOS 指标归一（两代元数据）：新代 ``metrics.test_rank_ic/icir``，旧代
    ``performance_metrics.test.mean_ic/icir``。→ (metrics, source)。"""
    metrics = dict(meta.get("metrics") or {})
    if (
        metrics.get("test_rank_ic") is not None
        or metrics.get("test_rank_icir") is not None
    ):
        return metrics, "metrics"
    legacy = (meta.get("performance_metrics") or {}).get("test") or {}
    if legacy.get("mean_ic") is not None or legacy.get("icir") is not None:
        metrics.setdefault("test_rank_ic", legacy.get("mean_ic"))
        metrics.setdefault("test_rank_icir", legacy.get("icir"))
        return metrics, "performance_metrics.test"
    return metrics, "metrics" if metrics else "none"


def score_oos(
    metrics: dict[str, Any], *, target_mode: str = "regression"
) -> DimensionScore:
    """OOS 预测力：按目标模式分派。

    - 回归：test RankIC / RankICIR（红线 IC<0.02 或 ICIR<0.3）；
    - 分类：test AUC / Brier skill（红线 AUC<0.55 或 Brier skill<0）；
    - 分位数：test Pinball skill / 覆盖率偏差（红线 skill≤0 或偏差>10%）。
    分类元数据缺 AUC 时退回 RankIC，并在 detail 标注只覆盖排序、不含校准。
    """
    if target_mode == "classification" and metrics.get("test_auc") is not None:
        auc = float(metrics["test_auc"])
        skill = metrics.get("test_brier_skill")
        auc_score = score_from_thresholds(
            auc, [(0.5, 0.0), (0.55, 40.0), (0.60, 65.0), (0.65, 85.0), (0.75, 100.0)]
        )
        skill_score = score_from_thresholds(
            skill, [(0.0, 0.0), (0.02, 40.0), (0.05, 65.0), (0.10, 85.0), (0.20, 100.0)]
        )
        total = round(
            0.6 * (auc_score or 0.0)
            + 0.4 * (skill_score if skill_score is not None else 50.0),
            2,
        )
        red = bool(auc < 0.55 or (skill is not None and float(skill) < 0.0))
        return DimensionScore(
            "oos_predictive",
            "OOS 预测力",
            WEIGHTS["oos_predictive"],
            total,
            red,
            {
                "metric": "classification",
                "test_auc": auc,
                "test_brier": metrics.get("test_brier"),
                "test_brier_skill": skill,
                "test_ece": metrics.get("test_ece"),
                "auc_score": auc_score,
                "brier_skill_score": skill_score,
                "red_line": (
                    "AUC<0.55 或 Brier skill<0（概率排序/校准不成立）" if red else None
                ),
            },
        )
    if target_mode == "quantile" and metrics.get("test_pinball_skill") is not None:
        skill = float(metrics["test_pinball_skill"])
        gap = abs(float(metrics.get("test_coverage_gap") or 0.0))
        skill_score = score_from_thresholds(
            skill, [(0.0, 0.0), (0.02, 40.0), (0.05, 65.0), (0.10, 85.0), (0.20, 100.0)]
        )
        gap_score = score_from_thresholds(
            -gap, [(-0.20, 0.0), (-0.10, 40.0), (-0.05, 70.0), (-0.02, 90.0), (0.0, 100.0)]
        )
        total = round(0.6 * float(skill_score or 0.0) + 0.4 * float(gap_score or 0.0), 2)
        red = bool(skill <= 0 or gap > 0.10)
        return DimensionScore(
            "oos_predictive",
            "OOS 预测力",
            WEIGHTS["oos_predictive"],
            total,
            red,
            {
                "metric": "quantile",
                "test_pinball_skill": skill,
                "test_coverage_gap": metrics.get("test_coverage_gap"),
                "skill_score": skill_score,
                "coverage_score": gap_score,
                "red_line": (
                    "Pinball skill≤0 或覆盖率偏差>10%" if red else None
                ),
            },
        )

    ic = metrics.get("test_rank_ic")
    icir = metrics.get("test_rank_icir")
    ic_score = score_from_thresholds(
        ic, [(0.0, 0.0), (0.02, 40.0), (0.04, 65.0), (0.08, 85.0), (0.15, 100.0)]
    )
    icir_score = score_from_thresholds(
        icir, [(0.0, 0.0), (0.3, 40.0), (0.5, 65.0), (1.0, 85.0), (2.0, 100.0)]
    )
    if ic_score is None and icir_score is None:
        return DimensionScore(
            "oos_predictive",
            "OOS 预测力",
            WEIGHTS["oos_predictive"],
            None,
            False,
            {
                "insufficient": True,
                "metric": target_mode,
                "note": "metadata 无 OOS 指标（新代 metrics / 旧代 performance_metrics 均缺）",
            },
        )
    total = round(
        0.6 * (ic_score if ic_score is not None else 50.0)
        + 0.4 * (icir_score if icir_score is not None else 50.0),
        2,
    )
    fallback = target_mode != "regression"
    if fallback:
        # 分类/分位目标缺对应指标：RankIC 只证明排序，不证明校准/覆盖，分数打 7 折
        total = round(total * 0.7, 2)
    red = bool(
        (ic is not None and float(ic) < 0.02)
        or (icir is not None and float(icir) < 0.3)
    )
    return DimensionScore(
        "oos_predictive",
        "OOS 预测力",
        WEIGHTS["oos_predictive"],
        total,
        red,
        {
            "metric": "rank_ic" if fallback else "regression",
            "evidence_fallback": fallback,
            "fallback_note": (
                f"{target_mode} 目标缺 test_auc/test_pinball_skill，退回 RankIC"
                "（只覆盖排序，不含校准/覆盖），分数按 70% 计"
                if fallback
                else None
            ),
            "test_rank_ic": ic,
            "test_rank_icir": icir,
            "ic_score": ic_score,
            "icir_score": icir_score,
            "red_line": "IC<0.02 或 ICIR<0.3" if red else None,
        },
    )


def list_production_models(*, limit: int = 50) -> list[str]:
    """生产模型目录清单（跳过 ``.bak`` 备份；无 metadata.json 的目录自然不纳入）。"""
    if not PRODUCTION_DIR.is_dir():
        return []
    out: list[str] = []
    for meta in sorted(PRODUCTION_DIR.glob("*/metadata.json")):
        name = meta.parent.name
        if ".bak" in name:
            continue
        out.append(name)
        if len(out) >= max(1, int(limit)):
            break
    return out


# 用户训练模型纳入评分卡的状态（归档不评；候选也评，便于训练后立即体检）
USER_MODEL_STATUSES = ("ready", "candidate")


def _user_meta_path(model_id: str, storage_path: str = "") -> Path | None:
    """用户模型 metadata.json 定位：storage_path 直读（容器内）→ ``/app/models``
    前缀映射 PROJECT_ROOT（宿主直跑）→ users 树按 model_id 兜底搜索。"""
    sp = str(storage_path or "").strip()
    candidates: list[Path] = []
    if sp:
        candidates.append(Path(sp) / "metadata.json")
        if sp.startswith("/app/models"):
            candidates.append(
                PROJECT_ROOT / "models" / sp[len("/app/models/") :] / "metadata.json"
            )
    for path in candidates:
        if path.is_file():
            return path
    users_root = PROJECT_ROOT / "models" / "users"
    for pattern in (f"*/*/{model_id}/metadata.json", f"*/*/*/{model_id}/metadata.json"):
        hits = sorted(users_root.glob(pattern))
        if hits:
            return hits[0]
    return None


async def list_user_models(*, limit: int = 300) -> list[dict[str, Any]]:
    """用户训练模型清单（``qm_user_models``，ready/candidate）。

    产物已清理的对象**照样返回**（``meta_path=None``，附 storage_path）：跳过它
    会让库里的旧 A 级分数永远没人覆盖，正是「榜首模型已不在盘」的成因。
    返回 ``[{model_id, meta_path, storage_path}]``；DB 不可用向上抛，由调用方隔离。
    """
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    async with get_session(read_only=True) as session:
        rows = (
            await session.execute(
                _text(
                    "SELECT model_id, storage_path FROM qm_user_models "
                    "WHERE status = ANY(:sts) "
                    "ORDER BY updated_at DESC LIMIT :n"
                ),
                {"sts": list(USER_MODEL_STATUSES), "n": max(1, int(limit))},
            )
        ).fetchall()
    out: list[dict[str, Any]] = []
    for model_id, storage_path in rows:
        if not model_id:
            continue
        sp = str(storage_path or "")
        meta_path = _user_meta_path(str(model_id), sp)
        out.append(
            {
                "model_id": str(model_id),
                "meta_path": str(meta_path) if meta_path else None,
                "storage_path": sp,
            }
        )
    return out


def partition_user_models(
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[tuple[str, Path]]]:
    """DB 行 → (缺省卡, 待评分目标)：产物不在盘的不再被丢掉。"""
    cards: list[dict[str, Any]] = []
    targets: list[tuple[str, Path]] = []
    for item in items:
        model_id = str(item.get("model_id") or "")
        if not model_id:
            continue
        meta_path = item.get("meta_path")
        if not meta_path:
            cards.append(
                missing_artifact_card(model_id, item.get("storage_path") or "")
            )
        else:
            targets.append((model_id, Path(str(meta_path))))
    return cards, targets


def missing_artifact_card(model_id: str, storage_path: str = "") -> dict[str, Any]:
    """产物不在盘的模型：出一张**如实缺省的卡**（不是 error，也不是跳过）。

    目的是让库里陈旧的 A 级自己现形：这张卡 ``score=None``，覆盖写回同一
    ``(object_type, object_id, snapshot_date)`` 后，旧分不再有落脚处。
    """
    dims = insufficient_dims(OFF_DISK_NOTE)
    combined = combine_dimension_scores(
        [score_oos({})] + [dims[key] for key in DIM_ORDER],
        low_confidence=True,
        core_dims=CORE_DIMS,
    )
    return {
        "object_type": "model",
        "object_id": model_id,
        "artifact_missing": True,
        "inputs_version": {
            "model_id": model_id,
            "weights": WEIGHTS,
            "source": "none",
            "storage_path": storage_path or None,
            "evidence": {"tier": TIER_NONE, "on_disk": False, "note": OFF_DISK_NOTE},
        },
        **combined,
    }


def unscorable_artifact_card(
    model_id: str, reason: str, storage_path: str = ""
) -> dict[str, Any]:
    """pred 产物**在盘但不可评**（schema 缺列等持续性缺陷）：出一张如实缺省的卡。

    与 ``missing_artifact_card`` 同形（前端同一套缺省渲染），区别只在
    ``unscorable=True`` + 证据 note 明示拒绝原因——「拒绝按 0 计算」的原则保留，
    但不再把它当可重试异常：否则单点缺陷会让 EOD 轮每分钟重跑整晚（2026-10-15
    实锤）。数据修复后次日重算即恢复出分，无需改动本卡逻辑。
    """
    dims = insufficient_dims(reason)
    combined = combine_dimension_scores(
        [score_oos({})] + [dims[key] for key in DIM_ORDER],
        low_confidence=True,
        core_dims=CORE_DIMS,
    )
    return {
        "object_type": "model",
        "object_id": model_id,
        "artifact_missing": False,
        "unscorable": True,
        "inputs_version": {
            "model_id": model_id,
            "weights": WEIGHTS,
            "source": "pred_unscorable",
            "storage_path": storage_path or None,
            "evidence": {"tier": TIER_NONE, "on_disk": True, "note": reason},
        },
        **combined,
    }


def _persist_series(model_id: str, evidence: dict[str, Any]) -> dict[str, Any]:
    """长序列落侧车，返回**不含序列本身**的证据（列表接口就靠只有标量才轻）。"""
    light = {k: v for k, v in evidence.items() if k not in {"series", "series_note"}}
    series = evidence.get("series")
    if isinstance(series, dict) and series:
        written = save_series("model", model_id, series)
        light["series_sidecar"] = {
            "written": written["written"],
            "bytes": written["bytes"],
            "note": written["note"],
        }
    else:
        # 没有序列就如实说为什么（缓存未带 / 该级证据本就不产序列），不留空白
        light["series_sidecar"] = {
            "written": False,
            "bytes": 0,
            "note": evidence.get("series_note")
            or f"该级证据（{evidence.get('tier')}）不产长序列——只有 pred.parquet 一级才逐日重算",
        }
    return light


def _regime_dependency(
    model_id: str, meta: dict[str, Any], series_payload: Any
) -> dict[str, Any]:
    """「状态依赖」区块（P3 §6.3）：daily IC × ``qm_regime_daily`` 按信号日 join。

    缺任何一环都如实降级成 ``{available: False, reason}``——不猜、不补、不拿
    000300 冒充；区块缺省绝不拖垮评分本身。
    """
    from backend.shared.market_regime import REGIME_INDEX_BY_MARKET
    from backend.shared.model_registry import _model_market_of
    from backend.shared.regime_buckets import compute_regime_block

    market = _model_market_of({"model_id": model_id, "metadata_json": meta})
    if market not in REGIME_INDEX_BY_MARKET:
        return {
            "available": False,
            "market": market,
            "reason": f"{market} 无 regime 指数口径（诚实缺省，不拿 000300 冒充）",
        }
    points = ((series_payload or {}).get("series") or {}).get("daily_ic") or []
    if not points:
        return {
            "available": False,
            "market": market,
            "reason": "无逐日 IC 序列（只有 pred.parquet 一级证据产序列；见 series_sidecar.note）",
        }
    try:
        from backend.shared.regime_daily_store import load_states_sync

        states = load_states_sync(market)
    except Exception as exc:  # noqa: BLE001 — 区块缺省，评分照常
        return {"available": False, "market": market, "reason": f"regime 时间线不可读: {exc}"}
    if not states:
        return {
            "available": False,
            "market": market,
            "reason": "qm_regime_daily 无行（回填未跑：regime_backfill.py）",
        }
    return {
        "available": True,
        **compute_regime_block(
            points, states, market=market, index=REGIME_INDEX_BY_MARKET[market]
        ),
    }


def score_model(model_id: str, *, meta_path: Path | None = None) -> dict[str, Any]:
    meta_file = meta_path or (PRODUCTION_DIR / model_id / "metadata.json")
    if not meta_file.is_file():
        return {
            "object_type": "model",
            "object_id": model_id,
            "error": f"metadata 不存在: {meta_file}",
        }
    meta = json.loads(Path(meta_file).read_text(encoding="utf-8"))
    metrics, metrics_source = extract_oos_metrics(meta)
    target_mode = resolve_target_mode(meta)
    try:
        real_dims, evidence = resolve_dims(
            model_id, meta=meta, model_dir=meta_file.parent, collect_series=True
        )
    except PredSchemaError as exc:
        # 持续性数据缺陷（pred 导出缺列等）：如实缺省、不当可重试异常——
        # 否则 EOD 轮因单模型每分钟重跑整晚（2026-10-15 实锤）。
        logger.warning("[ModelCard] %s pred 不可评：%s", model_id, exc)
        return unscorable_artifact_card(
            model_id, str(exc), storage_path=str(meta_file.parent)
        )
    # 状态依赖区块（§6.3）：随侧车落盘（series 载荷 `regime` 键）——
    # 先算再注入，原始载荷是新 dict，不就地改共享对象。
    regime_block = _regime_dependency(model_id, meta, evidence.get("series"))
    if isinstance(evidence.get("series"), dict):
        evidence["series"] = {**evidence["series"], "regime": regime_block}
    dims = [score_oos(metrics, target_mode=target_mode)] + [
        real_dims[key] for key in DIM_ORDER
    ]
    audit = audit_model_artifact(meta, meta_file.parent)
    walkforward = walkforward_stats(meta, target_mode=target_mode)
    grade_cap: float | None = None
    cap_reasons: list[str] = []
    if audit.get("blocked"):
        grade_cap = 59.0
        cap_reasons.append(
            "Tier0 审计失败（"
            + "、".join(audit.get("critical_failed") or [])
            + "）：产物/训练溯源不可信，封顶 D"
        )
    elif audit.get("warnings"):
        grade_cap = 84.0
        cap_reasons.append(
            "Tier0 告警：" + "；".join(audit["warnings"][:3]) + "（最高 B）"
        )
    if walkforward.get("sufficient") and not walkforward.get("passes"):
        grade_cap = min(grade_cap or 59.0, 59.0)
        cap_reasons.append(
            f"walk-forward vintage 通过率 {walkforward.get('pass_rate')} "
            f"< {walkforward.get('min_pass_rate')}（{walkforward.get('n_passed')}/"
            f"{walkforward.get('n_vintages')}）：跨期不成立，封顶 D"
        )
    elif not walkforward.get("sufficient"):
        grade_cap = min(grade_cap or 84.0, 84.0)
        cap_reasons.append(
            f"walk-forward vintage 不足（{walkforward.get('n_vintages')} < "
            f"{walkforward.get('min_vintages')}）：最高 B"
        )
    combined = combine_dimension_scores(
        dims,
        core_dims=CORE_DIMS,
        audit_blocked=bool(audit.get("blocked")),
        grade_cap=grade_cap,
        cap_reasons=cap_reasons,
    )
    return {
        "object_type": "model",
        "object_id": model_id,
        "run_id": meta.get("run_id"),
        "model_type": meta.get("model_type"),
        "target_mode": target_mode,
        "train_window": [meta.get("train_start"), meta.get("train_end")],
        "test_window": [meta.get("test_start"), meta.get("test_end")],
        "inputs_version": {
            "model_id": model_id,
            "run_id": meta.get("run_id"),
            "weights": WEIGHTS,
            "source": "metadata.metrics",
            "meta_path": str(meta_file),
            "metrics_source": metrics_source,
            "target_mode": target_mode,
            "audit": audit,
            "walkforward": walkforward,
            # 四维用了哪一级实证证据（降级必留痕，前端页脚照抄这一行）。
            # 长序列在此**已摘除**：它走 `data/eval_series/model/<id>.json`，
            # 进了这里就等于每次列表刷新都拖着上千点走。
            "evidence": _persist_series(model_id, evidence),
            # 「状态依赖」区块（§6.3）：小载荷（桶统计+最差月+覆盖计数），
            # 与 evidence 同乘 inputs_version 进 eval_scores；长序列仍在侧车。
            "regime_dependency": regime_block,
        },
        **combined,
    }


def render_card(result: dict[str, Any]) -> str:
    if result.get("error"):
        return f"模型卡 {result['object_id']}：{result['error']}"
    lines = [
        f"模型评分卡 {result['object_id']}：{result.get('score')} 分 ｜评级 {result.get('grade')}"
        + ("（低置信 †）" if result.get("low_confidence") else ""),
        "─" * 46,
    ]
    for key, dim in (result.get("dimensions") or {}).items():
        score = dim.get("score")
        lines.append(
            f"{dim.get('label')}({key}): {score if score is not None else '缺省'} × {dim.get('weight')}"
            + ("  ⚠红线" if dim.get("red_line_failed") else "")
        )
    if result.get("missing_dims"):
        lines.append(f"缺省维度（权重归一）: {result['missing_dims']}")
    regime = (result.get("inputs_version") or {}).get("regime_dependency") or {}
    if regime.get("available"):
        from backend.shared.regime_buckets import MIN_BUCKET_DAYS

        worst = regime.get("worst_month") or {}
        lines.append(
            "状态依赖: 最差月 "
            + (
                f"{worst.get('month')} IC={worst.get('mean_ic')}（{worst.get('n_days')} 天）"
                if worst.get("month")
                else "—"
            )
            + f" ｜ 月间 std {regime.get('month_std')}（{regime.get('n_months')} 个月）"
        )
        if regime.get("weak_buckets"):
            lines.append(
                f"  弱区: {'、'.join(regime['weak_buckets'])}"
                f"（IC≤0 且 ≥{MIN_BUCKET_DAYS} 天）——该状态下无正向预测力"
            )
    elif regime:
        lines.append(f"状态依赖: 缺省（{regime.get('reason')}）")
    return "\n".join(lines)


async def _save(result: dict[str, Any]) -> bool:
    from datetime import date

    from backend.shared.eval_contract import save_eval_score

    return await save_eval_score(
        object_type="model",
        object_id=str(result["object_id"]),
        snapshot_date=date.today(),
        score=result.get("score"),
        grade=result.get("grade"),
        low_confidence=bool(result.get("low_confidence")),
        red_line_failed=result.get("red_line_failed") or [],
        dimensions=result.get("dimensions") or {},
        inputs_version=result.get("inputs_version") or {},
        gate=result,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="模型评分卡（T-P4-05b）")
    parser.add_argument("--model-id", default="model_qlib")
    parser.add_argument("--save", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--all", action="store_true", help="系统模型 + 用户训练模型全量（常配 --save）"
    )
    args = parser.parse_args()

    if args.all:

        async def _run_all_models() -> list[dict[str, Any]]:
            from backend.shared.database_manager_v2 import close_database

            try:
                targets: list[tuple[str, Path | None]] = [
                    (m, None) for m in list_production_models()
                ]
                # 产物不在盘的用户模型出缺省卡（要覆盖写回，否则旧 A 级永远留着）
                cards, user_targets = partition_user_models(await list_user_models())
                results: list[dict[str, Any]] = list(cards)
                targets += user_targets
                for model_id, meta_path in targets:
                    try:
                        results.append(score_model(model_id, meta_path=meta_path))
                    except Exception as exc:  # noqa: BLE001 - 单模型隔离
                        results.append(
                            {
                                "object_type": "model",
                                "object_id": model_id,
                                "error": f"评分失败: {exc}",
                            }
                        )
                if args.save:
                    for r in results:
                        if r.get("error"):
                            continue
                        # score 为 None 也可写入：这正是「证据不在盘」要表达的现状
                        if r.get("score") is not None or r.get("artifact_missing"):
                            await _save(r)
                return results
            finally:
                await close_database()

        results = asyncio.run(_run_all_models())
        ok = [r for r in results if not r.get("error") and r.get("score") is not None]
        gone = [r for r in results if r.get("artifact_missing")]
        print(
            f"模型评分卡全量：{len(ok)} 落分 / {len(results)} 个对象"
            + (f"（其中 {len(gone)} 个产物不在盘，已写缺省卡）" if gone else "")
            + ("（已落表）" if args.save else "（未落表，加 --save）")
        )
        for r in results:
            if r.get("error"):
                print(f"  ERROR {r['object_id']}: {str(r['error'])[:120]}")
            elif r.get("artifact_missing"):
                print(f"  MISSING {r['object_id']}: {OFF_DISK_NOTE[:60]}")
            elif r.get("score") is None:
                print(f"  SKIP  {r['object_id']}: 无 OOS 指标（如 ensemble）")
        return 0 if ok else 1

    result = score_model(args.model_id)
    if args.save and not result.get("error"):

        async def _run():
            from backend.shared.database_manager_v2 import close_database

            try:
                return await _save(result)
            finally:
                await close_database()

        asyncio.run(_run())
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(render_card(result))
    return 0 if not result.get("error") else 2


if __name__ == "__main__":
    raise SystemExit(main())
