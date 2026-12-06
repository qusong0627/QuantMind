import asyncio
import json
import logging
import math
import os
import re
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text

from backend.services.api.routers.admin.admin_training import (
    complete_training_run,
    cancel_training_run as _cancel_training_run,
    get_latest_training_run_for_owner,
    get_training_run_for_owner,
    get_training_run_request_for_owner,
    submit_training_job,
)
from backend.services.api.routers.admin.model_management import (
    _load_feature_catalog_from_db,
    _load_feature_catalog_from_file,
)
from backend.services.api.routers.admin.model_management_utils import (
    _enrich_feature_catalog_with_data_coverage_async,
    unify_feature_catalog_categories,
)
from backend.services.api.routers.admin.quantdb_factor_catalog import (
    load_quantdb_training_catalog,
    load_quantdb_training_sources,
)
from backend.services.engine.data_platform.quantdb_factor_reader import (
    DEFAULT_FACTOR_SOURCE,
)
from backend.services.api.training_shap_summary import read_shap_summary_rows, to_int_or
from backend.services.api.user_app.middleware.auth import (
    get_current_user,
    require_admin,
)
from backend.services.engine.inference.batch_aggregator import aggregate_batch
from backend.services.engine.inference.batch_orchestrator import (
    batch_inference_orchestrator,
)
from backend.shared.pred_freshness import (
    pred_last_date,
    pred_parquet_path,
)
from backend.shared.score_window import (
    CalendarUnavailable,
    label_targets_bulk,
    label_window,
)
from backend.services.engine.inference.fusion_orchestrator import (
    build_fusion_preview,
    create_fusion_model,
)
from backend.services.engine.inference.router_service import InferenceRouterService
from backend.services.engine.inference.model_backfill import (
    MAX_GAP_DAYS_PER_MODEL,
    compute_coverage,
    factor_stale_message,
    resolve_backfill_model,
)
from backend.services.engine.inference.script_runner import InferenceScriptRunner
from backend.services.engine.services.model_inference_job_service import (
    REAP_TIMEOUT_SECONDS,
    JobValidationError,
    create_job,
    model_inference_job_persistence,
)
from backend.services.engine.services.model_inference_batch_persistence import (
    model_inference_batch_persistence,
)
from backend.services.engine.services.model_inference_persistence import (
    model_inference_persistence,
)
from backend.shared.database_manager_v2 import get_session
from backend.shared.inference_stats import compute_score_distribution
from backend.shared.model_assets import model_asset_gaps
from backend.shared.model_registry import (
    MAX_DISPLAY_NAME_LENGTH,
    model_registry_service,
)
from backend.shared.redis_sentinel_client import get_redis_sentinel_client
from backend.shared.trading_calendar import calendar_service
from backend.shared.training.retrain_config import build_retrain_payload

router = APIRouter()
logger = logging.getLogger(__name__)

# 推理详情含 parquet 市值/行业/趋势回填，单次 ~1s；同批次重复打开复用 30s。
_INFER_DETAIL_CACHE: dict[tuple[str, str, str, int], tuple[float, dict[str, Any]]] = {}
_INFER_DETAIL_TTL = 30.0


def compute_market_signals(signals: list[dict[str, Any]]) -> dict[str, Any]:
    """从已标注行业/板块的信号列表计算市场信号指标。

    输入 signals 需含 fusion_score、industry（申万128行业）、board（5大板块）、symbol。
    输出与详情接口 summary 中的市场信号字段一致，供列表接口复用：
      - board_top1_avg         5大板块各自最高分取平均（市场广度）
      - industry_top1_count    Top20 涉及的申万行业数（覆盖行业数）
      - industry_avg_top1      Top20 行业 Top1 分数均值
      - strong_industry_count  Top1 ≥ 0.10 的行业个数
      - market_signal          入场判断（可入场 / 谨慎 / 空仓观望）
    """
    if not signals:
        return {}

    # 板块 Top1（5大板块各自最高分取平均）
    board_top1: dict[str, float] = {}
    for item in signals:
        score = item.get("fusion_score")
        if score is None:
            continue
        board = item.get("board") or "其他"
        try:
            fscore = float(score)
        except (TypeError, ValueError):
            continue
        if board not in board_top1 or fscore > board_top1[board]:
            board_top1[board] = fscore
    top1_scores = [
        board_top1[b]
        for b in ("沪主板", "深主板", "中小板", "创业板", "科创板")
        if b in board_top1
    ]
    board_top1_avg = (
        round(sum(top1_scores) / len(top1_scores), 4) if top1_scores else None
    )

    # 行业信号：Top20 股票按申万行业分组取各行业 Top1
    sorted_signals = sorted(
        (it for it in signals if it.get("fusion_score") is not None),
        key=lambda it: float(it["fusion_score"]),
        reverse=True,
    )
    top20 = sorted_signals[:20]
    industry_top1: dict[str, dict[str, Any]] = {}
    for it in top20:
        ind = str(it.get("industry") or "").strip()
        if not ind:
            continue
        fscore = float(it["fusion_score"])
        cur = industry_top1.get(ind)
        if cur is None or fscore > cur["top1_score"]:
            industry_top1[ind] = {
                "industry": ind,
                "top1_score": fscore,
                "top1_symbol": str(it.get("symbol") or ""),
                "top1_name": str(it.get("stock_name") or ""),
            }

    industry_stats = sorted(
        industry_top1.values(), key=lambda x: x["top1_score"], reverse=True
    )
    ind_top1_values = [float(x["top1_score"]) for x in industry_stats]
    industry_avg_top1 = (
        round(sum(ind_top1_values) / len(ind_top1_values), 4)
        if ind_top1_values
        else None
    )

    # 阈值唯一实现（T-P4-02 三方归一）：分位口径由当日分布推得
    # （shared/signal_thresholds，与选股链/扫描器同源）——旧的 wide-scale 探测
    # 启发（80/50/30）与窄分布下的绝对 0.10/0.09/0.06 均已删除；
    # 窄分布模型（实测 ∈[-0.05,0.012]）此前会把一切判为"熊市/空仓"。
    _all_scores = [
        float(it["fusion_score"])
        for it in signals
        if it.get("fusion_score") is not None
    ]
    from backend.shared.signal_thresholds import (
        DEFAULT_PROFILE,
        resolve_thresholds,
    )

    _thresholds = resolve_thresholds(_all_scores, DEFAULT_PROFILE)
    if _thresholds is not None:
        strong_thr = _thresholds.strong_top1
        entry_thr = _thresholds.entry_avg_top1
        empty_thr = _thresholds.exit_avg_top1
        _score_scale = "quantile"
    else:
        strong_thr, entry_thr, empty_thr = 0.10, 0.09, 0.06
        _score_scale = "absolute_fallback"
    strong_industry_count = sum(
        1 for x in industry_stats if float(x["top1_score"]) >= strong_thr
    )

    # 入场判断（平衡型默认）：avg Top1 ≥ entry_thr 且 强行业数 ≥ 2
    entry_signal = (
        "strong"
        if (
            industry_avg_top1 is not None
            and industry_avg_top1 >= entry_thr
            and strong_industry_count >= 2
        )
        else "weak"
    )
    if industry_avg_top1 is not None and industry_avg_top1 < empty_thr:
        entry_signal = "empty"  # 绝对空仓

    return {
        "board_top1_avg": board_top1_avg,
        "industry_top1": industry_stats,
        "industry_top1_count": len(industry_stats),
        "industry_avg_top1": industry_avg_top1,
        "strong_industry_count": strong_industry_count,
        "market_signal": {
            "avg_top1": industry_avg_top1,
            "strong_industry_count": strong_industry_count,
            "entry_signal": entry_signal,
            "entry_threshold": entry_thr,
            "empty_threshold": empty_thr,
            "strong_threshold": strong_thr,
            "score_scale": _score_scale,
            "label": "可入场"
            if entry_signal == "strong"
            else ("空仓观望" if entry_signal == "empty" else "谨慎"),
        },
    }


# models/production 目录（相对项目根）
_PROJECT_ROOT = Path(__file__).resolve().parents[4]
_PRODUCTION_DIR = Path(
    os.getenv("MODELS_PRODUCTION_ROOT", str(_PROJECT_ROOT / "models" / "production"))
)


def _load_production_models() -> list[dict[str, Any]]:
    """扫描 models/production/*/metadata.json，返回系统模型列表。"""
    results: list[dict[str, Any]] = []
    if not _PRODUCTION_DIR.exists():
        return results
    for subdir in sorted(_PRODUCTION_DIR.iterdir()):
        meta_file = subdir / "metadata.json"
        if not meta_file.is_file():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        model_id = f"sys-{subdir.name}"
        # 兼容旧格式（model_info 嵌套）和新格式（平铺字段）
        info = meta.get("model_info", {})
        tc = meta.get("training_config", {})
        perf = meta.get("performance_metrics", {})

        # 统一字段名：新训练脚本用 val_start/val_end，旧格式用 valid_start/valid_end
        val_start = meta.get("val_start") or meta.get("valid_start")
        val_end = meta.get("val_end") or meta.get("valid_end")
        test_start = meta.get("test_start")
        test_end = meta.get("test_end")

        # display_name 优先取平铺字段，回退旧格式 model_info.name
        display_name = (
            meta.get("display_name")
            or meta.get("model_name")
            or info.get("name")
            or subdir.name
        )

        # label_formula 优先取平铺字段，回退旧格式 training_config.label
        label_formula = meta.get("label_formula") or tc.get("label") or ""

        # 市场归属：新训练脚本写在顶层 market / context.market；旧系统模型缺省 CN
        ctx = meta.get("context") if isinstance(meta.get("context"), dict) else {}
        market_tag = str(
            meta.get("market") or ctx.get("market") or tc.get("market") or "CN"
        ).upper()

        # metrics：新格式在 meta.metrics，旧格式在 performance_metrics
        new_metrics = meta.get("metrics", {})
        if new_metrics:
            perf = {
                "train": {
                    "mean_ic": new_metrics.get("train_ic"),
                    "icir": new_metrics.get("train_rank_icir"),
                },
                "valid": {
                    "mean_ic": new_metrics.get("val_ic"),
                    "icir": new_metrics.get("val_rank_icir"),
                },
                "test": {
                    "mean_ic": new_metrics.get("test_ic"),
                    "icir": new_metrics.get("test_rank_icir"),
                },
            }

        results.append(
            {
                "model_id": model_id,
                "dir_name": subdir.name,
                "tenant_id": "system",
                "market": market_tag,
                "display_name": display_name,
                "description": meta.get("description") or info.get("description", ""),
                "framework": meta.get("framework", ""),
                "model_type": meta.get("model_type", ""),
                "feature_count": meta.get("feature_count"),
                "feature_columns": meta.get("feature_columns", []),
                "is_neutralized": meta.get("is_neutralized", False),
                "algorithm": info.get("algorithm", ""),
                "version": info.get("version", meta.get("version", "")),
                "created_at": meta.get("generated_at")
                or info.get("created_at", meta.get("trained_at", "")),
                "training_config": tc,
                # 统一字段名：val_start/val_end（和用户模型 metadata_json 保持一致）
                "train_start": meta.get("train_start"),
                "train_end": meta.get("train_end"),
                "valid_start": val_start,
                "valid_end": val_end,
                "test_start": test_start,
                "test_end": test_end,
                # 额外平铺字段（前端 systemModelToUserModel 直接映射）
                "label_formula": label_formula,
                "target_horizon_days": meta.get("target_horizon_days"),
                "target_mode": meta.get("target_mode"),
                "data_source": meta.get("data_source", ""),
                "best_iteration": meta.get("best_iteration"),
                "performance_metrics": perf,
                "inference_config": meta.get("inference", {}),
                "files": meta.get("files", {}),
                "metadata_path": str(meta_file),
            }
        )
    return results


class SetDefaultModelRequest(BaseModel):
    model_id: str
    # 标准化评估未通过/缺失时，显式确认风险后才放行（409 → 前端二次确认）
    force: bool = False


class RenameModelRequest(BaseModel):
    display_name: str = Field(min_length=1, max_length=MAX_DISPLAY_NAME_LENGTH)


class SetStrategyBindingRequest(BaseModel):
    model_id: str
    force: bool = False


class InferenceRunRequest(BaseModel):
    model_id: str
    inference_date: date = Field(..., description="推理基准日期 YYYY-MM-DD")
    pool_id: str | None = Field(
        default=None,
        description="全局股票池引用（P3），如 pool:csi300 / my_pool / list:SH600036。"
        "非空时只对池内标的落信号；池为空或零命中会显式失败，不会退化为全市场。",
    )


class InferenceSettingsRequest(BaseModel):
    enabled: bool
    schedule_time: str | None = Field(default=None, description="每日执行时间 HH:MM")


class BatchInferenceRequest(BaseModel):
    model_id: str
    mode: str = Field(
        default="lookback",
        description="lookback=锚定日回溯窗口；range=显式日期区间",
    )
    anchor_date: date | None = Field(
        default=None, description="锚定交易日 YYYY-MM-DD（lookback 模式用）"
    )
    start_date: date | None = Field(
        default=None, description="区间起始日 YYYY-MM-DD（range 模式用）"
    )
    end_date: date | None = Field(
        default=None, description="区间结束日 YYYY-MM-DD（range 模式用）"
    )
    window_days: int | None = Field(
        default=None,
        ge=1,
        le=60,
        description="回溯窗口交易日数，缺省取模型持有期 H",
    )
    top_k: int = Field(default=20, ge=1, le=500, description="榜单 Top-K")
    side: str = Field(default="both", description="long | short | both")
    reuse_existing: bool = Field(
        default=True, description="复用已有的当日成功推理结果（断点续跑）"
    )
    concurrency: int = Field(
        default=1, ge=1, le=5, description="并发执行的交易日数（每个为独立子进程）"
    )


def _owner_scope(current_user: dict[str, Any]) -> tuple[str, str]:
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    if not user_id:
        raise HTTPException(status_code=401, detail="用户身份无效")
    return tenant_id, user_id


async def _resolve_inference_trade_date_with_calendar(
    *,
    current_user: dict[str, Any],
    requested_date: date,
    market: str = "SSE",
) -> tuple[date, bool]:
    tenant_id, user_id = _owner_scope(current_user)
    return await _resolve_trade_date_for_owner(
        tenant_id=tenant_id,
        user_id=user_id,
        requested_date=requested_date,
        market=market,
    )


async def _resolve_trade_date_for_owner(
    *,
    tenant_id: str,
    user_id: str,
    requested_date: date,
    market: str = "SSE",
) -> tuple[date, bool]:
    """交易日回退：非交易日回退到上一交易日。返回 (交易日, 是否发生回退)。

    与 _resolve_inference_trade_date_with_calendar 的区别是不依赖请求上下文，
    供批量推理编排器（无 current_user）复用。
    """
    is_td = await calendar_service.is_trading_day(
        market=market,
        trade_date=requested_date,
        tenant_id=tenant_id,
        user_id=user_id,
    )
    if is_td:
        return requested_date, False
    previous_td = await calendar_service.prev_trading_day(
        market=market,
        trade_date=requested_date,
        tenant_id=tenant_id,
        user_id=user_id,
    )
    return previous_td, True


async def _resolve_requested_model(current_user: dict[str, Any], model_id: str):
    tenant_id, user_id = _owner_scope(current_user)
    requested_model_id = str(model_id or "").strip()
    if not requested_model_id:
        default_model = await model_registry_service.get_default_model(
            tenant_id=tenant_id, user_id=user_id
        )
        if not default_model:
            raise HTTPException(status_code=404, detail="未找到默认模型")
        requested_model_id = str(default_model.get("model_id") or "")
    resolved = await model_registry_service.resolve_effective_model(
        tenant_id=tenant_id,
        user_id=user_id,
        model_id=requested_model_id,
    )
    if (
        requested_model_id
        and resolved.fallback_used
        and resolved.model_source in {"user_default", "system_fallback"}
    ):
        raise HTTPException(
            status_code=404, detail=f"模型不可用或未就绪: {requested_model_id}"
        )
    if not resolved.storage_path:
        raise HTTPException(
            status_code=404, detail=f"模型路径不可用: {requested_model_id}"
        )
    return requested_model_id, resolved


from backend.shared.qlib_paths import (
    resolve_qlib_provider_uri,
    resolve_qlib_calendar_path,
)

_MARKET_QLIB_DATA_PATH: dict[str, str] = {
    "CN": resolve_qlib_provider_uri("CN"),
    "HK": resolve_qlib_provider_uri("HK"),
    "US": resolve_qlib_provider_uri("US"),
    "CRYPTO": resolve_qlib_provider_uri("CRYPTO"),
    "FUTURES": resolve_qlib_provider_uri("FUTURES"),
}

_MARKET_CALENDAR: dict[str, str] = {
    "CN": "SSE",
    "HK": "HKEX",
    "US": "NYSE",
    "CRYPTO": "24/7",
    "FUTURES": "CME",
}


def _get_model_market(model_dir: Path) -> str:
    """Extract market from model's metadata.json context.market field."""
    meta_file = model_dir / "metadata.json"
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            context = meta.get("context")
            if isinstance(context, dict):
                market = str(context.get("market", "")).upper()
                if market in _MARKET_CALENDAR:
                    return market
        except Exception:
            pass
    return "CN"


def _get_model_calendar(model_dir: Path) -> str:
    """Get trading calendar ID for the model's market."""
    return _MARKET_CALENDAR.get(_get_model_market(model_dir), "SSE")


def _get_model_data_dir(model_dir: Path, metadata: dict | None = None) -> str:
    """
    从模型配置中获取推理数据目录。

    优先级：
    1. metadata.json 中的 qlib_data_path 字段（绝对路径）
    2. metadata.json 中的 context.market 字段映射到对应 qlib 数据目录
    3. metadata.json 中的 data_source 字段判断：
       - "quantdb_factors" -> QuantDB 因子源目录（新链路默认）
       - "qlib" -> qlib 数据目录
       - "parquet" -> db/feature_snapshots（遗留冻结，仅旧模型）
    4. 默认值 -> QuantDB 因子源目录
    """
    # QuantDB-bound models are pinned to the raw factor root.  This must be
    # evaluated before historical qlib_data_path/context compatibility hints.
    if metadata:
        if str(metadata.get("data_source") or "").lower() == "quantdb_factors":
            # 与 script_runner._resolve_quantdb_data_dir 保持一致：
            # QUANTDB_DATA_DIR → QM_QUANTDB_DATA_DIR → hub 统一解析。
            # 仅读 QUANTDB_DATA_DIR 会在容器内落到不存在的默认 /app/data/quantdb，
            # 导致推理数据目录预检阻断。
            try:
                from backend.services.engine.inference.script_runner import (
                    _resolve_quantdb_data_dir,
                )

                return _resolve_quantdb_data_dir()
            except Exception:  # pragma: no cover - 兜底
                return os.getenv("QUANTDB_DATA_DIR", "/app/data/quantdb")
        qlib_data_path = metadata.get("qlib_data_path")
        if qlib_data_path:
            return qlib_data_path

        # 根据 context.market 映射到对应 qlib 数据目录
        context = metadata.get("context")
        if isinstance(context, dict):
            market = str(context.get("market", "")).upper()
            if market in _MARKET_QLIB_DATA_PATH:
                return _MARKET_QLIB_DATA_PATH[market]

        # 根据 data_source 判断
        data_source = str(metadata.get("data_source", "")).lower()
        if data_source == "qlib":
            return resolve_qlib_provider_uri()
        if data_source == "parquet":
            # 遗留并冻结：仅存量旧模型使用，新模型一律 quantdb_factors
            return "db/feature_snapshots"

    # 尝试从模型目录读取 metadata.json
    meta_file = model_dir / "metadata.json"
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            if str(meta.get("data_source") or "").lower() == "quantdb_factors":
                try:
                    from backend.services.engine.inference.script_runner import (
                        _resolve_quantdb_data_dir,
                    )

                    return _resolve_quantdb_data_dir()
                except Exception:  # pragma: no cover - 兜底
                    return os.getenv("QUANTDB_DATA_DIR", "/app/data/quantdb")
            qlib_data_path = meta.get("qlib_data_path")
            if qlib_data_path:
                return qlib_data_path

            context = meta.get("context")
            if isinstance(context, dict):
                market = str(context.get("market", "")).upper()
                if market in _MARKET_QLIB_DATA_PATH:
                    return _MARKET_QLIB_DATA_PATH[market]

            data_source = str(meta.get("data_source", "")).lower()
            if data_source == "qlib":
                return resolve_qlib_provider_uri()
            if data_source == "parquet":
                # 遗留并冻结：仅存量旧模型使用，新模型一律 quantdb_factors
                return "db/feature_snapshots"
        except Exception:
            pass

    # 默认值：无数据源元数据的模型按 QuantDB 直读处理（旧快照入口已废弃）
    try:
        from backend.services.engine.inference.script_runner import (
            _resolve_quantdb_data_dir,
        )

        return _resolve_quantdb_data_dir()
    except Exception:  # pragma: no cover - 兜底
        return os.getenv("QUANTDB_DATA_DIR", "/data/quantdb")


def _render_next_run(next_run_at: Any) -> str | None:
    if next_run_at is None:
        return None
    if isinstance(next_run_at, str):
        try:
            parsed = datetime.fromisoformat(next_run_at)
            return parsed.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return next_run_at.replace("T", " ")[:16]
    try:
        return next_run_at.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(next_run_at)


@router.get(
    "/system-models", summary="获取系统内置模型列表（读取 models/production 目录）"
)
async def list_system_models(
    market: str | None = Query(
        None, description="按市场过滤（CN/HK/US/FUTURES/CRYPTO），缺省返回全部"
    ),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """返回 models/production/ 下所有含 metadata.json 的子目录，无需分页。"""
    try:
        models = _load_production_models()
        market_upper = str(market or "").upper().strip()
        if market_upper:
            models = [
                m for m in models if str(m.get("market") or "").upper() == market_upper
            ]
        return {"status": "success", "count": len(models), "models": models}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


# ═══════════════════════════════════════════════════════════════════════════
# 模型融合（机构级，v2）—— 预览无副作用；创建即进日更推理名单
# 见 docs/机构级模型融合_设计方案.md；编排逻辑在 fusion_orchestrator
# ═══════════════════════════════════════════════════════════════════════════

_ENSEMBLE_WEIGHT_STRATEGIES = ("icir_shrunk", "equal", "manual", "recent_ic")
_ENSEMBLE_FUSION_STRATEGIES = (
    "linear",
    "majority_vote",
    "periodic_hierarchy",
    "confidence_gate",
)
# 成员分数截面标准化口径：zscore 为 2026 回测优选默认（保留分数强度）；
# rank_pct 为旧口径，仅在显式选择或旧模型配置缺失时使用。
_ENSEMBLE_SCORE_NORMS = ("rank_pct", "zscore", "zscore_clip", "minmax")
_ENSEMBLE_DEFAULT_SCORE_NORM = "zscore"


class EnsemblePreviewRequest(BaseModel):
    """融合预览入参（成员 ≥2；权重策略默认机构级 icir_shrunk）。"""

    source_model_ids: list[str] = Field(
        ..., min_length=2, description="成员模型 ID 列表"
    )
    weight_strategy: str = Field(
        "icir_shrunk", description="icir_shrunk / equal / manual / recent_ic"
    )
    manual_weights: dict[str, float] | None = Field(
        None, description="manual 策略的成员权重（自动归一化）"
    )
    score_norm: str = Field(
        _ENSEMBLE_DEFAULT_SCORE_NORM,
        description="成员分数标准化：zscore（默认）/ zscore_clip / rank_pct / minmax",
    )


class EnsembleCreateRequest(EnsemblePreviewRequest):
    display_name: str = Field("", description="融合模型展示名（自动追加 _市场 后缀）")
    fusion_strategy: str = Field("linear")
    strategy_config: dict[str, float] | None = None


def _validate_ensemble_request(payload: EnsemblePreviewRequest) -> None:
    if payload.weight_strategy not in _ENSEMBLE_WEIGHT_STRATEGIES:
        raise HTTPException(
            status_code=422,
            detail=f"weight_strategy 应为 {'/'.join(_ENSEMBLE_WEIGHT_STRATEGIES)}",
        )
    if payload.weight_strategy == "manual" and not payload.manual_weights:
        raise HTTPException(
            status_code=422, detail="manual 策略必须提供 manual_weights"
        )
    if payload.score_norm not in _ENSEMBLE_SCORE_NORMS:
        raise HTTPException(
            status_code=422,
            detail=f"score_norm 应为 {'/'.join(_ENSEMBLE_SCORE_NORMS)}",
        )


@router.post(
    "/ensemble/preview", summary="融合预览：成员证据/权重/OOS 回放（无副作用）"
)
async def preview_ensemble_model(
    payload: EnsemblePreviewRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """模型管理多选入口的预览面：不建模型、不落盘，供融合面板展示与警示。"""
    _validate_ensemble_request(payload)
    tenant_id, user_id = _owner_scope(current_user)
    try:
        result = await build_fusion_preview(
            tenant_id=tenant_id,
            user_id=user_id,
            model_ids=payload.source_model_ids,
            weight_strategy=payload.weight_strategy,
            manual_weights=payload.manual_weights,
        )
        if isinstance(result, dict):
            result["score_norm"] = payload.score_norm
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ensemble/create", summary="创建多模型融合模型（用户态）")
async def create_ensemble_model(
    payload: EnsembleCreateRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """将多个已训练模型融合为一个持久化融合模型；创建即进入日更推理名单。

    权重由服务器端权威计算（预览同口径），客户端不持有权重的决定权。
    """
    _validate_ensemble_request(payload)
    if payload.fusion_strategy not in _ENSEMBLE_FUSION_STRATEGIES:
        raise HTTPException(
            status_code=422,
            detail=f"fusion_strategy 应为 {'/'.join(_ENSEMBLE_FUSION_STRATEGIES)}",
        )
    tenant_id, user_id = _owner_scope(current_user)
    try:
        return await create_fusion_model(
            tenant_id=tenant_id,
            user_id=user_id,
            model_ids=payload.source_model_ids,
            display_name=payload.display_name,
            weight_strategy=payload.weight_strategy,
            manual_weights=payload.manual_weights,
            fusion_strategy=payload.fusion_strategy,
            strategy_config=payload.strategy_config,
            score_norm=payload.score_norm,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/feature-catalog", summary="获取模型训练特征字典（用户态）")
async def get_model_feature_catalog(
    market: str | None = None,
    factor_source: str | None = Query(
        None, description="QuantDB 因子源（市场直读训练）"
    ),
    include_coverage: bool = Query(
        False, description="是否附带 parquet 数据覆盖统计（默认 false，加速首屏）"
    ),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    _ = current_user
    market_upper = str(market or "CN").upper()
    if market_upper in {"CN", "A", "A_SHARE"}:
        # CN 训练只使用已发布的 QuantDB 目录。未发布也是一个明确的正常状态，
        # 绝不能回退到旧 DB/文件目录，否则页面看到的字段会和实际数据源不一致。
        # 覆盖信息来自同步时的缓存 manifest，不在请求期间扫描 parquet。
        _ = include_coverage  # Retained for older clients; coverage is always cached.
        return await load_quantdb_training_catalog(
            factor_source or DEFAULT_FACTOR_SOURCE, market="CN"
        )
    # 非 A 股市场：显式携带 factor_source 时走该市场的 QuantDB 直读目录
    # （港股 l1_factors/ccass_factors/south_factors 等）；未携带时兼容
    # 旧前端，回退到传统 DB/文件特征字典（快照训练路径）。
    if factor_source:
        return await load_quantdb_training_catalog(factor_source, market=market)
    try:
        catalog = await _load_feature_catalog_from_db(market=market)
    except Exception:
        catalog = None

    if not catalog:
        catalog = _load_feature_catalog_from_file(market=market)

    if catalog:
        # 训练消费侧按 A 训练目录口径统一分组（B 的 gtja/liquidity/holding 等归位）；
        # admin 读写回路保持 B 原生口径，不受影响。
        catalog = unify_feature_catalog_categories(catalog)

    if not catalog:
        raise HTTPException(
            status_code=404, detail="未找到可用的特征字典（DB/文件均不可用）"
        )

    if include_coverage:
        return await _enrich_feature_catalog_with_data_coverage_async(
            catalog, market=market
        )
    return catalog


@router.get(
    "/training/capabilities",
    summary="训练目标 × 13 模型能力矩阵（用户态，只读）",
)
async def get_training_capabilities(
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """能力矩阵单一事实源；前端据此收敛目标类型与参数选项。

    注意：必须定义在 `GET /{model_id}` 兜底之前（本文件内已前置）。
    """
    _ = current_user
    from backend.shared.training.capabilities import capability_matrix
    from backend.shared.training.pit_universe import industry_pit_status

    out = capability_matrix()
    out["industry_pit"] = industry_pit_status(
        os.getenv("QM_QUANTDB_DATA_DIR") or "/data/quantdb"
    )
    return out


@router.get("/training/industry-pit-status", summary="行业 PIT 就绪状态（用户态）")
async def get_industry_pit_status(
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """前端据此关闭行业特征/行业中性目标；覆盖不足 95% 一律 ready=False。"""
    _ = current_user
    from backend.shared.training.pit_universe import industry_pit_status
    return industry_pit_status(os.getenv("QM_QUANTDB_DATA_DIR") or "/data/quantdb")


@router.get("/training-sources", summary="获取可选 QuantDB 训练数据源（用户态）")
async def get_quantdb_training_sources(
    market: str | None = Query(None, description="市场（CN/HK/US/FUTURES…），默认 CN"),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """Return backend-defined source choices and published/readiness state."""
    _ = current_user
    return await load_quantdb_training_sources(market or "CN")


@router.get("/qlib-data-range", summary="获取 Qlib 数据日期范围")
async def get_qlib_data_range(
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """
    返回 qlib_data 的日期范围，用于前端日期选择器限制。
    读取 db/qlib_data/calendars/day.txt 获取交易日历。
    """
    _ = current_user
    qlib_data_dir = Path(resolve_qlib_provider_uri())
    calendars_path = qlib_data_dir / "calendars" / "day.txt"

    result = {
        "exists": False,
        "min_date": None,
        "max_date": None,
        "total_trading_days": 0,
    }

    if not calendars_path.exists():
        return result

    try:
        calendar = [
            line.strip()
            for line in calendars_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if calendar:
            result["exists"] = True
            result["min_date"] = calendar[0]
            result["max_date"] = calendar[-1]
            result["total_trading_days"] = len(calendar)
    except Exception as e:
        logger.warning("Failed to read qlib calendar: %s", e)

    return result


@router.post("/run-training", summary="启动云端模型训练任务（用户态）")
async def run_training(
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    return await submit_training_job(payload, background_tasks, current_user)


@router.get(
    "/training-runs/active", summary="获取当前用户最近/活跃的训练任务（切页恢复用）"
)
async def get_active_training_run(
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """优先从 redis 活跃索引返回该用户最近一次的进行中/最近训练任务快照。

    前端切页后再回到训练页时，用此接口恢复进度与日志（轮询的心智保持连续）。
    无任何记录时返回 200 + null。
    """
    latest = await get_latest_training_run_for_owner(current_user)
    # 无记录是正常态（新用户/从未训练）：返回 200 + null 而非 404，
    # 避免被前端全局错误拦截器当作异常处理，产生无意义的报错日志。
    return latest


def _finite_or_none(value: Any) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _first_metric(*values: Any) -> float | None:
    for value in values:
        num = _finite_or_none(value)
        if num is not None:
            return num
    return None


def _training_run_summary(
    row: dict[str, Any], strict_row: dict[str, Any] | None = None
) -> dict[str, Any]:
    """训练记录列表的一行摘要（结果页/日志仍走 detail 端点）。"""
    req = (
        row.get("request_payload")
        if isinstance(row.get("request_payload"), dict)
        else {}
    )
    res = row.get("result") if isinstance(row.get("result"), dict) else {}
    meta = res.get("metadata") if isinstance(res.get("metadata"), dict) else {}
    metrics = res.get("metrics") if isinstance(res.get("metrics"), dict) else {}
    test = metrics.get("test") if isinstance(metrics.get("test"), dict) else {}
    val = metrics.get("val") if isinstance(metrics.get("val"), dict) else {}
    eval_report = res.get("eval_report") or meta.get("eval_report") or {}
    by_split = (
        eval_report.get("by_split")
        if isinstance(eval_report, dict)
        and isinstance(eval_report.get("by_split"), dict)
        else {}
    )
    test_split = by_split.get("test") if isinstance(by_split.get("test"), dict) else {}
    val_split = by_split.get("val") if isinstance(by_split.get("val"), dict) else {}
    registration = (
        res.get("model_registration")
        if isinstance(res.get("model_registration"), dict)
        else {}
    )
    created = row.get("created_at")
    updated = row.get("updated_at")
    duration = None
    if isinstance(created, datetime) and isinstance(updated, datetime):
        duration = max(0.0, (updated - created).total_seconds())
    context = req.get("context") if isinstance(req.get("context"), dict) else {}
    market = str(req.get("market") or context.get("market") or "").upper()
    strict_summary = None
    if strict_row is not None:
        from backend.services.engine.training.run_compare import (
            summarize_strict as _summarize_strict,
        )

        strict_summary = _summarize_strict(strict_row)
    # 列表 SQL 只取长度（COALESCE(char_length(logs),0)），不把大日志整列拉回来；
    # 单测直接喂原始 row 时仍兼容 logs 字符串。
    logs_chars = row.get("logs_chars")
    if logs_chars is None:
        logs_chars = len(row.get("logs") or "")
    logs_chars = int(logs_chars or 0)
    return {
        "run_id": row.get("id"),
        "status": row.get("status"),
        "progress": int(row.get("progress") or 0),
        "created_at": created.isoformat() if isinstance(created, datetime) else None,
        "updated_at": updated.isoformat() if isinstance(updated, datetime) else None,
        "duration_seconds": round(duration, 1) if duration is not None else None,
        "display_name": (
            req.get("display_name")
            or req.get("job_name")
            or meta.get("display_name")
            or row.get("id")
        ),
        "model_type": req.get("model_type") or meta.get("model_type") or "",
        "market": market,
        "target_horizon_days": req.get("target_horizon_days")
        or meta.get("target_horizon_days"),
        "feature_count": meta.get("feature_count") or len(req.get("features") or []),
        "model_id": meta.get("model_id") or registration.get("model_id") or "",
        "metrics": {
            "test_rank_ic": _first_metric(test.get("rank_ic"), test_split.get("mean")),
            "test_icir": _first_metric(test.get("icir"), test_split.get("icir")),
            "test_auc": _first_metric(test.get("auc")),
            "test_rmse": _first_metric(test.get("rmse")),
            "val_rank_ic": _first_metric(val.get("rank_ic"), val_split.get("mean")),
            "val_icir": _first_metric(val.get("icir"), val_split.get("icir")),
        },
        "strict": strict_summary,
        "has_result": bool(res),
        "has_logs": logs_chars > 0,
        "logs_chars": logs_chars,
    }


@router.get("/training-runs", summary="训练记录列表（用户态，训练历史）")
async def list_training_runs(
    status: str | None = Query(
        None, description="按状态过滤（completed/failed/running…）"
    ),
    market: str | None = Query(None, description="按市场过滤（CN/HK/US/…）"),
    q: str | None = Query(None, description="搜索 run_id / 模型名"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """当前用户的训练历史（admin_training_jobs），按创建时间倒序。

    列表只回摘要（模型名/时间/耗时/测试段指标/严格评估 headline/日志有无）；
    点进某一条时前端再拉 ``/training-runs/{run_id}``（日志+完整结果）与
    ``/training-runs/{run_id}/request``（提交载荷），复用训练结束时的结果页。
    """
    from backend.shared.database_manager_v2 import get_session

    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "unknown")
    where = ["tenant_id = :tenant_id", "user_id = :user_id"]
    params: dict[str, Any] = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "limit": limit,
        "offset": offset,
    }
    if status:
        where.append("status = :status")
        params["status"] = status
    if market:
        where.append(
            "UPPER(COALESCE(request_payload->>'market', "
            "request_payload->'context'->>'market', '')) = :market"
        )
        params["market"] = market.upper()
    if q:
        where.append(
            "(id ILIKE :q OR request_payload->>'display_name' ILIKE :q "
            "OR request_payload->>'job_name' ILIKE :q)"
        )
        params["q"] = f"%{q.strip()}%"
    where_sql = " AND ".join(where)

    async with get_session(read_only=True) as db:
        total = int(
            (
                await db.execute(
                    text(f"SELECT COUNT(*) FROM admin_training_jobs WHERE {where_sql}"),
                    params,
                )
            ).scalar()
            or 0
        )
        rows = (
            (
                await db.execute(
                    text(
                        f"""
                        SELECT id, status, progress, created_at, updated_at,
                               request_payload, result,
                               COALESCE(char_length(logs), 0) AS logs_chars
                        FROM admin_training_jobs
                        WHERE {where_sql}
                        ORDER BY created_at DESC
                        LIMIT :limit OFFSET :offset
                        """
                    ),
                    params,
                )
            )
            .mappings()
            .all()
        )
        run_ids = [str(r.get("id")) for r in rows if r.get("id")]
        strict_map: dict[str, dict[str, Any]] = {}
        if run_ids:
            strict_rows = (
                (
                    await db.execute(
                        text(
                            """
                            SELECT run_id, status, report, error
                            FROM qm_training_strict_reports
                            WHERE run_id = ANY(:run_ids)
                            """
                        ),
                        {"run_ids": run_ids},
                    )
                )
                .mappings()
                .all()
            )
            strict_map = {str(r["run_id"]): dict(r) for r in strict_rows}
    items = [
        _training_run_summary(dict(r), strict_map.get(str(r.get("id")))) for r in rows
    ]
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


_MODEL_LIST_PREFS_DDL = """
CREATE TABLE IF NOT EXISTS qm_model_list_prefs (
    tenant_id VARCHAR(64) NOT NULL,
    user_id VARCHAR(64) NOT NULL,
    market VARCHAR(16) NOT NULL,
    prefs JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, user_id, market)
)
"""

_MODEL_LIST_SORT_KEYS = {
    "default",
    "created_desc",
    "created_asc",
    "name_asc",
    "test_ic_desc",
    "horizon_asc",
}

# 文件夹上限与字段长度：偏好是 JSONB 便利功能，脏数据一律丢弃而不是报错。
_MAX_FOLDERS = 200
_MAX_FOLDER_ASSIGNMENTS = 2000
_FOLDER_ID_MAX_LEN = 64
_FOLDER_NAME_MAX_LEN = 40
_MODEL_ID_MAX_LEN = 128


def _normalize_folders(value: Any) -> list[dict[str, str]]:
    """清洗文件夹定义：trim、去重（按 id）、长度上限、数量截断。"""
    if not isinstance(value, list):
        return []
    out: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            continue
        folder_id = raw.get("id")
        name = raw.get("name")
        if not isinstance(folder_id, str) or not isinstance(name, str):
            continue
        folder_id = folder_id.strip()
        name = name.strip()
        if not folder_id or not name:
            continue
        if len(folder_id) > _FOLDER_ID_MAX_LEN or len(name) > _FOLDER_NAME_MAX_LEN:
            continue
        if folder_id in seen_ids:
            continue
        seen_ids.add(folder_id)
        out.append({"id": folder_id, "name": name})
        if len(out) >= _MAX_FOLDERS:
            break
    return out


def _normalize_model_folders(value: Any, valid_folder_ids: set[str]) -> dict[str, str]:
    """清洗模型→文件夹分配：只保留指向已存在文件夹的条目。"""
    if not isinstance(value, dict):
        return {}
    out: dict[str, str] = {}
    for raw_model_id, raw_folder_id in value.items():
        if not isinstance(raw_model_id, str) or not isinstance(raw_folder_id, str):
            continue
        model_id = raw_model_id.strip()
        folder_id = raw_folder_id.strip()
        if not model_id or len(model_id) > _MODEL_ID_MAX_LEN:
            continue
        if folder_id not in valid_folder_ids:
            continue
        out[model_id] = folder_id
        if len(out) >= _MAX_FOLDER_ASSIGNMENTS:
            break
    return out


def _normalize_model_list_prefs(payload: Any) -> dict[str, Any]:
    """清洗置顶/收藏/排序/文件夹偏好：去重、截断、白名单。"""
    data = payload if isinstance(payload, dict) else {}

    def _clean_ids(value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            if not isinstance(raw, str):
                continue
            item = raw.strip()
            if not item or item in seen or len(item) > 128:
                continue
            seen.add(item)
            out.append(item)
            if len(out) >= 500:
                break
        return out

    sort_key = str(data.get("sort_key") or "default")
    if sort_key not in _MODEL_LIST_SORT_KEYS:
        sort_key = "default"
    folders = _normalize_folders(data.get("folders"))
    folder_ids = {item["id"] for item in folders}
    return {
        "pinned": _clean_ids(data.get("pinned")),
        "favorites": _clean_ids(data.get("favorites")),
        "sort_key": sort_key,
        "folders": folders,
        "model_folders": _normalize_model_folders(
            data.get("model_folders"), folder_ids
        ),
    }


def _decode_prefs_json(raw: Any) -> Any:
    """DB 里的 prefs 列可能以 JSON 字符串返回（驱动差异），统一解码。"""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw


def _merge_absent_folder_prefs(
    incoming: dict[str, Any],
    provided_fields: set[str],
    existing_raw: Any,
) -> dict[str, Any]:
    """旧版前端不发送文件夹字段时，保留服务端已有分组，避免一次保存清空。

    新前端总是显式发送 folders/model_folders（哪怕是空数组），此时以用户选择为准。
    """
    if {"folders", "model_folders"} & provided_fields:
        return incoming
    existing = _normalize_model_list_prefs(_decode_prefs_json(existing_raw))
    return {
        **incoming,
        "folders": existing["folders"],
        "model_folders": existing["model_folders"],
    }


def _market_key(value: str | None) -> str:
    return (str(value or "CN").strip().upper() or "CN")[:16]


class ModelFolderPayload(BaseModel):
    id: str = Field(max_length=64)
    name: str = Field(max_length=40)


class ModelListPrefsPayload(BaseModel):
    market: str = Field(default="CN", max_length=16)
    pinned: list[str] = Field(default_factory=list)
    favorites: list[str] = Field(default_factory=list)
    sort_key: str = Field(default="default", max_length=32)
    folders: list[ModelFolderPayload] = Field(default_factory=list)
    model_folders: dict[str, str] = Field(default_factory=dict)


@router.get("/list-prefs", summary="模型列表偏好（置顶/收藏/排序/文件夹，跨重启保存）")
async def get_model_list_prefs(
    market: str = Query("CN", max_length=16),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """置顶/收藏/排序/文件夹按 用户 × 市场 存 PG；localStorage 只作前端缓存。"""
    from backend.shared.database_manager_v2 import get_session

    tenant_id, user_id = _owner_scope(current_user)
    market_key = _market_key(market)
    async with get_session(read_only=False) as db:
        await db.execute(text(_MODEL_LIST_PREFS_DDL))
        raw = (
            await db.execute(
                text(
                    """
                    SELECT prefs FROM qm_model_list_prefs
                    WHERE tenant_id = :tenant_id AND user_id = :user_id AND market = :market
                    """
                ),
                {"tenant_id": tenant_id, "user_id": user_id, "market": market_key},
            )
        ).scalar()
    raw = _decode_prefs_json(raw)
    return {"market": market_key, **_normalize_model_list_prefs(raw)}


@router.put("/list-prefs", summary="保存模型列表偏好（置顶/收藏/排序/文件夹）")
async def save_model_list_prefs(
    payload: ModelListPrefsPayload,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    from backend.shared.database_manager_v2 import get_session

    tenant_id, user_id = _owner_scope(current_user)
    market_key = _market_key(payload.market)
    prefs = _normalize_model_list_prefs(payload.model_dump())
    async with get_session(read_only=False) as db:
        await db.execute(text(_MODEL_LIST_PREFS_DDL))
        if not ({"folders", "model_folders"} & set(payload.model_fields_set)):
            existing_raw = (
                await db.execute(
                    text(
                        """
                        SELECT prefs FROM qm_model_list_prefs
                        WHERE tenant_id = :tenant_id AND user_id = :user_id AND market = :market
                        """
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id, "market": market_key},
                )
            ).scalar()
            prefs = _merge_absent_folder_prefs(
                prefs, set(payload.model_fields_set), existing_raw
            )
        await db.execute(
            text(
                """
                INSERT INTO qm_model_list_prefs (tenant_id, user_id, market, prefs, updated_at)
                VALUES (:tenant_id, :user_id, :market, CAST(:prefs AS JSONB), NOW())
                ON CONFLICT (tenant_id, user_id, market)
                DO UPDATE SET prefs = EXCLUDED.prefs, updated_at = NOW()
                """
            ),
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "market": market_key,
                "prefs": json.dumps(prefs, ensure_ascii=False),
            },
        )
    return {"market": market_key, **prefs, "saved": True}


@router.get(
    "/training-runs/compare",
    summary="训练 run 对比（同口径严格评估 + 配置 diff + 单轴判定）",
)
async def compare_training_runs(
    ids: str = Query(..., description="逗号分隔 run_id（2~5 个）"),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    run_ids = [x.strip() for x in str(ids or "").split(",") if x.strip()]
    if not (2 <= len(run_ids) <= 5):
        raise HTTPException(status_code=422, detail="ids 需要 2~5 个 run_id")

    from backend.services.engine.training.run_compare import (
        canonical_config,
        config_diff,
        diff_axes,
        is_single_axis,
        summarize_strict,
    )
    from backend.services.engine.training.strict_eval_service import fetch_report

    rows: list[dict[str, Any]] = []
    configs: list[dict[str, Any]] = []
    for rid in run_ids:
        detail = await get_training_run_for_owner(rid, current_user)
        request = await get_training_run_request_for_owner(rid, current_user)
        payload = request.get("request") if isinstance(request, dict) else {}
        payload = payload if isinstance(payload, dict) else {}
        cfg = canonical_config(payload)
        report = await fetch_report(rid)
        result = detail.get("result") if isinstance(detail, dict) else {}
        meta = (result or {}).get("metadata") or {}
        eval_report = (result or {}).get("eval_report") or meta.get("eval_report") or {}
        by_split = (eval_report or {}).get("by_split") or {}
        test_split = by_split.get("test") or {}
        test_metrics = ((result or {}).get("metrics") or {}).get("test") or {}
        lineage = meta.get("lineage") if isinstance(meta.get("lineage"), dict) else {}
        lgb_params = (
            payload.get("lgb_params")
            if isinstance(payload.get("lgb_params"), dict)
            else {}
        )
        trained_count = meta.get("feature_count")
        rows.append(
            {
                "run_id": rid,
                "status": detail.get("status"),
                "display_name": payload.get("display_name")
                or payload.get("job_name")
                or meta.get("display_name")
                or rid,
                "model_type": payload.get("model_type"),
                "target_horizon_days": payload.get("target_horizon_days"),
                "feature_count": trained_count or len(payload.get("features") or []),
                "seed": lineage.get("seed")
                if lineage.get("seed") is not None
                else lgb_params.get("seed"),
                "test_rank_ic": test_metrics.get("rank_ic")
                if test_metrics.get("rank_ic") is not None
                else test_split.get("mean"),
                "strict": summarize_strict(report),
            }
        )
        configs.append(cfg)

    baseline = configs[0]
    rows[0]["diff_vs_baseline"] = []
    rows[0]["diff_axes"] = []
    rows[0]["single_axis"] = True
    for idx in range(1, len(rows)):
        diffs = config_diff(baseline, configs[idx])
        rows[idx]["diff_vs_baseline"] = diffs
        rows[idx]["diff_axes"] = diff_axes(diffs)
        rows[idx]["single_axis"] = is_single_axis(diffs)
    return {"baseline_run_id": run_ids[0], "runs": rows}


@router.get("/training-runs/{run_id}", summary="获取训练任务状态（用户态）")
async def get_training_run(
    run_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    return await get_training_run_for_owner(run_id, current_user)


@router.get(
    "/training-runs/{run_id}/request",
    summary="获取训练任务已提交的请求载荷（用户态，一次性拉取用）",
)
async def get_training_run_request(
    run_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    return await get_training_run_request_for_owner(run_id, current_user)


@router.get(
    "/training-runs/{run_id}/strict-report",
    summary="获取训练 run 的严格评估报告（用户态）",
)
async def get_training_run_strict_report(
    run_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    await get_training_run_for_owner(run_id, current_user)  # 所有权/存在性校验
    from backend.services.engine.training.strict_eval_service import fetch_report

    report = await fetch_report(run_id)
    if report is None:
        raise HTTPException(status_code=404, detail="strict_report_not_ready")
    return report


@router.get(
    "/training-runs/{run_id}/audit-report",
    summary="获取训练 run 的数据审计报告（用户态）",
)
async def get_training_run_audit_report(
    run_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    await get_training_run_for_owner(run_id, current_user)
    from backend.services.engine.training.pit_audit_service import fetch_audit

    audit = await fetch_audit(run_id)
    if audit is None:
        raise HTTPException(status_code=404, detail="audit_report_not_ready")
    return audit


@router.post("/training-runs/{run_id}/cancel", summary="取消训练任务（用户态）")
async def cancel_training_run(
    run_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    return await _cancel_training_run(run_id, current_user)


@router.get("", summary="获取当前用户模型列表（用户态）")
async def list_user_models(
    include_archived: bool = False,
    market: str | None = None,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    models = await model_registry_service.list_models(
        tenant_id=tenant_id,
        user_id=user_id,
        include_archived=include_archived,
        market=market,
    )
    # 补「最近推理日期」：模型管理页要能一眼看出哪些模型从来没跑过推理/最近跑失败。
    # 口径：last_inference_date = 最近一次成功推理的基准数据日（data_trade_date）；
    # last_status 取最近一次运行（含失败），避免「最近一次失败」被成功日期掩盖。
    inference_map: dict[str, dict[str, Any]] = {}
    try:
        async with get_session(read_only=True) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            WITH latest AS (
                                SELECT DISTINCT ON (model_id)
                                       model_id, status AS last_status, created_at AS last_run_at
                                FROM qm_model_inference_runs
                                WHERE tenant_id = :tenant_id AND user_id = :user_id
                                ORDER BY model_id, created_at DESC
                            ), agg AS (
                                SELECT model_id,
                                       MAX(data_trade_date) FILTER (WHERE status = 'completed') AS last_inference_date,
                                       MAX(prediction_trade_date) FILTER (WHERE status = 'completed') AS last_prediction_date,
                                       MAX(created_at) FILTER (WHERE status = 'completed') AS last_success_at
                                FROM qm_model_inference_runs
                                WHERE tenant_id = :tenant_id AND user_id = :user_id
                                GROUP BY model_id
                            )
                            SELECT a.model_id, a.last_inference_date, a.last_prediction_date,
                                   a.last_success_at, l.last_status, l.last_run_at
                            FROM agg a LEFT JOIN latest l USING (model_id)
                            """
                        ),
                        {"tenant_id": tenant_id, "user_id": user_id},
                    )
                )
                .mappings()
                .all()
            )
        for row in rows:
            inference_map[str(row["model_id"])] = {
                "last_inference_date": row["last_inference_date"].isoformat()
                if row["last_inference_date"]
                else None,
                "last_prediction_date": row["last_prediction_date"].isoformat()
                if row["last_prediction_date"]
                else None,
                "last_success_at": row["last_success_at"].isoformat()
                if row["last_success_at"]
                else None,
                "last_status": row["last_status"],
                "last_run_at": row["last_run_at"].isoformat()
                if row["last_run_at"]
                else None,
            }
    except Exception as exc:  # pragma: no cover - 诊断字段失败不能拖垮模型列表
        logger.warning("模型列表补充最近推理日期失败: %s", exc)
    # 补资产健全性：注册表里的行可能指向已被清走/从未落盘的目录。治理面板
    # 要能一眼看出「哪些模型点了也跑不起来」，否则只能靠逐个试错发现。
    enriched = [
        {
            **m,
            "asset_gaps": model_asset_gaps(str(m.get("storage_path") or "")),
            "last_inference": inference_map.get(str(m.get("model_id") or "")),
        }
        for m in models
    ]
    return {"items": enriched, "total": len(enriched)}


@router.get("/default", summary="获取当前用户默认模型（用户态）")
async def get_default_model(
    market: str | None = Query(
        None, description="按市场过滤默认模型（CN/HK/US/FUTURES/CRYPTO）"
    ),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await model_registry_service.get_default_model(
        tenant_id=tenant_id, user_id=user_id, market=market
    )
    if not model:
        raise HTTPException(status_code=404, detail="Default model not found")
    return model


@router.patch("/default", summary="设置当前用户默认模型（用户态）")
async def set_default_model(
    payload: SetDefaultModelRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    existing = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=payload.model_id
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Model not found")
    admission = await _require_signal_admission(
        payload.model_id, existing, force=payload.force, action="set_default"
    )
    try:
        model = await model_registry_service.set_default_model(
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=payload.model_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if admission is not None and isinstance(model, dict):
        return {**model, "admission": admission}
    return model


@router.get("/strategy-bindings/{strategy_id}", summary="获取策略模型绑定（用户态）")
async def get_strategy_binding(
    strategy_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    binding = await model_registry_service.get_strategy_binding(
        tenant_id=tenant_id,
        user_id=user_id,
        strategy_id=strategy_id,
    )
    if not binding:
        raise HTTPException(status_code=404, detail="Strategy binding not found")
    return binding


@router.put("/strategy-bindings/{strategy_id}", summary="设置策略模型绑定（用户态）")
async def set_strategy_binding(
    strategy_id: str,
    payload: SetStrategyBindingRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    existing = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=payload.model_id
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Model not found")
    admission = await _require_signal_admission(
        payload.model_id, existing, force=payload.force, action="bind_strategy"
    )
    try:
        binding = await model_registry_service.set_strategy_binding(
            tenant_id=tenant_id,
            user_id=user_id,
            strategy_id=strategy_id,
            model_id=payload.model_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if admission is not None and isinstance(binding, dict):
        return {**binding, "admission": admission}
    return binding


@router.delete("/strategy-bindings/{strategy_id}", summary="解除策略模型绑定（用户态）")
async def delete_strategy_binding(
    strategy_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    deleted = await model_registry_service.delete_strategy_binding(
        tenant_id=tenant_id,
        user_id=user_id,
        strategy_id=strategy_id,
    )
    return {"deleted": bool(deleted), "strategy_id": strategy_id}


@router.get("/{model_id}/drift", summary="获取模型数据漂移 PSI 详情（用户态）")
async def get_model_drift(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id
    )
    # 兼容：部分历史模型在 admin/00000001 下，当前用户如为 default 则放宽到租户内任意所有者
    if not model:
        async with get_session(read_only=True) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT tenant_id, user_id, model_id, storage_path, model_file,
                               metadata_json, metrics_json, is_default, created_at
                        FROM qm_user_models
                        WHERE tenant_id = :tenant_id AND model_id = :model_id
                        LIMIT 1
                        """
                        ),
                        {"tenant_id": tenant_id, "model_id": model_id},
                    )
                )
                .mappings()
                .first()
            )
            if row:
                model = {
                    "tenant_id": row["tenant_id"],
                    "user_id": row["user_id"],
                    "model_id": row["model_id"],
                    "storage_path": row["storage_path"],
                    "model_file": row["model_file"],
                    "metadata_json": row["metadata_json"]
                    if isinstance(row["metadata_json"], dict)
                    else {},
                    "metrics_json": row["metrics_json"]
                    if isinstance(row["metrics_json"], dict)
                    else {},
                    "is_default": row["is_default"],
                    "created_at": row["created_at"],
                }
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    metadata = (
        model.get("metadata_json")
        if isinstance(model.get("metadata_json"), dict)
        else {}
    )
    drift = metadata.get("drift") if isinstance(metadata.get("drift"), dict) else None
    if not drift or not drift.get("enabled"):
        drift = (
            metadata.get("drift") if isinstance(metadata.get("drift"), dict) else None
        )
    if not drift:
        return {"enabled": False, "reason": "drift not available", "model_id": model_id}
    return {"model_id": model_id, **drift}


#: 大盘分析可叠加的指数（按市场；QuantDB index_daily 后缀口径；顺序即前端图例顺序）
#: FUTURES 无 index_daily，走 ccidx_index（中证商品期货指数）单独取数。
_MARKET_REGIME_INDICES_BY_MARKET: dict[str, tuple[tuple[str, str], ...]] = {
    "CN": (
        ("000300.SH", "沪深300"),
        ("000905.SH", "中证500（沪深500）"),
        ("000852.SH", "中证1000（沪深1000）"),
        ("000001.SH", "上证综指（沪市）"),
        ("399001.SZ", "深证成指（深市）"),
    ),
    "HK": (
        ("HSI.HK", "恒生指数"),
        ("HSCEI.HK", "恒生国企"),
        ("HSTECH.HK", "恒生科技"),
        ("HSCCI.HK", "恒生红筹"),
    ),
    "US": (
        ("SPX.US", "标普500"),
        ("NDX.US", "纳斯达克100"),
        ("DJI.US", "道琼斯工业"),
        ("IXIC.US", "纳斯达克综指"),
    ),
    "FUTURES": (
        ("100001.CCI", "中证商品期货指数"),
        ("000001.CCI", "中证商品期货价格指数"),
    ),
    "CRYPTO": (),
}
# 兼容旧常量名（同模块内/外部若还引用 CN 表）
_MARKET_REGIME_INDICES = _MARKET_REGIME_INDICES_BY_MARKET["CN"]


def _model_market_tag(meta: dict[str, Any], storage_path: str = "") -> str:
    """模型市场标签（metadata.market → context.market → 目录 metadata.json）。"""
    ctx = meta.get("context") if isinstance(meta.get("context"), dict) else {}
    raw = str(meta.get("market") or ctx.get("market") or "").upper().strip()
    if "FUT" in raw:
        return "FUTURES"
    if "CRYPTO" in raw or "加密" in raw:
        return "CRYPTO"
    if "HONG" in raw or raw in {"HK", "HKEX", "XHKG", "港股"}:
        return "HK"
    if raw in {"US", "NYSE", "XNYS", "NASDAQ", "XNAS", "AMEX"} or "US_STOCK" in raw:
        return "US"
    if raw in {"CN", "A", "A_SHARE", "SSE", "XSHG", "SZSE"} or "A股" in raw:
        return "CN"
    if storage_path:
        return _get_model_market(Path(storage_path))
    return "CN"


def _market_regime_indices(market: str) -> tuple[tuple[str, str], ...]:
    return _MARKET_REGIME_INDICES_BY_MARKET.get(market, ())


def _hk_index_constituents(index_code: str) -> list[str]:
    """港指最新成分（index_membership/dt=*/HSI.parquet 等）；缺快照 → 空表。"""
    if not index_code.upper().endswith(".HK"):
        return []
    try:
        import pandas as pd

        from backend.shared.feature_source import resolve_market_root

        root = resolve_market_root("HK") / "2_base_sector" / "index_membership"
        for d in sorted(root.glob("dt=*"), reverse=True):
            f = d / f"{index_code.upper()[:-3]}.parquet"
            if not f.is_file():
                continue
            df = pd.read_parquet(f)
            if "stock_code" not in df.columns:
                continue
            return sorted(
                {str(x).upper().strip() for x in df["stock_code"] if str(x).strip()}
            )
    except Exception as exc:  # noqa: BLE001 - 成分缺失回退全市场
        logger.warning("港股指数成分读取失败 %s: %s", index_code, exc)
    return []


def _load_futures_regime_closes(
    symbols: list[str], start_iso: str, end_iso: str
) -> dict[str, dict[str, float]]:
    """期货大盘分析指数（ccidx_index）：code → {YYYY-MM-DD: close}。"""
    import pandas as pd

    from backend.shared.feature_source import resolve_market_root

    path = (
        resolve_market_root("FUTURES")
        / "2_base_sector"
        / "ccidx_index"
        / "data.parquet"
    )
    if not path.is_file():
        raise FileNotFoundError(f"期货指数数据缺失: {path}")
    df = pd.read_parquet(path, columns=["time", "index_code", "close"])
    if df.empty:
        return {}
    df = df[df["index_code"].astype(str).isin(symbols)].copy()
    if df.empty:
        return {}
    df["time"] = pd.to_datetime(df["time"], errors="coerce").dt.strftime("%Y-%m-%d")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = df.dropna(subset=["time", "close"])
    df = df[(df["time"] >= start_iso) & (df["time"] <= end_iso)]
    out: dict[str, dict[str, float]] = {}
    for row in df.itertuples(index=False):
        try:
            close = float(row.close)
        except (TypeError, ValueError):
            continue
        if close > 0:
            out.setdefault(str(row.index_code), {})[str(row.time)] = round(close, 4)
    return out


def _align_index_points(
    score_dates: list[str], closes: dict[str, float], offset: int
) -> list[dict[str, Any]]:
    """指数收盘对齐到信号日：信号日 T 取 T+offset 个交易日（默认次日可交易）。

    均分是**信号日 T** 的分数（用 T 日收盘及之前的数据算出），而行情收益从
    T+1 才开始；同日期叠加会让曲线整体错开一天。offset=1 即「T 的分数 vs
    T+1 的指数」；T+N 模型可传 horizon。缺失日不猜（跳过），由前端 connectNulls。
    """
    if not closes:
        return []
    index_dates = sorted(closes)
    pos_by_date = {day: i for i, day in enumerate(index_dates)}
    step = max(0, int(offset))
    points: list[dict[str, Any]] = []
    for day in score_dates:
        pos = pos_by_date.get(day)
        if pos is None:
            continue
        target_pos = pos + step
        if target_pos >= len(index_dates):
            continue
        target = index_dates[target_pos]
        points.append(
            {
                "trade_date": day,
                "index_date": target,
                "close": closes[target],
            }
        )
    return points


def _index_scope(index_code: str, market: str = "CN") -> tuple[str, Any]:
    """指数对应的**分数口径**：交易所宽基按代码前缀，指数成分按成分股。

    - CN：上证综指 → 全部 SH 前缀；深证成指 → 全部 SZ 前缀；
      沪深300/中证500/中证1000 → QuantDB index_weights 成分股（prefix 化）；
    - HK：HSI/HSCEI/HSTECH/HSCCI → 最新 ``index_membership`` 成分股；
    - US/FUTURES：无成分快照 → ("all", None)，前端回退全市场均分。
    """
    if market == "HK":
        symbols = _hk_index_constituents(index_code)
        return ("constituents", symbols) if symbols else ("all", None)
    if market != "CN":
        return "all", None
    if index_code == "000001.SH":
        return "exchange", "SH"
    if index_code == "399001.SZ":
        return "exchange", "SZ"
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
        from backend.shared.stock_utils import StockCodeUtil

        frame = QuantDBDataHub.get_instance().fetch_index_weights(index_code)
        symbol_col = next(
            (
                c
                for c in ("Symbol", "symbol", "wind_code", "ConstituentCode")
                if c in frame.columns
            ),
            None,
        )
        if symbol_col and len(frame):
            symbols = sorted(
                {
                    StockCodeUtil.to_prefix(str(raw))
                    for raw in frame[symbol_col].tolist()
                    if str(raw or "").strip()
                }
            )
            if symbols:
                return "constituents", symbols
    except Exception as exc:  # noqa: BLE001 - 成分读不到按全市场回落
        logger.warning("指数成分读取失败 %s: %s", index_code, exc)
    return "all", None


def _scoped_score_stats(
    parquet_file: str,
    score_col: str,
    date_col: str,
    kind: str,
    value: Any,
    start_iso: str,
    end_iso: str,
) -> dict[str, dict[str, Any]]:
    """按指数口径计算逐日均分（成分股 join / 交易所前缀），返回 {日期: {avg,median,count}}。"""
    if kind == "all" or not parquet_file or not score_col or not date_col:
        return {}
    try:
        import duckdb

        con = duckdb.connect()
        window = (
            f"CAST(p.{date_col} AS DATE) >= DATE '{start_iso}' "
            f"AND CAST(p.{date_col} AS DATE) <= DATE '{end_iso}' "
            f"AND CAST(p.{score_col} AS DOUBLE) IS NOT NULL"
        )
        if kind == "exchange":
            query = (
                f"SELECT CAST(p.{date_col} AS VARCHAR) AS d, "
                f"AVG(CAST(p.{score_col} AS DOUBLE))::DOUBLE AS a, "
                f"MEDIAN(CAST(p.{score_col} AS DOUBLE))::DOUBLE AS m, "
                f"COUNT(*)::INTEGER AS c "
                f"FROM read_parquet('{parquet_file}') p "
                f"WHERE {window} AND CAST(p.symbol AS VARCHAR) LIKE '{value}%' "
                f"GROUP BY 1"
            )
        else:
            con.execute("CREATE TEMP TABLE idx_map(symbol VARCHAR)")
            con.executemany(
                "INSERT INTO idx_map VALUES (?)", [(str(s),) for s in value or []]
            )
            query = (
                f"SELECT CAST(p.{date_col} AS VARCHAR) AS d, "
                f"AVG(CAST(p.{score_col} AS DOUBLE))::DOUBLE AS a, "
                f"MEDIAN(CAST(p.{score_col} AS DOUBLE))::DOUBLE AS m, "
                f"COUNT(*)::INTEGER AS c "
                f"FROM read_parquet('{parquet_file}') p "
                f"JOIN idx_map m ON CAST(p.symbol AS VARCHAR) = m.symbol "
                f"WHERE {window} GROUP BY 1"
            )
        rows = con.execute(query).fetchall()
        con.close()
        return {
            str(d)[:10]: {
                "avg_score": round(float(a or 0), 4),
                "median_score": round(float(m or 0), 4),
                "count": int(c or 0),
            }
            for d, a, m, c in rows
        }
    except Exception as exc:  # noqa: BLE001 - 范围均分失败回退全市场
        logger.warning(
            "指数范围均分读取失败 kind=%s value=%s: %s",
            kind,
            value if kind == "exchange" else (len(value or []),),
            exc,
        )
        return {}


@router.get("/{model_id}/market-regime", summary="获取模型大盘三态时序（用户态）")
async def get_model_market_regime(
    model_id: str,
    window: int = Query(90, ge=1, le=200, description="近 N 个交易日"),
    index_offset: int = Query(
        1,
        ge=0,
        le=20,
        description="指数相对信号日错开 N 个交易日（1=次日可交易；0=同日期）",
    ),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id
    )
    if not model:
        async with get_session(read_only=True) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT tenant_id, user_id, model_id, storage_path, model_file,
                               metadata_json, metrics_json, is_default, created_at
                        FROM qm_user_models
                        WHERE tenant_id = :tenant_id AND model_id = :model_id
                        LIMIT 1
                        """
                        ),
                        {"tenant_id": tenant_id, "model_id": model_id},
                    )
                )
                .mappings()
                .first()
            )
            if row:
                model = {
                    "tenant_id": row["tenant_id"],
                    "user_id": row["user_id"],
                    "model_id": row["model_id"],
                    "storage_path": row["storage_path"],
                    "model_file": row["model_file"],
                    "metadata_json": row["metadata_json"]
                    if isinstance(row["metadata_json"], dict)
                    else {},
                    "metrics_json": row["metrics_json"]
                    if isinstance(row["metrics_json"], dict)
                    else {},
                    "is_default": row["is_default"],
                    "created_at": row["created_at"],
                }
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    model_meta = (
        model.get("metadata_json")
        if isinstance(model.get("metadata_json"), dict)
        else {}
    )
    try:
        horizon_days = max(1, int(model_meta.get("target_horizon_days") or 1))
    except (TypeError, ValueError):
        horizon_days = 1
    model_market = _model_market_tag(model_meta, str(model.get("storage_path") or ""))
    regime_indices = _market_regime_indices(model_market)
    # 全市场均值量级小（Top100 均值约 0.02~0.05，全市场约低一个量级），阈值相应下调
    bull_thr, bear_thr = 0.01, 0.0
    series: list[dict[str, Any]] = []

    def _regime_point(
        trade_date: str, avg_score: float, median_score: float, cnt: int
    ) -> dict[str, Any]:
        regime = (
            "bull"
            if avg_score >= bull_thr
            else "bear"
            if avg_score < bear_thr
            else "sideways"
        )
        color = (
            "#ef4444"
            if regime == "bull"
            else "#10b981"
            if regime == "bear"
            else "#94a3b8"
        )
        return {
            "trade_date": str(trade_date)[:10],
            "avg_score": round(avg_score, 4),
            "median_score": round(float(median_score or 0), 4),
            "count": int(cnt or 0),
            "regime": regime,
            "color": color,
        }

    try:
        # ── 主路径：读 pred.parquet（全市场截面，B 套）──────────────────────
        # 大盘分析反映「模型对全市场的打分均值」。pred.parquet 是全市场
        # 稳定分数源；engine_signal_scores 会被个股推理（仅持久化个别标点）污染，
        # 若以其为主会导致「大盘分析只显示个股数据」。故优先读 pred.parquet。
        storage_path = str(model.get("storage_path") or "").strip()
        parquet_file: Path | None = None
        # 供指数「范围均分」二次查询复用（成分股/交易所前缀口径）
        pred_file_path: str | None = None
        pred_score_col: str | None = None
        pred_date_col: str | None = None
        if storage_path:
            import duckdb

            pred_path = Path(storage_path) / "pred.parquet"
            # 兼容部分模型 pred 存储在上级或 pred/ 目录
            candidates = [
                pred_path,
                Path(storage_path) / "pred" / "pred.parquet",
                Path(storage_path) / "pred.parquet",
            ]
            parquet_file = next((p for p in candidates if p.is_file()), None)
            if parquet_file:
                try:
                    con = duckdb.connect()
                    # 统一字段：pred / fusion_score 均可能
                    cols = [
                        r[0]
                        for r in con.execute(
                            f"SELECT * FROM read_parquet('{str(parquet_file)}') LIMIT 0"
                        ).description
                    ]
                    score_col = (
                        "pred"
                        if "pred" in cols
                        else "fusion_score"
                        if "fusion_score" in cols
                        else None
                    )
                    date_col = (
                        "trade_date"
                        if "trade_date" in cols
                        else "date"
                        if "date" in cols
                        else None
                    )
                    if score_col and date_col:
                        pred_file_path = str(parquet_file)
                        pred_score_col = score_col
                        pred_date_col = date_col
                        q = f"""
                            SELECT CAST({date_col} AS VARCHAR) AS trade_date,
                                   AVG(CAST({score_col} AS DOUBLE))::DOUBLE AS avg_score,
                                   MEDIAN(CAST({score_col} AS DOUBLE))::DOUBLE AS median_score,
                                   COUNT(*)::INTEGER AS cnt
                            FROM read_parquet('{str(parquet_file)}')
                            WHERE CAST({score_col} AS DOUBLE) IS NOT NULL
                            GROUP BY {date_col}
                            ORDER BY {date_col} DESC
                            LIMIT {int(window)}
                        """
                        rows2 = con.execute(q).fetchall()
                        for trade_date, avg_score, median_score, cnt in rows2:
                            try:
                                avg = float(avg_score or 0)
                            except Exception:
                                continue
                            series.append(
                                _regime_point(trade_date, avg, median_score, cnt)
                            )
                        con.close()
                except Exception as exc:
                    logger.warning(
                        "market-regime pred.parquet 主读失败 %s: %s",
                        model_id,
                        exc,
                    )

        # ── 兜底路径：无 pred.parquet（或读取为空）时读 engine_signal_scores ──
        # 仅作回退；个股推理只写个别标点的缺点在无 pred.parquet 的旧模型上难免，
        # 但此时无全市场分数源可用，只能以信号表近似。
        if not series:
            async with get_session(read_only=True) as session:
                rows = (
                    (
                        await session.execute(
                            text(
                                """
                                SELECT r.data_trade_date::text AS trade_date,
                                       AVG(top.fusion_score)::float AS avg_score,
                                       PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY top.fusion_score)::float AS median_score,
                                       COUNT(*)::int AS cnt
                                FROM qm_model_inference_runs r
                                 JOIN LATERAL (
                                     SELECT s.fusion_score
                                     FROM engine_signal_scores s
                                     WHERE s.run_id = r.run_id AND s.tenant_id = r.tenant_id AND s.user_id = r.user_id
                                 ) top ON true
                                WHERE r.tenant_id = :tenant_id AND r.user_id = :user_id
                                  AND r.model_id = :model_id AND r.status = 'completed'
                                GROUP BY r.data_trade_date
                                ORDER BY r.data_trade_date DESC
                                LIMIT :window
                                """
                            ),
                            {
                                "tenant_id": tenant_id,
                                "user_id": user_id,
                                "model_id": model_id,
                                "window": int(window),
                            },
                        )
                    )
                    .mappings()
                    .all()
                )
            for row in rows:
                d = dict(row)
                avg = float(d.get("avg_score") or 0)
                series.append(
                    _regime_point(
                        str(d.get("trade_date") or "")[:10],
                        avg,
                        float(d.get("median_score") or 0),
                        int(d.get("cnt") or 0),
                    )
                )
        series.sort(key=lambda x: x["trade_date"])
        # 仅保留最近 90 交易日
        if len(series) > int(window):
            series = series[-int(window) :]

        # ── 指数叠加：与均分同日期轴，供前端「时序分 × 大盘指数」对比 ──────
        # 只读 index_daily（QuantDB），失败不阻断主曲线（返回 indices_error 如实标注）。
        indices: list[dict[str, Any]] = []
        indices_error: str | None = None
        if series and regime_indices:
            start_iso = str(series[0]["trade_date"])
            # 指数取到「今天」而不是序列末日：错开 N 个交易日需要末日之后的收盘
            end_iso = date.today().isoformat()
            # 各指数的分数口径（成分股 / 交易所前缀 / 全市场）
            index_scopes = {
                code: _index_scope(code, model_market) for code, _ in regime_indices
            }
            scope_stats: dict[str, dict[str, dict[str, Any]]] = {}
            if pred_file_path and pred_score_col and pred_date_col:
                for code, _name in regime_indices:
                    kind, value = index_scopes[code]
                    if kind == "all":
                        continue
                    stats = await asyncio.to_thread(
                        _scoped_score_stats,
                        pred_file_path,
                        pred_score_col,
                        pred_date_col,
                        kind,
                        value,
                        start_iso,
                        end_iso,
                    )
                    if stats:
                        scope_stats[code] = stats
            try:
                if model_market == "FUTURES":
                    # 期货没有 index_daily；大盘对比走中证商品期货指数
                    closes = await asyncio.to_thread(
                        _load_futures_regime_closes,
                        [code for code, _ in regime_indices],
                        start_iso,
                        end_iso,
                    )
                else:
                    from backend.shared.benchmark import load_index_frame

                    frame = await asyncio.to_thread(
                        load_index_frame,
                        columns=("close",),
                        symbols=[code for code, _ in regime_indices],
                        start=start_iso,
                        end=end_iso,
                        market=model_market,
                    )
                    closes = {}
                    for record in frame.to_dict("records"):
                        code = str(record.get("symbol") or "")
                        day = str(record.get("time"))[:10]
                        try:
                            close = float(record.get("close"))
                        except (TypeError, ValueError):
                            continue
                        if close > 0:
                            closes.setdefault(code, {})[day] = round(close, 4)
                dates = [str(point["trade_date"]) for point in series]
                for code, name in regime_indices:
                    day_map = closes.get(code) or {}
                    points = _align_index_points(dates, day_map, index_offset)
                    if points:
                        stats = scope_stats.get(code) or {}
                        for point in points:
                            scoped = stats.get(point["trade_date"])
                            if scoped:
                                point.update(scoped)
                        kind, value = index_scopes[code]
                        indices.append(
                            {
                                "code": code,
                                "name": name,
                                "scope": (
                                    "constituents"
                                    if kind == "constituents"
                                    else "exchange"
                                    if kind == "exchange"
                                    else "all_market"
                                ),
                                "constituent_count": (
                                    len(value) if kind == "constituents" else None
                                ),
                                "points": points,
                            }
                        )
            except Exception as exc:  # noqa: BLE001 - 叠加失败不回滚主曲线
                indices_error = f"{type(exc).__name__}: {exc}"
                logger.warning("market-regime 指数叠加读取失败 %s: %s", model_id, exc)

        current = series[-1] if series else None
        payload: dict[str, Any] = {
            "model_id": model_id,
            "market": model_market,
            "window": int(window),
            "horizon_days": horizon_days,
            "index_offset": int(index_offset),
            "thresholds": {"bull": bull_thr, "bear": bear_thr},
            "series": series,
            "current": current,
            "indices": indices,
            "index_options": [
                {"code": code, "name": name} for code, name in regime_indices
            ],
        }
        if indices_error:
            payload["indices_error"] = indices_error
        return payload
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ── 推理覆盖与一键补全（追加至 pred.parquet） ──────────────────────────────
# 缺口计算/单日执行/串行编排已收敛到 model_backfill（P3）；
# 旧端点保留，内部改为创建 qm_model_inference_jobs 任务。


@router.get(
    "/{model_id}/retrain-config",
    summary="读取模型的训练配置（模型管理 → 重新训练）",
)
async def get_model_retrain_config(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """把模型目录里的 config.yaml + metadata 折成训练页可带入的配置载荷。

    config.yaml 可能带 ``callback.secret``——helper 已剔除，禁止整包透传。
    """
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id
    )
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    metadata = (
        model.get("metadata_json")
        if isinstance(model.get("metadata_json"), dict)
        else {}
    )
    payload = build_retrain_payload(
        model_id=model_id,
        metadata=metadata,
        storage_path=str(model.get("storage_path") or "").strip() or None,
    )
    # 合并库 provenance：重训页可直接看到每个因子的原始库（不改变本次读取路径，
    # CUSTOM 合并库是冻结快照；跨市场换源需要另开 CN 训练任务）。
    try:
        from backend.shared.database_manager_v2 import get_session
        from backend.shared.factor_provenance import resolve_feature_provenance

        features = [
            str(item).strip()
            for item in (
                metadata.get("features") or metadata.get("requested_features") or []
            )
            if str(item).strip()
        ]
        market = str(payload.get("market") or metadata.get("market") or "CN").upper()
        dataset_id = str(metadata.get("factor_source") or "").strip()
        if features and market != "CN":
            async with get_session(read_only=True) as db:
                mapping = await resolve_feature_provenance(
                    db, features=features, market=market, dataset_id=dataset_id
                )
            counts: dict[str, int] = {}
            for item in mapping.values():
                lib = str(item.get("source_dataset") or "unknown")
                counts[lib] = counts.get(lib, 0) + 1
            payload["feature_sources"] = mapping
            payload["source_library_counts"] = counts
    except Exception as exc:  # noqa: BLE001 - 来源解析失败不阻断重训
        logger.warning("retrain factor provenance failed for %s: %s", model_id, exc)
    return payload


@router.get(
    "/{model_id}/factor-provenance",
    summary="模型入模因子的原始库来源（列级，合并库审计）",
)
async def get_model_factor_provenance(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """把模型入模特征解析回原始因子库（CUSTOM 合并库 provenance）。

    目录命中来自 ``qm_quantdb_factor_field``；多候选按原始库优先级排序，
    ``candidates`` 保留前 5 个供人工复核。
    """
    from backend.shared.database_manager_v2 import get_session
    from backend.shared.factor_provenance import resolve_feature_provenance

    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id
    )
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    metadata = (
        model.get("metadata_json")
        if isinstance(model.get("metadata_json"), dict)
        else {}
    )
    features: list[str] = []
    for key in ("features", "feature_columns", "requested_features"):
        for item in metadata.get(key) or []:
            name = str(item).strip()
            if name and name not in features:
                features.append(name)
    features = features[:2000]
    context = (
        metadata.get("context") if isinstance(metadata.get("context"), dict) else {}
    )
    market = str(metadata.get("market") or context.get("market") or "CN").upper()
    dataset_id = str(metadata.get("factor_source") or "").strip()
    mapping: dict[str, dict[str, Any]] = {}
    # 只有合并库（CUSTOM 快照）需要 provenance；CN 直连单库时同名特征可能
    # 只是副本，反查会把来源误判到别的库。CN 模型直接返回 0 解析。
    if market != "CN":
        async with get_session(read_only=True) as db:
            mapping = await resolve_feature_provenance(
                db, features=features, market=market, dataset_id=dataset_id
            )
    library_counts: dict[str, int] = {}
    for item in mapping.values():
        lib = str(item.get("source_dataset") or "unknown")
        library_counts[lib] = library_counts.get(lib, 0) + 1
    return {
        "model_id": model_id,
        "market": market,
        "dataset_id": dataset_id,
        "total": len(features),
        "resolved": len(mapping),
        "library_counts": library_counts,
        "items": [{"feature": f, **mapping[f]} for f in features if f in mapping],
        "unresolved": [f for f in features if f not in mapping][:50],
    }


@router.get("/{model_id}/inference/coverage", summary="获取推理覆盖（用户态）")
async def get_inference_coverage(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await resolve_backfill_model(tenant_id, user_id, model_id)
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    try:
        coverage = await asyncio.to_thread(compute_coverage, model)
    except Exception as exc:  # noqa: BLE001 - 覆盖读取失败映射 500
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    payload: dict[str, Any] = {
        "model_id": model_id,
        "min_date": coverage.min_date,
        "max_date": coverage.max_date,
        "count": coverage.count,
        "gap_dates": list(coverage.gap_dates),
        "latest_trade_date": coverage.latest_trade_date,
        "is_up_to_date": bool(
            not coverage.gap_dates
            and coverage.reason is None
            and not coverage.estimated
            and not coverage.factor_blocked
        ),
        "factor_source": coverage.factor_source,
        "factor_latest_date": coverage.factor_latest_date,
        "market_latest_date": coverage.market_latest_date,
        "factor_lag_days": coverage.factor_lag_days,
        "factor_stale": coverage.factor_stale,
        "factor_incomplete": coverage.factor_incomplete,
        "factor_missing_features": list(coverage.factor_missing_features)[:50],
    }
    if coverage.factor_blocked:
        payload["factor_stale_message"] = factor_stale_message(coverage)
    if coverage.data_cutoff_date:
        payload["data_cutoff_date"] = coverage.data_cutoff_date
    if coverage.estimated:
        # 非真实推理记录：min/max/count 是 QuantDB 因子可支持范围，
        # 不是该模型已推理的覆盖；estimated=True 供前端区分展示
        payload["estimated"] = True
        payload["source"] = coverage.source
    if coverage.reason:
        payload["reason"] = coverage.reason
    return payload


@router.post("/{model_id}/inference/backfill", summary="一键补全至最新交易日（用户态）")
async def trigger_backfill(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await resolve_backfill_model(tenant_id, user_id, model_id)
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    try:
        coverage = await asyncio.to_thread(compute_coverage, model)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    gaps = list(coverage.gap_dates)
    stale_message = factor_stale_message(coverage)
    if coverage.factor_incomplete or not gaps:
        if coverage.factor_blocked:
            # 不是「已是最新」，也不是模型坏了：因子源停在更早日期，或最新分区
            # 有整列为空（没有原始因子数据）。200 返回，前端按 blocked 展示橙色提示。
            return {
                "task_id": None,
                "status": "blocked",
                "message": stale_message,
                "gap": 0,
                "factor_source": coverage.factor_source,
                "factor_latest_date": coverage.factor_latest_date,
                "market_latest_date": coverage.market_latest_date,
                "factor_lag_days": coverage.factor_lag_days,
                "factor_incomplete": coverage.factor_incomplete,
                "factor_missing_count": len(coverage.factor_missing_features),
            }
        return {
            "task_id": None,
            "status": "completed",
            "message": "已是最新",
            "gap": 0,
        }
    if len(gaps) > MAX_GAP_DAYS_PER_MODEL:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "gap_too_large",
                "message": (
                    f"缺口 {len(gaps)} 天超过上限 {MAX_GAP_DAYS_PER_MODEL} 天，"
                    "请稍后拆分补推"
                ),
            },
        )
    try:
        job = await create_job(
            tenant_id=tenant_id,
            user_id=user_id,
            model_ids=[model_id],
            persistence=model_inference_job_persistence,
            min_models=1,
        )
    except JobValidationError as exc:
        status = 409 if exc.code == "active_job_exists" else 400
        raise HTTPException(
            status_code=status,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    job_id = str(job.get("job_id") or "")
    if str(job.get("status")) == "completed":
        return {"task_id": None, "status": "completed", "message": "已是最新", "gap": 0}
    response = {
        "task_id": job_id,
        "job_id": job_id,
        "status": "running",
        "gap": int(job.get("total_days") or len(gaps)),
        "target_dates": gaps,
    }
    if stale_message:
        response["warning"] = stale_message
    return response


@router.get(
    "/{model_id}/inference/backfill/{task_id}", summary="查询补全任务状态（用户态）"
)
async def get_backfill_status(
    model_id: str,
    task_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    # 轮询侧也自愈：进程重启后任务行永远停在 running，旧面板会一直轮询并
    # 显示「进行中」。读之前先回收心跳超时的任务，让它落 failed 终态。
    await model_inference_job_persistence.reap_stale(
        tenant_id=tenant_id,
        user_id=user_id,
        heartbeat_timeout_seconds=REAP_TIMEOUT_SECONDS,
    )
    job = await model_inference_job_persistence.get_job(
        task_id, tenant_id=tenant_id, user_id=user_id
    )
    job_models = [str(mid) for mid in (job or {}).get("model_ids") or []]
    if job is None or model_id not in job_models:
        raise HTTPException(status_code=404, detail="任务不存在")
    total_days = int(job.get("total_days") or 0)
    completed = int(job.get("completed_days") or 0)
    failed = int(job.get("failed_days") or 0)
    skipped = int(job.get("skipped_days") or 0)
    terminal = str(job.get("status")) in {
        "completed",
        "partial",
        "failed",
        "cancelled",
    }
    progress = (
        100
        if terminal
        else int(round(100 * (completed + failed + skipped) / total_days))
        if total_days
        else 0
    )
    model_results = job.get("model_results") or []
    merged_days = sum(int(item.get("days_merged") or 0) for item in model_results)
    # 旧面板只认识 running/completed/partial/failed；排队与取消中按 running 呈现。
    status = {"queued": "running", "cancelling": "running"}.get(
        str(job.get("status")), str(job.get("status"))
    )
    return {
        "task_id": task_id,
        "model_id": model_id,
        "status": status,
        "progress": progress,
        "gap": total_days,
        "logs": "\n".join(str(line) for line in (job.get("logs") or [])[-200:]),
        "appended": completed,
        "merged_days": merged_days,
        "failed": failed,
        "skipped": skipped,
        "error": job.get("error"),
    }


# ── 模型推理成绩单（滚动一个月：胜率 / 收益 / 准确性 / 权重）──────────────
# 2026-11-18：口径见 backend/services/engine/inference/model_scorecard.py。
# 展示面只读成绩（不重算）；重算走 Celery 任务，避免 API 进程扛全市场读盘。


def _parse_scorecard_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=f"as_of 需要 YYYY-MM-DD：{value}"
        ) from exc


@router.get("/scorecards", summary="模型推理成绩单（滚动一个月）")
async def list_model_scorecards(
    market: Optional[str] = Query(default=None),
    horizon: Optional[int] = Query(default=None, ge=1, le=252),
    as_of: Optional[str] = Query(default=None),
    top_k: int = Query(default=20, ge=1, le=500),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """按模型返回最近一期滚动成绩（胜率/收益/超额/IC/综合分/权重）。

    数据由 ``engine.tasks.model_scorecard_refresh`` 每日盘后写入；本端不触发计算。
    """
    as_of_date = _parse_scorecard_date(as_of)
    where = ["r.top_k = :k"]
    params: dict[str, Any] = {"k": int(top_k)}
    if as_of_date is not None:
        where.append("r.as_of = :d")
        params["d"] = as_of_date
    else:
        where.append(
            "r.as_of = (SELECT MAX(as_of) FROM qm_model_scorecard_rolling WHERE top_k = :k)"
        )
    if market:
        where.append("r.market = :m")
        params["m"] = str(market).upper()
    if horizon:
        where.append("r.horizon_days = :h")
        params["h"] = int(horizon)

    sql = (
        "SELECT r.model_id, r.market, r.horizon_days, r.as_of, r.top_k, r.window_days, "
        "       r.cohorts, r.win_rate, r.avg_return, r.median_return, r.cohort_hit_rate, "
        "       r.excess_return, r.rank_ic, r.ic_ir, r.t_stat, r.score, r.weight, "
        "       COALESCE(m.metadata_json->>'display_name', "
        "                m.metadata_json->>'model_name', r.model_id) AS display_name "
        "FROM qm_model_scorecard_rolling r "
        "LEFT JOIN qm_user_models m ON m.model_id = r.model_id "
        " AND m.tenant_id = :tid AND m.user_id = :uid "
        "WHERE " + " AND ".join(where) + " "
        "ORDER BY r.horizon_days, r.score DESC NULLS LAST"
    )
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    params.update({"tid": tenant_id, "uid": user_id})
    try:
        async with get_session(read_only=True) as session:
            rows = (await session.execute(text(sql), params)).mappings().all()
    except Exception as exc:  # noqa: BLE001 表未建（功能尚未跑过）→ 空结果而非 500
        logger.warning("[Scorecard] 读取失败（可能表未建）：%s", exc)
        rows = []
    data = [
        {
            k: (str(v) if k == "as_of" and v is not None else v)
            for k, v in dict(r).items()
        }
        for r in rows
    ]
    return {
        "success": True,
        "data": data,
        "meta": {"count": len(data), "top_k": int(top_k)},
    }


@router.get("/scorecards/cohorts", summary="模型推理成绩单：逐批次明细")
async def list_model_scorecard_cohorts(
    model_id: str = Query(...),
    limit: int = Query(default=30, ge=1, le=500),
    top_k: int = Query(default=20, ge=1, le=500),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    sql = (
        "SELECT model_id, market, horizon_days, signal_date, entry_date, exit_date, top_k, "
        "       n_signals, n_matured, win_rate, avg_return, median_return, excess_return, "
        "       rank_ic, ic, top_decile_avg, bottom_decile_avg, long_short "
        "FROM qm_model_scorecard_cohorts "
        "WHERE model_id = :m AND top_k = :k "
        "ORDER BY signal_date DESC LIMIT :lim"
    )
    try:
        async with get_session(read_only=True) as session:
            rows = (
                (
                    await session.execute(
                        text(sql), {"m": model_id, "k": int(top_k), "lim": int(limit)}
                    )
                )
                .mappings()
                .all()
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Scorecard] 批次读取失败：%s", exc)
        rows = []
    date_keys = {"signal_date", "entry_date", "exit_date"}
    data = [
        {
            k: (str(v) if k in date_keys and v is not None else v)
            for k, v in dict(r).items()
        }
        for r in rows
    ]
    return {"success": True, "data": data, "meta": {"count": len(data)}}


@router.post("/scorecards/refresh", summary="重算模型成绩单（管理员）")
async def refresh_model_scorecards(
    as_of: Optional[str] = Query(default=None),
    top_k: int = Query(default=20, ge=1, le=500),
    admin_user: dict[str, Any] = Depends(require_admin),
):
    """触发全模型成绩单重算（Celery ``engine.tasks.model_scorecard_refresh``）。"""
    as_of_date = _parse_scorecard_date(as_of)
    try:
        from backend.services.engine.qlib_app.celery_config import celery_app

        task = celery_app.send_task(
            "engine.tasks.model_scorecard_refresh",
            kwargs={
                "as_of": as_of_date.isoformat() if as_of_date else None,
                "top_k": int(top_k),
            },
        )
        return {
            "success": True,
            "task_id": getattr(task, "id", None),
            "as_of": as_of or "today",
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("[Scorecard] 触发重算失败")
        raise HTTPException(status_code=503, detail=f"重算任务派发失败：{exc}") from exc


def _signal_eval_params(model: dict[str, Any]) -> tuple[str, int, str]:
    """模型记录 → (market, horizon, execution_price)；老模型缺字段时兜底。"""
    meta = model.get("metadata_json")
    if not isinstance(meta, dict):
        meta = {}
    context = meta.get("context") if isinstance(meta.get("context"), dict) else {}
    market = str(meta.get("market") or context.get("market") or "CN").upper()
    try:
        horizon = int(meta.get("target_horizon_days") or 5)
    except (TypeError, ValueError):
        horizon = 5
    from backend.services.api import model_signal_eval_service

    execution_price = model_signal_eval_service.resolve_execution_price(
        meta, str(model.get("storage_path") or "")
    )
    return market, horizon, execution_price


async def _require_signal_admission(
    model_id: str, model: dict[str, Any], *, force: bool, action: str
) -> dict | None:
    """标准化评估闸门：red/unknown 必须显式 force；yellow 放行但把 reasons 带回前端。"""
    from backend.services.api import model_signal_eval_service

    market, horizon, execution_price = _signal_eval_params(model)
    if market != "CN":
        return None
    admission = await asyncio.to_thread(
        model_signal_eval_service.admission_status,
        model_id,
        str(model.get("storage_path") or ""),
        market=market,
        horizon=horizon,
        execution_price=execution_price,
    )
    if admission.get("grade") in ("red", "unknown") and not force:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "model_signal_eval_gate",
                "action": action,
                "grade": admission.get("grade"),
                "reasons": admission.get("reasons") or [],
                "window_end": admission.get("window_end"),
                "message": "该模型未通过标准化评估，需显式确认风险后才能上线",
            },
        )
    return admission


@router.get("/{model_id}/signal-eval", summary="测试集实盘力（滚动3个月）")
async def get_model_signal_eval(
    model_id: str,
    window_days: int = 63,
    exclude_blacklist: bool = Query(
        False, description="TopN 选股剔除交易黑名单（跳过并顺延补足，实盘口径）"
    ),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """只统计推理过的 test 切分；窗口随推理与行情自动前移。"""
    from backend.services.api import model_signal_eval_service

    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id
    )
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    market, horizon, execution_price = _signal_eval_params(model)
    days = max(20, min(int(window_days), 120))
    return await asyncio.to_thread(
        model_signal_eval_service.get_state,
        model_id,
        str(model.get("storage_path") or ""),
        market=market,
        horizon=horizon,
        execution_price=execution_price,
        window_days=days,
        exclude_blacklist=bool(exclude_blacklist),
    )


@router.post("/{model_id}/signal-eval/refresh", summary="刷新测试集实盘力（后台）")
async def refresh_model_signal_eval(
    model_id: str,
    window_days: int = 63,
    exclude_blacklist: bool = Query(
        False, description="TopN 选股剔除交易黑名单（跳过并顺延补足，实盘口径）"
    ),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    from backend.services.api import model_signal_eval_service

    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id
    )
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    market, horizon, execution_price = _signal_eval_params(model)
    days = max(20, min(int(window_days), 120))
    return await asyncio.to_thread(
        model_signal_eval_service.start_refresh,
        model_id,
        str(model.get("storage_path") or ""),
        market=market,
        horizon=horizon,
        execution_price=execution_price,
        window_days=days,
        exclude_blacklist=bool(exclude_blacklist),
    )


@router.get("/{model_id}", summary="获取单个用户模型（用户态）")
async def get_user_model(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id
    )
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    return model


@router.get("/{model_id}/shap-summary", summary="获取模型 SHAP 因子贡献列表（用户态）")
async def get_model_shap_summary(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    model = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id
    )
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")

    metadata = (
        model.get("metadata_json")
        if isinstance(model.get("metadata_json"), dict)
        else {}
    )
    shap_meta = metadata.get("shap") if isinstance(metadata.get("shap"), dict) else {}
    storage_path = str(model.get("storage_path") or "").strip()
    if not storage_path:
        raise HTTPException(status_code=404, detail="模型目录不存在")
    model_dir = Path(storage_path)
    if not model_dir.exists() or not model_dir.is_dir():
        raise HTTPException(status_code=404, detail="模型目录不存在")

    shap_file_hint = str(shap_meta.get("file") or "").strip()
    shap_file_name = Path(shap_file_hint).name if shap_file_hint else "shap_summary.csv"
    shap_file = model_dir / shap_file_name
    if not shap_file.is_file():
        fallback = model_dir / "shap_summary.csv"
        if fallback.is_file():
            shap_file = fallback
            shap_file_name = fallback.name

    file_exists = shap_file.is_file()
    items: list[dict[str, Any]] = []
    parse_error = ""
    if file_exists:
        try:
            items = read_shap_summary_rows(shap_file)
        except Exception as exc:
            logger.warning(
                "failed to parse shap summary: model_id=%s err=%s", model_id, exc
            )
            parse_error = str(exc)
            items = []

    status = str(shap_meta.get("status") or "").strip().lower()
    if not status:
        status = "completed" if file_exists and not parse_error else "missing"
    elif parse_error:
        status = "failed"

    rows_requested = to_int_or(shap_meta.get("rows_requested"), 0)
    rows_used = to_int_or(shap_meta.get("rows_used"), len(items))
    error_text = str(shap_meta.get("error") or "").strip()
    if parse_error:
        error_text = parse_error
    if not file_exists and not error_text and status not in {"disabled", "skipped"}:
        error_text = "shap_summary_not_found"

    return {
        "model_id": model_id,
        "status": status,
        "split": str(shap_meta.get("split") or "").strip(),
        "rows_requested": rows_requested,
        "rows_used": rows_used,
        "file": shap_file_name if file_exists else "",
        "file_exists": file_exists,
        "error": error_text,
        "total": len(items),
        "items": items,
    }


@router.post("/{model_id}/archive", summary="归档用户模型（用户态）")
async def archive_user_model(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    try:
        model = await model_registry_service.archive_model(
            tenant_id=tenant_id, user_id=user_id, model_id=model_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return model


@router.post("/{model_id}/restore", summary="恢复已归档的用户模型（用户态）")
async def restore_user_model(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """归档 → 恢复使用（ready/candidate）；产物已清退/缺失则明确拒绝。"""
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    try:
        model = await model_registry_service.restore_model(
            tenant_id=tenant_id, user_id=user_id, model_id=model_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return model


@router.post("/{model_id}/activate", summary="手动激活候选模型（用户态）")
async def activate_user_model(
    model_id: str,
    force: bool = False,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """手动激活 candidate 模型 → ready（软门禁触发的模型走此入口）。

    激活前校验标准化评估：red/unknown 需 ``force=true`` 显式确认风险。
    """
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    existing = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Model not found")
    admission = await _require_signal_admission(
        model_id, existing, force=force, action="activate"
    )
    try:
        model = await model_registry_service.activate_model(
            tenant_id=tenant_id, user_id=user_id, model_id=model_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if admission is not None and isinstance(model, dict):
        return {**model, "admission": admission}
    return model


@router.patch("/{model_id}/display-name", summary="重命名用户模型展示名（用户态）")
async def rename_user_model(
    model_id: str,
    body: RenameModelRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """只改展示名（display_name/model_name 双写 DB 与磁盘），model_id 不动。"""
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")
    try:
        model = await model_registry_service.update_display_name(
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=model_id,
            display_name=body.display_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if model is None:
        raise HTTPException(status_code=404, detail="模型不存在或不属于当前用户")
    return model


@router.get("/{model_id}/quality", summary="获取模型生产滚动 IC 监控（用户态）")
async def get_model_quality(
    model_id: str,
    window: int = 60,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """模型生产质量监控：滚动 IC 序列 + 漂移判定。"""
    from backend.shared.database_manager_v2 import get_session
    from sqlalchemy import text as _text

    _ = current_user
    async with get_session(read_only=True) as session:
        rows = (
            (
                await session.execute(
                    _text(
                        """
                    SELECT trade_date, signals_count, coverage, ic, rank_ic, horizon_days
                    FROM qm_model_inference_quality
                    WHERE model_id = :model_id
                    ORDER BY trade_date DESC
                    LIMIT :window
                    """
                    ),
                    {"model_id": model_id, "window": int(window)},
                )
            )
            .mappings()
            .all()
        )

    items = [dict(r) for r in rows]
    for it in items:
        it["trade_date"] = str(it["trade_date"])[:10]
        for k in ("coverage", "ic", "rank_ic"):
            if it.get(k) is not None:
                try:
                    it[k] = float(it[k])
                except (TypeError, ValueError):
                    pass
    items.sort(key=lambda x: x["trade_date"])

    # 漂移判定
    drift_status = "healthy"
    drift_reasons: list[str] = []
    rank_ics = [it["rank_ic"] for it in items if it.get("rank_ic") is not None]
    recent = rank_ics[-20:] if len(rank_ics) >= 20 else rank_ics
    if recent:
        recent_mean = float(sum(recent) / len(recent))
        if recent_mean < 0:
            drift_status = "degraded"
            drift_reasons.append(
                f"近{len(recent)}日 Rank IC 均值 {recent_mean:.4f} < 0，信号可能失效"
            )
        elif len(rank_ics) >= 30:
            hist_mean = float(sum(rank_ics) / len(rank_ics))
            if hist_mean > 0 and recent_mean < hist_mean * 0.5:
                drift_status = "drifted"
                drift_reasons.append(
                    f"近{len(recent)}日 Rank IC {recent_mean:.4f} 较历史均值 {hist_mean:.4f} 衰减超50%"
                )
    coverages = [it["coverage"] for it in items if it.get("coverage") is not None]
    if coverages and min(coverages[-10:]) < 0.6:
        drift_status = "data_issue"
        drift_reasons.append("近10日覆盖率低于 60%，疑似数据问题")

    # 30 日滚动 ICIR
    rank_icir_30d = None
    if len(rank_ics) >= 5:
        import statistics

        s = rank_ics[-30:] if len(rank_ics) >= 30 else rank_ics
        mean_s = sum(s) / len(s)
        std_s = statistics.pstdev(s)
        rank_icir_30d = mean_s / std_s if std_s > 0 else None

    return {
        "model_id": model_id,
        "items": items,
        "summary": {
            "days": len(items),
            "rank_ic_mean": float(sum(rank_ics) / len(rank_ics)) if rank_ics else None,
            "rank_icir_30d": rank_icir_30d,
            "drift_status": drift_status,
            "drift_reasons": drift_reasons,
            "coverage_mean": float(sum(coverages) / len(coverages))
            if coverages
            else None,
        },
    }


@router.post("/compare", summary="A/B 模型对比（用户态）")
async def compare_models(
    payload: dict[str, Any],
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """对比两个模型：训练指标表 + 生产 IC 序列 + 特征重叠度。"""
    from backend.shared.database_manager_v2 import get_session
    from sqlalchemy import text as _text

    model_ids = payload.get("model_ids") or []
    if not isinstance(model_ids, list) or len(model_ids) != 2:
        raise HTTPException(status_code=422, detail="需要恰好两个 model_id")
    model_a, model_b = str(model_ids[0]), str(model_ids[1])
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "")

    meta_a = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_a
    )
    meta_b = await model_registry_service.get_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_b
    )
    if not meta_a or not meta_b:
        raise HTTPException(status_code=404, detail="对比模型不存在")

    # P0-1 修复：取值统一走 model_eval_contract（注册表返回的真实键是
    # metadata_json/metrics_json；旧实现读 m["metadata"] → 对比指标恒空）
    from backend.shared.model_eval_contract import (
        artifact_independence,
        compare_metrics_of,
        features_of,
        file_md5,
        resolve_oos_metrics,
        resolve_pred_path,
    )

    feats_a, feats_b = features_of(meta_a), features_of(meta_b)
    common = feats_a & feats_b
    only_a = feats_a - feats_b
    only_b = feats_b - feats_a

    # 生产 IC 序列（按模型分别查询）
    async def _quality_series(mid: str) -> list[dict]:
        async with get_session(read_only=True) as session:
            rows = (
                (
                    await session.execute(
                        _text(
                            """
                        SELECT trade_date, rank_ic, coverage
                        FROM qm_model_inference_quality
                        WHERE model_id = :mid
                        ORDER BY trade_date
                        """
                        ),
                        {"mid": mid},
                    )
                )
                .mappings()
                .all()
            )
        return [
            {
                "trade_date": str(r["trade_date"])[:10],
                "rank_ic": float(r["rank_ic"]) if r["rank_ic"] is not None else None,
                "coverage": float(r["coverage"]) if r["coverage"] is not None else None,
            }
            for r in rows
        ]

    quality_a = await _quality_series(model_a)
    quality_b = await _quality_series(model_b)

    # P0-4：样本外口径 + 产物独立性预检（md5 流式读取放线程池避免阻塞事件循环）
    def _raw_metrics(m: dict) -> dict:
        mj = m.get("metrics_json")
        if isinstance(mj, dict) and mj:
            return mj
        meta = m.get("metadata_json")
        if isinstance(meta, dict) and isinstance(meta.get("metrics"), dict):
            return meta["metrics"]
        return {}

    def _pred_md5(m: dict) -> str | None:
        return file_md5(resolve_pred_path(m))

    md5_a = await asyncio.to_thread(_pred_md5, meta_a)
    md5_b = await asyncio.to_thread(_pred_md5, meta_b)
    independence = artifact_independence(
        {"model_id": model_a, "metrics": _raw_metrics(meta_a), "pred_md5": md5_a},
        {"model_id": model_b, "metrics": _raw_metrics(meta_b), "pred_md5": md5_b},
    )

    return {
        "model_a": {
            "model_id": model_a,
            "metrics": compare_metrics_of(meta_a),
            "oos": resolve_oos_metrics(
                meta_a.get("metadata_json"), meta_a.get("metrics_json")
            ),
        },
        "model_b": {
            "model_id": model_b,
            "metrics": compare_metrics_of(meta_b),
            "oos": resolve_oos_metrics(
                meta_b.get("metadata_json"), meta_b.get("metrics_json")
            ),
        },
        "artifact_independence": independence,
        "feature_overlap": {
            "common_count": len(common),
            "common": sorted(common)[:200],
            "only_a_count": len(only_a),
            "only_a": sorted(only_a)[:100],
            "only_b_count": len(only_b),
            "only_b": sorted(only_b)[:100],
        },
        "quality_a": quality_a,
        "quality_b": quality_b,
    }


def _build_precheck_items(
    *,
    resolved_model_id: str,
    model_dir: Path,
    model_file: str,
    runner: InferenceScriptRunner,
    data_trade_date: str,
    prediction_trade_date: str,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    model_exists = model_dir.exists() and model_dir.is_dir()
    items.append(
        {
            "key": "model_dir",
            "label": "模型目录存在",
            "passed": model_exists,
            "severity": "hard",
            "detail": str(model_dir),
        }
    )

    model_file_path = model_dir / model_file if model_file else None
    model_file_exists = bool(model_file_path and model_file_path.is_file())
    if not model_file_exists:
        for ext in ("bin", "txt", "pkl", "pth", "onnx", "pt", "lgb"):
            candidate = model_dir / f"model.{ext}"
            if candidate.is_file():
                model_file_exists = True
                model_file_path = candidate
                break
    items.append(
        {
            "key": "model_file",
            "label": "模型文件存在",
            "passed": model_file_exists,
            "severity": "hard",
            "detail": str(model_file_path)
            if model_file_path
            else f"{model_dir}/{model_file}",
        }
    )

    metadata_path = model_dir / "metadata.json"
    items.append(
        {
            "key": "metadata",
            "label": "模型元数据存在",
            "passed": metadata_path.is_file(),
            "severity": "hard",
            "detail": str(metadata_path),
        }
    )

    data_dir = Path(runner.primary_data_dir)
    items.append(
        {
            "key": "data_dir",
            "label": "推理数据目录存在",
            "passed": data_dir.exists() and data_dir.is_dir(),
            "severity": "hard",
            "detail": str(data_dir),
        }
    )

    script_path = model_dir / runner.primary_script_name
    # parquet 模型：脚本缺失时自动注入模板，无需阻断
    script_exists = runner.check_script_exists()
    if not script_exists:
        primary_meta = runner._read_primary_metadata()
        if str(primary_meta.get("data_source") or "").lower() in {
            "parquet",
            "quantdb_factors",
        }:
            if runner._try_deploy_parquet_template(script_path):
                script_exists = True
    items.append(
        {
            "key": "inference_script",
            "label": "推理脚本存在",
            "passed": script_exists,
            "severity": "hard",
            "detail": str(script_path),
        }
    )

    # 就绪检查按数据源分派；分派表由 runner 单点维护，运维体检脚本共用同一份
    readiness_label, readiness = runner.query_readiness(trade_date=data_trade_date)

    market_data_item: dict[str, Any] = {
        "key": "market_data_ready",
        "label": readiness_label,
        "passed": bool(readiness.get("ready")),
        "severity": "hard",
        "detail": str(readiness.get("detail") or ""),
    }
    if readiness.get("latest_available_date"):
        market_data_item["latest_available_date"] = readiness["latest_available_date"]
    if readiness.get("reason"):
        market_data_item["reason"] = readiness["reason"]
    items.append(market_data_item)

    # 因子库列名漂移：不阻断，但必须可见。放行是因为「模型要用的列都在」，
    # 而不是因为漂移无所谓——列名不变而取值口径变了的漂移，这道门抓不到，
    # 所以更不能让用户以为「没报警 = 数据没变」。
    drift = readiness.get("schema_drift")
    if isinstance(drift, dict):
        items.append(
            {
                "key": "factor_schema_drift",
                "label": "因子库列名漂移",
                "passed": False,
                "severity": "soft",
                "detail": (
                    f"模型记录 {drift.get('recorded')}… ≠ 当前 {drift.get('current')}…"
                    f"（当前 {drift.get('columns')} 列）。模型需要的列都在，可正常推理；"
                    "若近期改过因子定义，请重训以确认口径一致。"
                ),
            }
        )

    # 已知空列（物化契约登记的断供/结构性空列）：放行但必须可见——
    # 「按 0 填充」意味着这些特征本次推理不贡献信息，不是「数据没变」。
    known_empty = readiness.get("known_empty_columns")
    if isinstance(known_empty, list) and known_empty:
        items.append(
            {
                "key": "known_empty_columns",
                "label": "已知空列（按 0 填充）",
                "passed": False,
                "severity": "soft",
                "detail": (
                    "、".join(known_empty[:8])
                    + "：物化契约登记的上游断供/结构性空列，推理按 0 填充，不阻断。"
                ),
            }
        )

    items.append(
        {
            "key": "prediction_trade_date",
            "label": "预测生效交易日",
            "passed": True,
            "severity": "soft",
            "detail": prediction_trade_date,
        }
    )
    items.append(
        {
            "key": "model_id",
            "label": "当前模型",
            "passed": True,
            "severity": "soft",
            "detail": resolved_model_id,
        }
    )
    return items


#: 预检日期回退的最大级数。融合模型各成员库的停更日期不同（2026-12-03 实测：
#: 12-03 → 12-01 → 11-30 要退两级），单次回退会被下一个成员继续挡住。
_MAX_PRECHECK_FALLBACKS = 5


def _build_precheck_with_fallback(
    *,
    resolved_model_id: str,
    model_dir: Path,
    model_file: str,
    runner: InferenceScriptRunner,
    model_market: str,
    data_trade_date: str,
    prediction_trade_date: str,
) -> tuple[str, str, list[dict[str, Any]], bool]:
    """构建预检项，并按 ``latest_available_date`` **多级**回退数据日。

    返回 ``(data_trade_date, prediction_trade_date, items, fell_back)``。
    日期只会往回退，上限 :data:`_MAX_PRECHECK_FALLBACKS`，防探针给出循环日期。
    预检通过后即停止；非日期类硬失败（缺列/脚本缺失）不回退，原样返回。
    """
    fell_back = False
    seen: set[str] = set()
    for _ in range(_MAX_PRECHECK_FALLBACKS):
        items = _build_precheck_items(
            resolved_model_id=resolved_model_id,
            model_dir=model_dir,
            model_file=model_file,
            runner=runner,
            data_trade_date=data_trade_date,
            prediction_trade_date=prediction_trade_date,
        )
        if _precheck_passed(items):
            return data_trade_date, prediction_trade_date, items, fell_back
        latest = ""
        for item in items:
            if item.get("key") == "market_data_ready" and not item.get("passed"):
                latest = str(item.get("latest_available_date") or "")
                break
        if not latest or latest == data_trade_date or latest in seen:
            return data_trade_date, prediction_trade_date, items, fell_back
        seen.add(data_trade_date)
        data_trade_date = latest
        prediction_trade_date = runner._resolve_prediction_trade_date(
            data_trade_date, market=model_market
        )
        fell_back = True
    items = _build_precheck_items(
        resolved_model_id=resolved_model_id,
        model_dir=model_dir,
        model_file=model_file,
        runner=runner,
        data_trade_date=data_trade_date,
        prediction_trade_date=prediction_trade_date,
    )
    return data_trade_date, prediction_trade_date, items, fell_back


def _precheck_passed(items: list[dict[str, Any]]) -> bool:
    return all(
        bool(item.get("passed")) for item in items if item.get("severity") != "soft"
    )


def _precheck_failure_message(items: list[dict[str, Any]]) -> str:
    """把硬失败项压成一句可读原因（前端/推理历史直接显示）。

    2026-11-28：用户看到「推理前置检查未通过」会以为模型坏了；因子库没物化
    与模型文件缺失是两类事，必须把具体项（如「因子源 fused189 最新只到
    2026-11-23」）抬到 error_message，而不是只留一句通用失败。
    """
    details = [
        f"{item.get('label') or item.get('key') or '检查项'}: "
        f"{item.get('detail') or '未通过'}"
        for item in items
        if item.get("severity") != "soft" and not item.get("passed")
    ]
    return "；".join(details)[:1000] or "推理前置检查未通过"


@router.get("/inference/precheck", summary="推理前置检查（用户态）")
async def precheck_inference(
    model_id: str = Query(..., description="模型ID"),
    inference_date: date | None = Query(None, description="推理基准日期 YYYY-MM-DD"),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    requested_model_id, resolved = await _resolve_requested_model(
        current_user, model_id
    )
    model_dir = Path(resolved.storage_path)
    model_calendar = _get_model_calendar(model_dir)
    # 生效日推算必须带市场：不传时默认按 A 股（XSHG）日历算 T+1，
    # 美股会因节假日错位（precheck 展示口径；真正落库那次自带 market）
    model_market = _get_model_market(model_dir)
    requested_inference_date = (
        inference_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    )
    (
        resolved_data_trade_date,
        calendar_adjusted,
    ) = await _resolve_inference_trade_date_with_calendar(
        current_user=current_user,
        requested_date=requested_inference_date,
        market=model_calendar,
    )
    data_trade_date = resolved_data_trade_date.isoformat()
    runner = InferenceScriptRunner(
        primary_model_dir=str(model_dir),
        primary_data_dir=_get_model_data_dir(model_dir),
        primary_model_id=resolved.effective_model_id,
    )
    prediction_trade_date = runner._resolve_prediction_trade_date(
        data_trade_date, market=model_market
    )
    # 数据回退：指定日期无数据时按 latest_available_date 多级回退
    # （融合成员库停更日期不同，单次回退会被下一个成员继续挡住）。
    (
        data_trade_date,
        prediction_trade_date,
        items,
        data_fallback,
    ) = _build_precheck_with_fallback(
        resolved_model_id=requested_model_id,
        model_dir=model_dir,
        model_file=str(resolved.model_file or ""),
        runner=runner,
        model_market=model_market,
        data_trade_date=data_trade_date,
        prediction_trade_date=prediction_trade_date,
    )

    items.insert(
        0,
        {
            "key": "calendar_trade_date",
            "label": "交易日历校验",
            "passed": True,
            "severity": "soft",
            "detail": (
                f"输入 {requested_inference_date.isoformat()} 非交易日，已回退到 {data_trade_date}"
                if calendar_adjusted
                else f"{data_trade_date} 为交易日"
            ),
        },
    )
    if data_fallback:
        items.insert(
            1,
            {
                "key": "data_fallback",
                "label": "数据日期回退",
                "passed": True,
                "severity": "soft",
                "detail": f"请求日期 {requested_inference_date.isoformat()} 无数据，已回退到最新可用 {data_trade_date}",
            },
        )
    return {
        "passed": _precheck_passed(items),
        "checked_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
        "model_id": requested_model_id,
        "effective_model_id": resolved.effective_model_id,
        "model_source": resolved.model_source,
        "storage_path": resolved.storage_path,
        "model_file": resolved.model_file,
        "requested_inference_date": requested_inference_date.isoformat(),
        "calendar_adjusted": calendar_adjusted,
        "data_trade_date": data_trade_date,
        "prediction_trade_date": prediction_trade_date,
        "items": items,
    }


def _build_inference_request_payload(
    requested_model_id: str,
    data_trade_date: str,
    precheck: dict[str, Any],
    batch_id: str | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model_id": requested_model_id,
        "inference_date": data_trade_date,
        "precheck": precheck,
    }
    if batch_id:
        payload["batch_id"] = batch_id
    return payload


async def _execute_single_day_inference(
    *,
    requested_model_id: str,
    resolved: Any,
    model_dir: Path,
    requested_date: date,
    tenant_id: str,
    user_id: str,
    batch_id: str | None = None,
    symbols: list[str] | None = None,
    persist: bool = True,
    pool_id: str | None = None,
) -> dict[str, Any]:
    """单日推理执行体：预检 → 数据回退 → 执行 → 落库 → 返回 run payload。

    由 POST /inference/run（单日）与批量推理编排器共用。batch_id 仅写入
    request_json 供追溯，不改变执行逻辑。

    persist=False 时跳过全部落库（run 记录/信号表/Redis 标记/pred 回写），
    仅返回内存结果；成功时 payload 附带 signals 供调用方直接使用。
    个股独立轻路线用此模式，结果只在前端缓存。
    """
    model_calendar = _get_model_calendar(model_dir)
    # 生效日推算必须带市场：不传时默认按 A 股（XSHG）日历算 T+1，
    # 美股会因节假日错位（precheck 展示口径；真正落库那次自带 market）
    model_market = _get_model_market(model_dir)
    requested_inference_date = requested_date
    resolved_data_trade_date, calendar_adjusted = await _resolve_trade_date_for_owner(
        tenant_id=tenant_id,
        user_id=user_id,
        requested_date=requested_inference_date,
        market=model_calendar,
    )
    data_trade_date = resolved_data_trade_date.isoformat()
    runner = InferenceScriptRunner(
        primary_model_dir=str(model_dir),
        primary_data_dir=_get_model_data_dir(model_dir),
        primary_model_id=resolved.effective_model_id,
    )
    prediction_trade_date = runner._resolve_prediction_trade_date(
        data_trade_date, market=model_market
    )
    # 数据回退与 precheck 路由共用同一份多级回退实现。
    (
        data_trade_date,
        prediction_trade_date,
        precheck_items,
        _data_fallback,
    ) = _build_precheck_with_fallback(
        resolved_model_id=requested_model_id,
        model_dir=model_dir,
        model_file=str(resolved.model_file or ""),
        runner=runner,
        model_market=model_market,
        data_trade_date=data_trade_date,
        prediction_trade_date=prediction_trade_date,
    )

    precheck_items.insert(
        0,
        {
            "key": "calendar_trade_date",
            "label": "交易日历校验",
            "passed": True,
            "severity": "soft",
            "detail": (
                f"输入 {requested_inference_date.isoformat()} 非交易日，已回退到 {data_trade_date}"
                if calendar_adjusted
                else f"{data_trade_date} 为交易日"
            ),
        },
    )
    precheck = {
        "passed": _precheck_passed(precheck_items),
        "checked_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
        "model_id": requested_model_id,
        "effective_model_id": resolved.effective_model_id,
        "model_source": resolved.model_source,
        "storage_path": resolved.storage_path,
        "model_file": resolved.model_file,
        "requested_inference_date": requested_inference_date.isoformat(),
        "calendar_adjusted": calendar_adjusted,
        "data_trade_date": data_trade_date,
        "prediction_trade_date": prediction_trade_date,
        "items": precheck_items,
    }

    run_created_at = datetime.now(ZoneInfo("Asia/Shanghai"))
    provisional_run_id = f"ui_{data_trade_date.replace('-', '')}_{uuid.uuid4().hex[:8]}"
    if not precheck["passed"]:
        precheck_error = _precheck_failure_message(precheck_items)
        failure_payload = {
            "success": False,
            "run_id": provisional_run_id,
            "status": "failed",
            "model_id": requested_model_id,
            "effective_model_id": resolved.effective_model_id,
            "active_model_id": resolved.effective_model_id,
            "model_source": resolved.model_source,
            "active_data_source": _get_model_data_dir(model_dir),
            "requested_inference_date": requested_inference_date.isoformat(),
            "calendar_adjusted": calendar_adjusted,
            "data_trade_date": data_trade_date,
            "prediction_trade_date": prediction_trade_date,
            "signals_count": 0,
            "duration_ms": 0,
            "fallback_used": False,
            "fallback_reason": "precheck_failed",
            "failure_stage": "precheck",
            "error_message": precheck_error,
            "stdout": "",
            "stderr": "",
            "precheck": precheck,
        }
        if persist:
            await model_inference_persistence.create_run(
                run_id=provisional_run_id,
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=requested_model_id,
                data_trade_date=date.fromisoformat(data_trade_date),
                prediction_trade_date=date.fromisoformat(prediction_trade_date),
                status="failed",
                request_payload=_build_inference_request_payload(
                    requested_model_id, data_trade_date, precheck, batch_id
                ),
                created_at=run_created_at,
            )
            await model_inference_persistence.update_run(
                run_id=provisional_run_id,
                status="failed",
                updated_at=run_created_at,
                signals_count=0,
                duration_ms=0,
                fallback_used=False,
                fallback_reason="precheck_failed",
                failure_stage="precheck",
                error_message=precheck_error,
                stdout="",
                stderr="",
                active_model_id=resolved.effective_model_id,
                effective_model_id=resolved.effective_model_id,
                model_source=resolved.model_source,
                active_data_source=_get_model_data_dir(model_dir),
                result_payload=failure_payload,
            )
            await model_inference_persistence.record_run_to_settings(
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=requested_model_id,
                run_payload=failure_payload,
            )
        return failure_payload

    import asyncio
    import time

    inference_started_at = datetime.now(ZoneInfo("Asia/Shanghai"))
    start_ts = time.perf_counter()
    try:
        router_service = InferenceRouterService()
        result = await asyncio.to_thread(
            lambda: router_service.run_daily_inference_script(
                date=data_trade_date,
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=requested_model_id,
                resolved_model=resolved.to_dict(),
                symbols=symbols,
                persist=persist,
                pool_id=pool_id,
            )
        )
    except Exception as exc:
        duration_ms = int((time.perf_counter() - start_ts) * 1000)
        failure_payload = {
            "success": False,
            "run_id": provisional_run_id,
            "status": "failed",
            "model_id": requested_model_id,
            "effective_model_id": resolved.effective_model_id,
            "active_model_id": resolved.effective_model_id,
            "model_source": resolved.model_source,
            "active_data_source": _get_model_data_dir(model_dir),
            "requested_inference_date": requested_inference_date.isoformat(),
            "calendar_adjusted": calendar_adjusted,
            "data_trade_date": data_trade_date,
            "prediction_trade_date": prediction_trade_date,
            "signals_count": 0,
            "duration_ms": duration_ms,
            "fallback_used": False,
            "fallback_reason": "",
            "failure_stage": "execute",
            "error_message": str(exc),
            "stdout": "",
            "stderr": "",
            "precheck": precheck,
        }
        if persist:
            await model_inference_persistence.create_run(
                run_id=provisional_run_id,
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=requested_model_id,
                data_trade_date=date.fromisoformat(data_trade_date),
                prediction_trade_date=date.fromisoformat(prediction_trade_date),
                status="failed",
                request_payload=_build_inference_request_payload(
                    requested_model_id, data_trade_date, precheck, batch_id
                ),
                created_at=inference_started_at,
            )
            await model_inference_persistence.update_run(
                run_id=provisional_run_id,
                status="failed",
                updated_at=datetime.now(ZoneInfo("Asia/Shanghai")),
                signals_count=0,
                duration_ms=duration_ms,
                fallback_used=False,
                fallback_reason="",
                failure_stage="execute",
                error_message=str(exc),
                stdout="",
                stderr="",
                active_model_id=resolved.effective_model_id,
                effective_model_id=resolved.effective_model_id,
                model_source=resolved.model_source,
                active_data_source=_get_model_data_dir(model_dir),
                result_payload=failure_payload,
            )
            await model_inference_persistence.record_run_to_settings(
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=requested_model_id,
                run_payload=failure_payload,
            )
        return failure_payload

    run_id = str(result.run_id or provisional_run_id)
    duration_ms = int((time.perf_counter() - start_ts) * 1000)
    stdout = (result.stdout or "")[-4000:]
    stderr = (result.stderr or "")[-4000:]
    result_model_source = str(
        getattr(result, "model_source", "") or resolved.model_source
    )
    result_effective_model_id = str(
        getattr(result, "effective_model_id", "") or resolved.effective_model_id
    )
    success_payload = {
        "success": bool(result.success),
        "run_id": run_id,
        "status": "completed" if result.success else "failed",
        "model_id": requested_model_id,
        "effective_model_id": resolved.effective_model_id,
        "active_model_id": result.active_model_id or resolved.effective_model_id,
        "model_source": result_model_source,
        "active_data_source": result.active_data_source
        or _get_model_data_dir(model_dir),
        "requested_inference_date": requested_inference_date.isoformat(),
        "calendar_adjusted": calendar_adjusted,
        "data_trade_date": data_trade_date,
        "prediction_trade_date": prediction_trade_date,
        "signals_count": int(result.signals_count or 0),
        "duration_ms": duration_ms,
        "fallback_used": bool(result.fallback_used),
        "fallback_reason": result.fallback_reason or "",
        "execution_mode": result.execution_mode or "",
        "model_switch_used": bool(result.model_switch_used),
        "model_switch_reason": result.model_switch_reason or "",
        "failure_stage": result.failure_stage or "",
        "error_message": result.error or "",
        "stdout": stdout,
        "stderr": stderr,
        "precheck": precheck,
    }
    # persist=False 时把内存信号附在 payload 供调用方直接使用（不落库，
    # 调用方自行从 signals 取分，不再读信号表）。
    if not persist:
        try:
            success_payload["signals"] = list(getattr(result, "signals", None) or [])
        except Exception:
            success_payload["signals"] = []

    if persist:
        await model_inference_persistence.create_run(
            run_id=run_id,
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=requested_model_id,
            data_trade_date=date.fromisoformat(data_trade_date),
            prediction_trade_date=date.fromisoformat(prediction_trade_date),
            status="completed" if result.success else "failed",
            request_payload=_build_inference_request_payload(
                requested_model_id, data_trade_date, precheck, batch_id
            ),
            created_at=inference_started_at,
        )
        await model_inference_persistence.update_run(
            run_id=run_id,
            status="completed" if result.success else "failed",
            updated_at=datetime.now(ZoneInfo("Asia/Shanghai")),
            signals_count=int(result.signals_count or 0),
            duration_ms=duration_ms,
            fallback_used=bool(result.fallback_used),
            fallback_reason=result.fallback_reason or "",
            failure_stage=result.failure_stage or "",
            error_message=result.error or None,
            stdout=stdout,
            stderr=stderr,
            active_model_id=result.active_model_id or resolved.effective_model_id,
            effective_model_id=result_effective_model_id,
            model_source=result_model_source,
            active_data_source=result.active_data_source
            or _get_model_data_dir(model_dir),
            result_payload=success_payload,
        )
        await model_inference_persistence.record_run_to_settings(
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=requested_model_id,
            run_payload=success_payload,
        )
    return success_payload


@router.post("/inference/run", summary="执行模型推理（用户态）")
async def run_model_inference(
    payload: InferenceRunRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    requested_model_id, resolved = await _resolve_requested_model(
        current_user, payload.model_id
    )
    return await _execute_single_day_inference(
        requested_model_id=requested_model_id,
        resolved=resolved,
        model_dir=Path(resolved.storage_path),
        requested_date=payload.inference_date,
        tenant_id=tenant_id,
        user_id=user_id,
        pool_id=getattr(payload, "pool_id", None),
    )


def _get_model_horizon_days(model_dir: Path, default: int = 10) -> int:
    """读模型 metadata.json 的 target_horizon_days（持有期 H）。"""
    meta_file = model_dir / "metadata.json"
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            raw = meta.get("target_horizon_days") or meta.get("horizon_days")
            if raw:
                return max(1, int(raw))
        except Exception:
            pass
    return default


@router.post("/inference/batch", status_code=202, summary="提交批量推理（用户态）")
async def submit_batch_inference(
    payload: BatchInferenceRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """提交后立即返回 batch_id，逐日推理在后台执行，通过 GET 轮询进度。

    mode=lookback：锚定日回溯 N 个交易日；
    mode=range：显式日期区间内逐个交易日推理。
    """
    tenant_id, user_id = _owner_scope(current_user)
    requested_model_id, resolved = await _resolve_requested_model(
        current_user, payload.model_id
    )
    model_dir = Path(resolved.storage_path)
    horizon_days = _get_model_horizon_days(model_dir)
    market = _get_model_market(model_dir)

    mode = (payload.mode or "lookback").lower()
    if mode == "range":
        if payload.start_date is None or payload.end_date is None:
            raise HTTPException(
                status_code=400, detail="range 模式必须提供 start_date 与 end_date"
            )
        if payload.start_date > payload.end_date:
            raise HTTPException(status_code=400, detail="start_date 不能晚于 end_date")
        anchor_date: date | None = None
        start_date: date | None = payload.start_date
        end_date: date | None = payload.end_date
        window_days: int | None = None
    else:
        if payload.anchor_date is None:
            raise HTTPException(
                status_code=400, detail="lookback 模式必须提供 anchor_date"
            )
        anchor_date = payload.anchor_date
        start_date = None
        end_date = None
        # 默认 N = H：所有信号梯队在锚定日仍持有中，等价于每日 1/H 建仓的滚动组合
        window_days = int(payload.window_days or horizon_days)

    async def _execute_day(*, requested_date: date, batch_id: str) -> dict[str, Any]:
        return await _execute_single_day_inference(
            requested_model_id=requested_model_id,
            resolved=resolved,
            model_dir=model_dir,
            requested_date=requested_date,
            tenant_id=tenant_id,
            user_id=user_id,
            batch_id=batch_id,
        )

    try:
        return await batch_inference_orchestrator.submit(
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=requested_model_id,
            anchor_date=anchor_date,
            start_date=start_date,
            end_date=end_date,
            window_days=window_days,
            horizon_days=horizon_days,
            market=market,
            params={
                "model_id": requested_model_id,
                "effective_model_id": resolved.effective_model_id,
                "mode": mode,
                "top_k": int(payload.top_k),
                "side": payload.side,
            },
            execute_day=_execute_day,
            reuse_existing=bool(payload.reuse_existing),
            concurrency=int(payload.concurrency),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/inference/batches", summary="查询批量推理历史（用户态）")
async def list_batch_inferences(
    model_id: str | None = Query(None, description="模型ID，可选"),
    status: str | None = Query(None, description="状态，可选"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    return await model_inference_batch_persistence.list_batches(
        tenant_id=tenant_id,
        user_id=user_id,
        model_id=model_id,
        status=status,
        page=page,
        page_size=page_size,
    )


@router.get("/inference/batch/{batch_id}", summary="查询批量推理进度（用户态）")
async def get_batch_inference(
    batch_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    batch = await model_inference_batch_persistence.get_batch(
        batch_id=batch_id, tenant_id=tenant_id, user_id=user_id
    )
    if not batch:
        raise HTTPException(status_code=404, detail="批次不存在")
    return batch


@router.delete("/inference/batch/{batch_id}", summary="删除批量推理记录（用户态）")
async def delete_batch_inference(
    batch_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    # 若该批次正在运行，先取消后台任务，再删除记录
    batch = await model_inference_batch_persistence.get_batch(
        batch_id=batch_id, tenant_id=tenant_id, user_id=user_id
    )
    if batch:
        try:
            await batch_inference_orchestrator.cancel(
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=str(batch.get("model_id") or ""),
            )
        except Exception:
            pass
    result = await model_inference_batch_persistence.delete_batch(
        batch_id=batch_id, tenant_id=tenant_id, user_id=user_id
    )
    if not result.get("deleted"):
        raise HTTPException(status_code=404, detail="批次不存在或已删除")
    return result


# engine_signal_scores.trade_date 存的是信号生效日 T+1，不是数据日 T。这里用
# member_runs 里的 (run_id -> data_trade_date) 映射回 T，才能与用户输入的锚定日、
# 以及 load_forward_labels 的 signal_date 口径对齐。
_BATCH_PANEL_SQL = """
WITH members AS (
    SELECT * FROM unnest(
        CAST(:run_ids AS TEXT[]),
        CAST(:data_dates AS DATE[])
    ) AS t(run_id, data_trade_date)
),
scored AS (
    SELECT
        m.data_trade_date,
        e.symbol,
        e.fusion_score,
        e.signal_side,
        RANK() OVER (
            PARTITION BY m.data_trade_date ORDER BY e.fusion_score DESC
        ) AS rk,
        PERCENT_RANK() OVER (
            PARTITION BY m.data_trade_date ORDER BY e.fusion_score ASC
        ) AS pct,
        CASE
            WHEN UPPER(e.symbol) ~ '^[0-9]{6}[.](SH|SZ|BJ)$'
                THEN UPPER(e.symbol)
            WHEN UPPER(e.symbol) ~ '^(SH|SZ|BJ)[0-9]{6}$'
                THEN SUBSTRING(UPPER(e.symbol), 3)
                     || '.' || SUBSTRING(UPPER(e.symbol), 1, 2)
            WHEN e.symbol ~ '^[0-9]{6}$'
                THEN e.symbol || CASE
                    WHEN LEFT(e.symbol, 2) IN ('60', '68', '90') THEN '.SH'
                    WHEN LEFT(e.symbol, 2) IN ('00', '30', '20') THEN '.SZ'
                    WHEN LEFT(e.symbol, 2) IN ('83', '43', '87', '88', '92') THEN '.BJ'
                    ELSE ''
                END
            WHEN e.symbol ~ '^[0-9]{4,5}$'
                THEN LPAD(e.symbol, 5, '0') || '.HK'
            ELSE UPPER(e.symbol)
        END AS canonical_symbol
    FROM members m
    JOIN engine_signal_scores e ON e.run_id = m.run_id
    WHERE e.tenant_id = :tenant_id
      AND e.user_id = :user_id
)
SELECT
    s.data_trade_date AS trade_date,
    s.symbol,
    s.fusion_score,
    s.signal_side,
    s.rk,
    s.pct,
    COALESCE(st.name, '') AS stock_name
FROM scored s
LEFT JOIN stocks st
    ON st.symbol = s.canonical_symbol
    OR st.symbol = s.symbol
ORDER BY s.data_trade_date, s.rk
"""


async def _load_batch_panel(
    *,
    batch: dict[str, Any],
    tenant_id: str,
    user_id: str,
) -> tuple[Any, list[str]]:
    """取批次全窗口面板，rk/pct 用窗口函数现算。

    不读 engine_signal_scores.score_rank：该列虽存在但推理脚本写入恒为 NULL。
    """
    import pandas as pd

    members = [
        m
        for m in (batch.get("member_runs") or [])
        if m.get("status") == "completed" and m.get("run_id")
    ]
    dates = sorted({str(m["trade_date"]) for m in members})
    if not members:
        return pd.DataFrame(
            columns=[
                "trade_date",
                "symbol",
                "fusion_score",
                "signal_side",
                "rk",
                "pct",
                "stock_name",
            ]
        ), dates

    async with get_session(read_only=True) as session:
        rows = (
            (
                await session.execute(
                    text(_BATCH_PANEL_SQL),
                    {
                        "run_ids": [str(m["run_id"]) for m in members],
                        "data_dates": [
                            date.fromisoformat(str(m["trade_date"])) for m in members
                        ],
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                    },
                )
            )
            .mappings()
            .all()
        )

    df = pd.DataFrame([dict(r) for r in rows])
    if not df.empty:
        df["trade_date"] = df["trade_date"].astype(str).str.slice(0, 10)
    return df, dates


@router.get(
    "/inference/batch/{batch_id}/aggregate", summary="批量推理跨日聚合统计（用户态）"
)
async def get_batch_inference_aggregate(
    batch_id: str,
    top_k: int = Query(20, ge=1, le=500, description="榜单 Top-K"),
    decay: float = Query(0.85, gt=0.0, le=1.0, description="时间衰减系数"),
    lam: float = Query(0.5, ge=0.0, le=2.0, description="波动惩罚系数 λ"),
    mu: float = Query(0.1, ge=0.0, le=2.0, description="趋势加成系数 μ"),
    min_coverage: float = Query(0.6, ge=0.0, le=1.0, description="最低覆盖率"),
    consensus_band: float = Query(
        0.95,
        ge=0.5,
        le=1.0,
        description="共识分位带门槛（scale-free，替代绝对 Top-K 命中）",
    ),
    side: str = Query("both", description="long | short | both"),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """聚合是纯函数：改参数只重算不重跑推理。默认参数的结果会缓存进 agg_json。"""
    tenant_id, user_id = _owner_scope(current_user)
    batch = await model_inference_batch_persistence.get_batch(
        batch_id=batch_id, tenant_id=tenant_id, user_id=user_id
    )
    if not batch:
        raise HTTPException(status_code=404, detail="批次不存在")
    if batch.get("status") not in ("completed", "partial"):
        raise HTTPException(
            status_code=409,
            detail=f"批次尚未就绪（当前状态 {batch.get('status')}），请等待推理完成",
        )

    # Bump when aggregator adds/removes output fields — stale cache silently drops new keys
    _AGG_CACHE_VERSION = 2

    params = batch.get("params") or {}
    is_default = (
        top_k == int(params.get("top_k") or 20)
        and side == str(params.get("side") or "both")
        and decay == 0.85
        and lam == 0.5
        and mu == 0.1
        and min_coverage == 0.6
        and consensus_band == 0.95
    )
    cached_agg = batch.get("agg_json") if is_default else None
    if (
        isinstance(cached_agg, dict)
        and cached_agg.get("_cache_version") == _AGG_CACHE_VERSION
    ):
        cached = dict(cached_agg)
        cached["cached"] = True
        return cached

    panel, dates = await _load_batch_panel(
        batch=batch, tenant_id=tenant_id, user_id=user_id
    )
    try:
        result = aggregate_batch(
            panel,
            dates=dates,
            horizon_days=int(batch.get("horizon_days") or 10),
            top_k=top_k,
            decay=decay,
            lam=lam,
            mu=mu,
            min_coverage=min_coverage,
            consensus_band=consensus_band,
            side=side,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    result["batch_id"] = batch_id
    result["model_id"] = batch.get("model_id")
    result["anchor_date"] = batch.get("anchor_date")
    result["batch_status"] = batch.get("status")
    result["cached"] = False
    # 窗口口径（锚定日回退、保留期告警等）在提交时算好，聚合层看不到，需合并回来
    window_meta = params.get("window_meta")
    if isinstance(window_meta, dict):
        merged = list(result.get("meta", {}).get("warnings") or [])
        for warning in window_meta.get("warnings") or []:
            if warning not in merged:
                merged.append(warning)
        result.setdefault("meta", {})["warnings"] = merged
        result["meta"]["anchor_adjusted"] = window_meta.get("anchor_adjusted")
        result["meta"]["requested_anchor_date"] = window_meta.get(
            "requested_anchor_date"
        )
        result["meta"]["span_calendar_days"] = window_meta.get("span_calendar_days")

    if is_default:
        result["_cache_version"] = _AGG_CACHE_VERSION
        await model_inference_batch_persistence.save_aggregate(
            batch_id=batch_id, agg_payload=result
        )
    return result


@router.get("/inference/runs", summary="查询模型推理历史（用户态）")
async def list_model_inference_runs(
    model_id: str | None = Query(None, description="模型ID，可选"),
    run_id: str | None = Query(None, description="批次ID，可选"),
    status: str | None = Query(None, description="状态，可选"),
    inference_date: date | None = Query(None, description="推理基准日期，可选"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    result = await model_inference_persistence.list_runs(
        tenant_id=tenant_id,
        user_id=user_id,
        model_id=model_id,
        run_id=run_id,
        status=status,
        inference_date=inference_date,
        page=page,
        page_size=page_size,
    )
    # 为每条 run 附带市场信号指标（板块avg Top1 / 行业avg Top1 / 强行业数 / 覆盖行业数）
    # 只对 completed 批次计算；信号批量读取，避免 N+1 查询。
    completed_items = [
        it for it in result.get("items", []) if it.get("status") == "completed"
    ]
    if completed_items:
        run_ids = [str(it["run_id"]) for it in completed_items]
        from backend.services.engine.inference.shenwan_industry import (
            load_shenwan_industry_map,
        )
        from backend.shared.stock_utils import StockCodeUtil

        industry_map = load_shenwan_industry_map()
        signals_by_run: dict[str, list[dict[str, Any]]] = {rid: [] for rid in run_ids}
        try:
            async with get_session(read_only=True) as session:
                rows = (
                    (
                        await session.execute(
                            text(
                                """
                            SELECT symbol, fusion_score, run_id,
                                   CASE
                                       WHEN LEFT(symbol, 3) = '688' THEN '科创板'
                                       WHEN LEFT(symbol, 3) IN ('300', '301') THEN '创业板'
                                       WHEN LEFT(symbol, 3) IN ('002', '003') THEN '中小板'
                                       WHEN LEFT(symbol, 3) IN ('000', '001') THEN '深主板'
                                       WHEN LEFT(symbol, 1) IN ('4', '8', '9') THEN '北交所'
                                       WHEN LEFT(symbol, 2) = '60' THEN '沪主板'
                                       ELSE '其他'
                                   END AS board
                            FROM engine_signal_scores
                            WHERE run_id = ANY(:run_ids)
                              AND tenant_id = :tenant_id AND user_id = :user_id
                            """
                            ),
                            {
                                "run_ids": run_ids,
                                "tenant_id": tenant_id,
                                "user_id": user_id,
                            },
                        )
                    )
                    .mappings()
                    .all()
                )
            for row in rows:
                signals_by_run.setdefault(str(row["run_id"]), []).append(dict(row))
        except Exception as exc:  # pragma: no cover
            logger.warning("列表加载信号市场指标失败: %s", exc)

        run_by_id = {str(it["run_id"]): it for it in completed_items}
        for rid, sigs in signals_by_run.items():
            it = run_by_id.get(rid)
            if not it or not sigs:
                continue
            # 标注申万行业
            for s in sigs:
                s["industry"] = (
                    industry_map.get(
                        StockCodeUtil.to_suffix(str(s.get("symbol") or ""))
                    )
                    or ""
                )
            it.update(compute_market_signals(sigs))
            # 分数分布（正/负/零分标的数 + 均值，供历史列表直接展示；
            # 列表场景不需要直方图，去掉以减小 payload）
            try:
                dist_scores = [
                    float(s["fusion_score"])
                    for s in sigs
                    if s.get("fusion_score") is not None
                ]
            except (TypeError, ValueError):
                dist_scores = []
            dist = compute_score_distribution(dist_scores)
            if dist:
                dist.pop("histogram", None)
                it["score_distribution"] = dist
    return result


# 推理历史股票简称映射（QuantDB instrument_list，进程内 TTL 缓存）：
# PG stocks 表已随数据源迁移废弃，名称一律以 QuantDB 全量股票列表为准。
_QUANTDB_NAMES_CACHE: dict[str, str] | None = None
_QUANTDB_NAMES_CACHE_AT = 0.0
_QUANTDB_NAMES_TTL = 600.0


_QUANTHK_NAMES_CACHE: dict[str, str] | None = None
_QUANTHK_NAMES_CACHE_AT = 0.0
_QUANTHK_NAMES_TTL = 600.0


def _load_quanthk_hk_names() -> dict[str, str]:
    """从 quanthk security_master 加载 {suffix_symbol(0700.HK): 中文名}。"""
    global _QUANTHK_NAMES_CACHE, _QUANTHK_NAMES_CACHE_AT  # noqa: PLW0603
    import time

    now = time.monotonic()
    if (
        _QUANTHK_NAMES_CACHE is not None
        and now - _QUANTHK_NAMES_CACHE_AT < _QUANTHK_NAMES_TTL
    ):
        return _QUANTHK_NAMES_CACHE
    from backend.services.engine.data_platform.quanthk_hub import (
        _resolve_quanthk_data_dir,
    )

    result: dict[str, str] = {}
    try:
        import duckdb

        con = duckdb.connect()
        try:
            rows = con.execute(
                "SELECT symbol, cn_name FROM read_parquet("
                f"'{_resolve_quanthk_data_dir()}/2_base_sector/security_master/data.parquet')"
            ).fetchall()
            result = {str(sym): str(cn) for sym, cn in rows if cn}
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 - 名称表缺失不影响主流程
        logger.warning("quanthk security_master 读取失败: %s", exc)
    _QUANTHK_NAMES_CACHE, _QUANTHK_NAMES_CACHE_AT = result, now
    return result


def _load_quantdb_stock_names() -> dict[str, str]:
    """从 QuantDB instrument_list 加载 {prefix_symbol: 股票简称}。"""
    global _QUANTDB_NAMES_CACHE, _QUANTDB_NAMES_CACHE_AT  # noqa: PLW0603
    import time

    now = time.monotonic()
    if (
        _QUANTDB_NAMES_CACHE is not None
        and now - _QUANTDB_NAMES_CACHE_AT < _QUANTDB_NAMES_TTL
    ):
        return _QUANTDB_NAMES_CACHE

    from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
    from backend.shared.stock_utils import StockCodeUtil

    result: dict[str, str] = {}
    try:
        hub = QuantDBDataHub.get_instance()
        df = hub.fetch_stock_list()
        if df is not None and not df.empty:
            symbol_col = (
                "Symbol"
                if "Symbol" in df.columns
                else "symbol"
                if "symbol" in df.columns
                else None
            )
            name_col = (
                "Name"
                if "Name" in df.columns
                else "stock_name"
                if "stock_name" in df.columns
                else None
            )
            if symbol_col and name_col:
                for _, row in df[[symbol_col, name_col]].dropna().iterrows():
                    sym = StockCodeUtil.to_prefix(str(row[symbol_col]).strip())
                    nm = str(row[name_col]).strip()
                    if sym and nm:
                        result[sym] = nm
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 QuantDB 股票简称失败: %s", exc)
    _QUANTDB_NAMES_CACHE = result
    _QUANTDB_NAMES_CACHE_AT = time.monotonic()
    return result


# ── features_daily 市值标注 ────────────────────────────────────────────
# 分区目录形如 dt=YYYYMMDD/data.parquet；同级 report/ 下还有 factor_series.parquet
# 等非分区产物（不带 dt 列）。只按精确路径读目标交易日的 data.parquet——用
# `**/*.parquet` 配合 hive_partitioning 会把 report 产物扫进来，DuckDB 抛
# `Hive partition mismatch ... key "dt" not found`，市值/分层/负向标签全空。

MARKET_CAP_TIER_EDGES_YI: tuple[tuple[float, str], ...] = (
    (30.0, "微盘"),
    (100.0, "小盘"),
    (300.0, "中盘"),
    (1000.0, "大盘"),
)
MARKET_CAP_TIER_TAIL = "超大盘"


def _symbol_code6(raw: Any) -> str:
    """股票代码折成 6 位纯数字（兼容 600036.SH / SH600036 / 600036）。"""
    text = str(raw or "").strip().upper()
    if not text:
        return ""
    code = text.split(".")[0]
    for prefix in ("SH", "SZ", "BJ"):
        if code.startswith(prefix):
            return code[len(prefix) :]
    return code


def _market_cap_tier_zh(total_mv_yi: float) -> str:
    """总市值（亿元）分档：微盘<30 / 小盘30-100 / 中盘100-300 / 大盘300-1000 / 超大盘。"""
    for edge, label in MARKET_CAP_TIER_EDGES_YI:
        if total_mv_yi < edge:
            return label
    return MARKET_CAP_TIER_TAIL


def _finite_or_none(value: Any) -> float | None:
    """float 化；None/非数值/NaN/Inf 一律 None（展示层据此显示 —，不能变成 0）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _load_features_daily_market_cap(
    fd_dir: Path, dt_int: int
) -> dict[str, dict[str, float | None]]:
    """读取 features_daily 单日的总/流通市值（元），键为 6 位纯数字代码。

    只读精确分区文件 ``dt={dt_int}/data.parquet``；分区不存在返回空映射。
    同步阻塞调用，端点里经 ``asyncio.to_thread`` 执行。
    """
    path = Path(fd_dir) / f"dt={dt_int}" / "data.parquet"
    if not path.is_file():
        return {}

    import duckdb as _duckdb

    con = _duckdb.connect()
    try:
        mv_rows = con.execute(
            "SELECT symbol, total_mv, float_mv FROM read_parquet(?)", [str(path)]
        ).fetchdf()
    finally:
        con.close()

    mv_map: dict[str, dict[str, float | None]] = {}
    for _, row in mv_rows.iterrows():
        key = _symbol_code6(row["symbol"])
        if not key:
            continue
        mv_map[key] = {
            "total_mv": _finite_or_none(row["total_mv"]),
            "float_mv": _finite_or_none(row["float_mv"]),
        }
    return mv_map


@router.get("/inference/runs/{run_id}", summary="查看模型推理结果明细（用户态）")
async def get_model_inference_run_detail(
    run_id: str,
    limit: int = Query(0, ge=0, le=10000, description="0=全部；>0 只返回前 N 行"),
    exclude_blacklist: bool = Query(
        False, description="按交易黑名单剔除信号（推理中心「排除黑名单」开关）"
    ),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    cache_key = (tenant_id, user_id, run_id, limit, bool(exclude_blacklist))
    cached = _INFER_DETAIL_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < _INFER_DETAIL_TTL:
        return cached[1]
    run = await model_inference_persistence.get_run(
        run_id=run_id, tenant_id=tenant_id, user_id=user_id
    )
    if not run:
        raise HTTPException(status_code=404, detail="推理批次不存在")

    signals: list[dict[str, Any]] = []
    if run.get("status") == "completed":
        try:
            async with get_session(read_only=True) as session:
                rows = (
                    (
                        await session.execute(
                            text(
                                """
                            WITH raw AS (
                                SELECT
                                    ess.*,
                                    -- 归一化到规范 suffix 格式（600036.SH），口径与
                                    -- backend/shared/stock_utils.py StockCodeUtil.to_suffix 一致。
                                    -- 推理脚本写入的是 prefix 格式（SH600519），旧 JOIN 只处理
                                    -- 纯数字与直连后缀式，导致 stock_name 恒为空。
                                    CASE
                                        WHEN UPPER(ess.symbol) ~ '^[0-9]{6}[.](SH|SZ|BJ)$'
                                            THEN UPPER(ess.symbol)
                                        WHEN UPPER(ess.symbol) ~ '^(SH|SZ|BJ)[0-9]{6}$'
                                            THEN SUBSTRING(UPPER(ess.symbol), 3)
                                                 || '.' || SUBSTRING(UPPER(ess.symbol), 1, 2)
                                        WHEN ess.symbol ~ '^[0-9]{6}$'
                                            THEN ess.symbol || CASE
                                                WHEN LEFT(ess.symbol, 2) IN ('60', '68', '90') THEN '.SH'
                                                WHEN LEFT(ess.symbol, 2) IN ('00', '30', '20') THEN '.SZ'
                                                WHEN LEFT(ess.symbol, 2) IN ('83', '43', '87', '88', '92') THEN '.BJ'
                                                ELSE ''
                                            END
                                        WHEN ess.symbol ~ '^[0-9]{4,5}$'
                                            THEN LPAD(ess.symbol, 5, '0') || '.HK'
                                        ELSE UPPER(ess.symbol)
                                    END AS canonical_symbol
                                FROM engine_signal_scores ess
                                WHERE ess.run_id = :run_id
                                  AND ess.tenant_id = :tenant_id
                                  AND ess.user_id = :user_id
                            ),
                            scored AS (
                                SELECT
                                    raw.*,
                                    -- A股板块按「归一化后」代码前缀判断（旧口径用原始 prefix
                                    -- 格式 SH600519 取前缀，永远命中不了 688/300 等，恒为"其他"）
                                    CASE
                                        WHEN LEFT(raw.canonical_symbol, 3) = '688' THEN '科创板'
                                        WHEN LEFT(raw.canonical_symbol, 3) IN ('300', '301') THEN '创业板'
                                        WHEN LEFT(raw.canonical_symbol, 3) IN ('002', '003') THEN '中小板'
                                        WHEN LEFT(raw.canonical_symbol, 3) IN ('000', '001') THEN '深主板'
                                        WHEN SUBSTRING(raw.canonical_symbol, 1, 1) IN ('4', '8', '9') THEN '北交所'
                                        WHEN LEFT(raw.canonical_symbol, 2) = '60' THEN '沪主板'
                                        ELSE '其他'
                                    END AS board
                                FROM raw
                            )
                            SELECT
                                ess.symbol,
                                ess.canonical_symbol,
                                ess.fusion_score,
                                ess.light_score,
                                ess.tft_score,
                                ess.score_rank,
                                ess.signal_side,
                                ess.expected_price,
                                ess.expected_price_source,
                                ess.quality,
                                ess.created_at,
                                ess.board,
                                COALESCE(s.name, '') AS stock_name
                            FROM scored ess
                            LEFT JOIN stocks s
                                ON s.symbol = ess.canonical_symbol
                                OR s.symbol = ess.symbol
                            ORDER BY ess.fusion_score DESC NULLS LAST, ess.symbol ASC
                            LIMIT :row_limit
                            """
                            ),
                            {
                                "run_id": run_id,
                                "tenant_id": tenant_id,
                                "user_id": user_id,
                                "row_limit": limit if limit > 0 else 1000000,
                            },
                        )
                    )
                    .mappings()
                    .all()
                )
            for row in rows:
                item = dict(row or {})
                if item.get("created_at") is not None:
                    item["created_at"] = item["created_at"].isoformat()
                signals.append(item)
        except Exception as exc:  # pragma: no cover - DB fallback
            logger.warning(
                "failed to load inference signal rows for %s: %s", run_id, exc
            )
            signals = []

    # ── pred.parquet 回退：信号表被后续覆盖清空时，从模型目录读当日截面 ──
    # 历史单股补推曾整桶删除当日全市场信号（已修复），已 completed 的批次
    # 明细可能查不到任何信号行；此时用模型 pred.parquet 的数据日 T 截面兜底，
    # 恢复批次信号展示（字段口径对齐 DB 路径，缺失列留 None）。
    if run.get("status") == "completed" and not signals:
        try:
            from backend.services.api.routers.research_service import (
                _read_model_pred_day,
            )

            _model_id = run.get("model_id")
            _storage_path: str | None = None
            if _model_id:
                _model_meta = await model_registry_service.get_model(
                    tenant_id=tenant_id, user_id=user_id, model_id=_model_id
                )
                if not _model_meta:
                    # 兼容：历史模型可能挂在其他用户名下，按租户放宽查询
                    async with get_session(read_only=True) as session:
                        _row = (
                            (
                                await session.execute(
                                    text(
                                        """
                                        SELECT storage_path
                                        FROM qm_user_models
                                        WHERE tenant_id = :tenant_id
                                          AND model_id = :model_id
                                        LIMIT 1
                                        """
                                    ),
                                    {"tenant_id": tenant_id, "model_id": _model_id},
                                )
                            )
                            .mappings()
                            .first()
                        )
                        if _row:
                            _storage_path = str(_row.get("storage_path") or "") or None
                else:
                    _storage_path = str(_model_meta.get("storage_path") or "") or None

            if _storage_path:
                _data_date = str(
                    run.get("data_trade_date") or run.get("inference_date") or ""
                )[:10]
                if _data_date:
                    _pred_rows = await asyncio.to_thread(
                        _read_model_pred_day, _storage_path, _data_date
                    )
                    for _pr in _pred_rows:
                        _sym = str(_pr.get("symbol") or "")
                        signals.append(
                            {
                                # 归一为纯数字，与 DB 路径及后续板块/市值标注口径一致
                                "symbol": re.sub(r"[^0-9]", "", _sym) or _sym,
                                "fusion_score": _pr.get("score"),
                                "light_score": None,
                                "tft_score": None,
                                "score_rank": _pr.get("rank"),
                                "signal_side": None,
                                "expected_price": None,
                                "expected_price_source": None,
                                "quality": None,
                                "created_at": None,
                                "stock_name": "",
                            }
                        )
                    if signals:
                        logger.info(
                            "inference run %s 信号表为空，已从 pred.parquet 回退 %d 条截面 (date=%s)",
                            run_id,
                            len(signals),
                            _data_date,
                        )
        except Exception as exc:  # pragma: no cover - pred.parquet fallback
            logger.warning("pred.parquet fallback failed for %s: %s", run_id, exc)

    # ── 交易黑名单剔除（推理中心「排除黑名单」）──
    blacklist_meta: dict[str, Any] = {"applied": False}
    if exclude_blacklist:
        from backend.shared.exclusion_list import load_exclusion_list
        from backend.shared.stock_utils import StockCodeUtil

        exclusion = load_exclusion_list("CN")
        if exclusion is None:
            # 名单缺失是配置事故，不静默返回「看起来正常但没排除」的榜单
            raise HTTPException(
                status_code=409,
                detail="排除名单未导入（data/exclusions/cn.json），无法按黑名单口径展示",
            )
        blocked = exclusion.symbols()
        kept: list[dict[str, Any]] = []
        removed = 0
        for item in signals:
            raw = item.get("canonical_symbol") or item.get("symbol")
            suffix = StockCodeUtil.to_suffix(str(raw or ""))
            if suffix and suffix in blocked:
                removed += 1
                continue
            kept.append(item)
        signals = kept
        blacklist_meta = {
            "applied": True,
            "removed": removed,
            "excluded": len(blocked),
            "asof": exclusion.asof,
        }
        logger.info(
            "[inference-detail] %s 按黑名单剔除 %d 行（名单 %d 只，asof=%s）",
            run_id,
            removed,
            len(blocked),
            exclusion.asof,
        )

    # ── 股票简称兜底：PG stocks 表已废弃，名称以 QuantDB instrument_list 为准 ──
    # 覆盖 DB JOIN 取不到名称（stocks 表为空/格式不匹配）与 pred.parquet 回退
    # 路径硬编码空名称两种情况；summary 中依赖 stock_name 的字段随之正确。
    try:
        from backend.shared.stock_utils import StockCodeUtil

        # 港股模型（mdl_hk_ 前缀）用 quanthk security_master 名称表，其余走 QuantDB
        hk_model = str(run.get("model_id") or "").startswith("mdl_hk_")
        name_map = _load_quanthk_hk_names() if hk_model else {}
        cn_map = {} if hk_model else _load_quantdb_stock_names()
        for item in signals:
            if item.get("stock_name"):
                continue
            sym = str(item.get("symbol") or "").strip()
            if not sym:
                continue
            if hk_model:
                # engine_signal_scores.symbol 为纯数字（0700），拼 .HK 匹配 master
                suffix = (
                    f"{sym}.HK" if sym.isdigit() and not sym.endswith(".HK") else sym
                )
                nm = name_map.get(suffix.upper()) or name_map.get(suffix)
            else:
                prefix = StockCodeUtil.to_prefix(sym)
                nm = cn_map.get(prefix) if prefix else None
            if nm:
                item["stock_name"] = nm
    except Exception as exc:  # pragma: no cover - 名称兜底失败不影响主流程
        logger.warning("回填股票简称失败: %s", exc)

    summary = dict(run)
    summary["blacklist"] = blacklist_meta
    summary["rows_count"] = len(signals)
    summary["symbols_count"] = len(
        {str(item.get("symbol") or "") for item in signals if item.get("symbol")}
    )
    fusion_scores = [
        float(item["fusion_score"])
        for item in signals
        if item.get("fusion_score") is not None
    ]
    summary["min_fusion_score"] = min(fusion_scores) if fusion_scores else None
    summary["max_fusion_score"] = max(fusion_scores) if fusion_scores else None
    summary["score_distribution"] = compute_score_distribution(fusion_scores)
    summary["first_created_at"] = signals[0].get("created_at") if signals else None
    summary["last_created_at"] = signals[-1].get("created_at") if signals else None
    if run.get("status") == "completed" and not signals:
        summary["signal_rows_error"] = "signal rows unavailable"

    # ── 板块/行业标注 + 5大板块 Top1 统计 ──
    if signals:
        try:
            from backend.services.engine.inference.shenwan_industry import (
                load_shenwan_industry_map,
            )
            from backend.shared.stock_utils import StockCodeUtil

            industry_map = load_shenwan_industry_map()
            for item in signals:
                sym = str(item.get("symbol") or "").strip()
                suffix = StockCodeUtil.to_suffix(sym)
                item["industry"] = industry_map.get(suffix) or ""
        except Exception as exc:  # pragma: no cover - 行业标注失败不影响主流程
            logger.warning("标注申万行业失败: %s", exc)

        # ── 市值标注（QuantDB features_daily parquet）──
        try:
            data_date = run.get("data_trade_date") or run.get("inference_date")
            _d = str(data_date)[:10] if data_date else ""
            dt_int = int(_d.replace("-", "")) if _d else 0
            qdb_dir = os.getenv("QM_QUANTDB_DATA_DIR", "/data/quantdb")
            fd_dir = Path(qdb_dir) / "6_ml_datasets" / "features_daily"
            if dt_int:
                # 在线程中执行，避免同步 DuckDB 查询阻塞 API 事件循环
                mv_map = await asyncio.to_thread(
                    _load_features_daily_market_cap, fd_dir, dt_int
                )
                for item in signals:
                    mv = mv_map.get(_symbol_code6(item.get("symbol"))) or {}
                    tm = mv.get("total_mv")
                    item["total_mv"] = tm
                    if tm is not None:
                        # 单位：parquet 为元，转亿
                        yiyi = tm / 1e8
                        item["market_cap_yi"] = round(yiyi, 2)
                        item["market_cap_tier"] = _market_cap_tier_zh(yiyi)
        except Exception as exc:  # pragma: no cover - 市值标注失败不影响主流程
            logger.warning("标注市值失败: %s", exc)

        board_top1: dict[str, float] = {}
        board_top1_symbol: dict[str, str] = {}
        board_top1_name: dict[str, str] = {}
        for item in signals:
            score = item.get("fusion_score")
            if score is None:
                continue
            board = item.get("board") or "其他"
            try:
                fscore = float(score)
            except (TypeError, ValueError):
                continue
            if board not in board_top1 or fscore > board_top1[board]:
                board_top1[board] = fscore
                board_top1_symbol[board] = str(item.get("symbol") or "")
                board_top1_name[board] = str(item.get("stock_name") or "")

        board_stats = [
            {
                "board": board,
                "top1_score": board_top1[board],
                "top1_symbol": board_top1_symbol[board],
                "top1_name": board_top1_name[board],
            }
            for board in ("沪主板", "深主板", "中小板", "创业板", "科创板")
            if board in board_top1
        ]
        summary["board_top1"] = board_stats
        # 市场信号指标（板块avg Top1 / 行业avg Top1 / 强行业数 / 覆盖行业数 / 入场判断）
        summary.update(compute_market_signals(signals))

        # ── 个股分数区间统计（决定买哪只）──
        # 区间规则来自选股策略（普通模型，分数 ~0~0.3）：
        #   <0.10     不买（信号太弱）
        #   0.10-0.12 黄金区间（首选）｜0.10-0.11 假信号区，须配合行业 avgTop1 ≥ 0.09
        #   0.12-0.15 可选（主板优先，警惕追高）
        #   0.15-0.20 谨慎（仅强市有效）
        #   ≥0.20     极谨慎（趋势加速，样本少）
        #
        # 融合模型分数是截面百分位 [-1,1]（0.9+ 常见），硬编码阈值全部失效。
        # 自适应：检测分数范围，若明显超出普通模型区间（max > 0.35），改用
        # 基于实际分布的分位数分桶，保证每个桶都有意义、高分始终在最上层。
        score_buckets: list[dict[str, Any]] = []
        # `action` 是**展示面**文案（前端 ScoreDistributionPanel 的 STRATEGY_BUCKETS
        # 为同一份定义），一律只说分数落在哪个区间：原先的「不买 / 黄金区间·首选 /
        # 可选 / 谨慎 / 极谨慎」是替用户下判断，正是要收敛掉的形态。
        # `key` 不能动——gold_zone_count 等下游按 key 取数（见本函数末尾）。
        bucket_cfg = [
            ("lt_010", "< 0.10", "分数 < 0.10", lambda s: s < 0.10, "slate"),
            (
                "gold",
                "0.10 - 0.12",
                "分数 0.10-0.12",
                lambda s: 0.10 <= s < 0.12,
                "emerald",
            ),
            (
                "opt_012_015",
                "0.12 - 0.15",
                "分数 0.12-0.15",
                lambda s: 0.12 <= s < 0.15,
                "amber",
            ),
            (
                "warn_015_020",
                "0.15 - 0.20",
                "分数 0.15-0.20",
                lambda s: 0.15 <= s < 0.20,
                "orange",
            ),
            ("gte_020", "≥ 0.20", "分数 ≥ 0.20", lambda s: s >= 0.20, "rose"),
        ]
        _is_wide_scale = bool(fusion_scores) and (
            max(fusion_scores) > 0.35 or min(fusion_scores) < -0.35
        )
        if _is_wide_scale:
            # 融合模型：基于分数分布的分位数分桶（从高分到低分）
            _n = len(fusion_scores)
            _sorted = sorted(fusion_scores)
            _thr = {
                p: _sorted[max(0, int(p * (_n - 1)))] for p in (0.80, 0.60, 0.40, 0.20)
            }
            bucket_cfg = [
                (
                    "lt_010",
                    f"< {_thr[0.20]:.3f}",
                    "低分区间",
                    lambda s: s < _thr[0.20],
                    "slate",
                ),
                (
                    "gold",
                    f"{_thr[0.20]:.3f} - {_thr[0.40]:.3f}",
                    "中低区间",
                    lambda s: _thr[0.20] <= s < _thr[0.40],
                    "emerald",
                ),
                (
                    "opt_012_015",
                    f"{_thr[0.40]:.3f} - {_thr[0.60]:.3f}",
                    "中高分区间",
                    lambda s: _thr[0.40] <= s < _thr[0.60],
                    "amber",
                ),
                (
                    "warn_015_020",
                    f"{_thr[0.60]:.3f} - {_thr[0.80]:.3f}",
                    "高分区",
                    lambda s: _thr[0.60] <= s < _thr[0.80],
                    "orange",
                ),
                (
                    "gte_020",
                    f"≥ {_thr[0.80]:.3f}",
                    "最高分区 · 首选",
                    lambda s: s >= _thr[0.80],
                    "rose",
                ),
            ]
        for key, label, action, predicate, color in bucket_cfg:
            matches = [
                it
                for it in signals
                if it.get("fusion_score") is not None
                and predicate(float(it["fusion_score"]))
            ]
            score_buckets.append(
                {
                    "key": key,
                    "label": label,
                    "action": action,
                    "color": color,
                    "count": len(matches),
                    "symbols": [str(it.get("symbol") or "") for it in matches],
                }
            )
        # 假信号区（黄金区间内 0.10-0.11，单看胜率低，须配合行业确认）— 仅普通模型有意义
        if _is_wide_scale:
            fake_signal = []
        else:
            fake_signal = [
                it
                for it in signals
                if it.get("fusion_score") is not None
                and 0.10 <= float(it["fusion_score"]) < 0.11
            ]
        summary["score_buckets"] = score_buckets
        summary["gold_zone_count"] = next(
            (b["count"] for b in score_buckets if b["key"] == "gold"), 0
        )
        summary["fake_signal_count"] = len(fake_signal)
        summary["is_wide_scale"] = bool(_is_wide_scale)
        summary["fake_signal_symbols"] = [
            str(it.get("symbol") or "") for it in fake_signal
        ]

        # ── 3天分数趋势（决定买点）──
        # 对当前批次 T，取同一模型最近两个历史批次日（T-2 / T-1）的同股分数，判断过去3天走势：
        #   先升后降  T-2 < T-1 > T   → 最佳买点（T-1 是峰值）
        #   连续上升  T-2 < T-1 < T   → 过热，不追（强市除外）
        #   连续下降  T-2 > T-1 > T   → 信号衰退，不买
        # 全部用已发生分数，最新批次也能算出完整趋势。
        try:
            data_date = (
                run.get("data_trade_date")
                or run.get("inference_date")
                or run.get("prediction_trade_date")
            )
            model_id = run.get("model_id")
            if data_date and model_id:
                from datetime import date as _date, timedelta as _td

                if not isinstance(data_date, _date):
                    data_date = _date.fromisoformat(str(data_date)[:10])
                async with get_session(read_only=True) as trend_session:
                    trend_rows = (
                        (
                            await trend_session.execute(
                                text(
                                    """
                                SELECT r.data_trade_date, r.run_id
                                FROM qm_model_inference_runs r
                                WHERE r.model_id = :p_model
                                  AND r.status = 'completed'
                                  AND r.tenant_id = :p_tenant
                                  AND r.user_id = :p_user
                                  AND r.data_trade_date < :p_date
                                ORDER BY r.data_trade_date DESC
                                LIMIT 2
                                """
                                ),
                                {
                                    "p_model": model_id,
                                    "p_date": data_date,
                                    "p_tenant": tenant_id,
                                    "p_user": user_id,
                                },
                            )
                        )
                        .mappings()
                        .all()
                    )

                # trend_rows 按日期升序 → [T-2, T-1]（不足两个时 T-2 为 None）
                trend_rows.sort(key=lambda tr: tr["data_trade_date"])
                prev2_rid = trend_rows[0]["run_id"] if len(trend_rows) >= 2 else None
                prev1_rid = trend_rows[-1]["run_id"] if trend_rows else None

                score_lookup: dict[str, dict[str, float]] = {}
                for label, rid in (("prev2", prev2_rid), ("prev1", prev1_rid)):
                    if not rid:
                        continue
                    async with get_session(read_only=True) as ss:
                        srows = (
                            (
                                await ss.execute(
                                    text(
                                        """
                                    SELECT symbol, fusion_score FROM engine_signal_scores
                                    WHERE run_id = :rid AND tenant_id = :tenant_id AND user_id = :user_id
                                    """
                                    ),
                                    {
                                        "rid": rid,
                                        "tenant_id": tenant_id,
                                        "user_id": user_id,
                                    },
                                )
                            )
                            .mappings()
                            .all()
                        )
                    score_lookup[label] = {
                        str(r["symbol"]): (
                            float(r["fusion_score"])
                            if r["fusion_score"] is not None
                            else None
                        )
                        for r in srows
                    }

                trend_counter: dict[str, int] = {
                    "先升后降": 0,
                    "连续上升": 0,
                    "连续下降": 0,
                    "其他": 0,
                    "数据不足": 0,
                }
                for item in signals:
                    sym = str(item.get("symbol") or "").strip()
                    cur = item.get("fusion_score")
                    if cur is None:
                        item["trend"] = "数据不足"
                        trend_counter["数据不足"] += 1
                        continue
                    cur = float(cur)
                    prev1 = (score_lookup.get("prev1") or {}).get(sym)  # T-1
                    prev2 = (score_lookup.get("prev2") or {}).get(sym)  # T-2
                    item["prev_score"] = prev1  # 保留字段名兼容前端 tooltip（T-1）
                    item["prev2_score"] = prev2  # T-2
                    item["next_score"] = None
                    if prev1 is None or prev2 is None:
                        # 缺历史分数：只有单日方向（当前 vs T-1）
                        if prev1 is not None:
                            item["trend"] = (
                                "上升"
                                if cur > prev1
                                else ("下降" if cur < prev1 else "持平")
                            )
                        else:
                            item["trend"] = "数据不足"
                    else:
                        if prev2 < prev1 and prev1 > cur:
                            item["trend"] = "先升后降"
                        elif prev2 < prev1 < cur:
                            item["trend"] = "连续上升"
                        elif prev2 > prev1 > cur:
                            item["trend"] = "连续下降"
                        else:
                            item["trend"] = "其他"
                    trend_counter[item["trend"]] = (
                        trend_counter.get(item["trend"], 0) + 1
                    )
                summary["trend_stats"] = trend_counter
        except Exception as exc:  # pragma: no cover - 趋势统计失败不影响主流程
            logger.warning("3天趋势统计失败: %s", exc)

        # ── 大盘均线过滤（系统风险）──
        # 上证指数跌破 20 日均线 → 强制空仓（不管模型给多高分）。
        try:
            from datetime import date as _date, timedelta as _td
            from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

            ref_date = (
                run.get("data_trade_date")
                or run.get("inference_date")
                or run.get("prediction_trade_date")
            )
            if ref_date:
                end = (
                    ref_date
                    if isinstance(ref_date, _date)
                    else _date.fromisoformat(str(ref_date)[:10])
                )
                start = end - _td(days=60)
                hub = QuantDBDataHub()
                idx = hub.fetch_index_kline("000001.SH", start, end)
                ma_cfg = {
                    "ma5": 5,
                    "ma10": 10,
                    "ma20": 20,
                    "ma30": 30,
                    "ma60": 60,
                }
                idx_meta: dict[str, Any] = {
                    "symbol": "000001.SH",
                    "dates": [],
                    "close": None,
                    "mavg": {},
                }
                if not idx.empty:
                    df = idx.sort_values("dt")
                    closes = df["close"].astype(float).tolist()
                    dates = [str(x)[:10] for x in df["dt"].tolist()]
                    idx_meta["dates"] = dates[-1:] if dates else []
                    idx_meta["close"] = closes[-1] if closes else None
                    for name, win in ma_cfg.items():
                        if len(closes) >= win:
                            idx_meta["mavg"][name] = round(sum(closes[-win:]) / win, 2)
                        else:
                            idx_meta["mavg"][name] = None
                    close = idx_meta["close"]
                    ma20 = idx_meta["mavg"].get("ma20")
                    idx_meta["below_ma20"] = bool(
                        close is not None and ma20 is not None and close < ma20
                    )
                    idx_meta["ref_date"] = str(end)[:10]
                summary["market_ma_filter"] = idx_meta
        except Exception as exc:  # pragma: no cover - 均线过滤失败不影响主流程
            logger.warning("大盘均线计算失败: %s", exc)

        # ── 负分分析（做空/回避 决策矩阵）──
        # 研究结论（2024-2026, 612交易日, 328万条）：
        #   做空只做微盘/小盘 + 分数≤-0.15；大盘/超大盘/科创板负分是错杀；
        #   极端负分≤-0.20 微盘最危险（-0.25 → 下跌77.7%）；轻负分>-0.06 无信息。
        #   行业：银行/半导体/元器件抗跌（错杀）；酒店餐饮/渔业/焦炭/酿酒下跌持续（做空首选）。
        try:
            neg_items = [
                it
                for it in signals
                if it.get("fusion_score") is not None and float(it["fusion_score"]) < 0
            ]
            short_candidates: list[dict[str, Any]] = []
            mistake_candidates: list[dict[str, Any]] = []
            extreme_neg: list[dict[str, Any]] = []
            for it in neg_items:
                score = float(it["fusion_score"])
                tier = it.get("market_cap_tier") or "未知"
                # 做空候选：微盘/小盘 + 分数 ≤ -0.15
                if tier in ("微盘", "小盘") and score <= -0.15:
                    short_candidates.append(it)
                # 错杀候选：大盘/超大盘 负分
                if tier in ("大盘", "超大盘"):
                    mistake_candidates.append(it)
                # 极端负分
                if score <= -0.20:
                    extreme_neg.append(it)

            # 负分区间分布
            neg_buckets = {
                "轻负分 (>-0.06)": sum(
                    1 for it in neg_items if float(it["fusion_score"]) > -0.06
                ),
                "中负分 (-0.06~-0.15)": sum(
                    1 for it in neg_items if -0.15 <= float(it["fusion_score"]) <= -0.06
                ),
                "极端负分 (≤-0.15)": sum(
                    1 for it in neg_items if float(it["fusion_score"]) < -0.15
                ),
            }
            neg_by_tier: dict[str, int] = {}
            for it in neg_items:
                tier = it.get("market_cap_tier") or "未知"
                neg_by_tier[tier] = neg_by_tier.get(tier, 0) + 1

            # 负分行业统计（做空 vs 抗跌）
            def _top_industry(fn) -> list[dict[str, Any]]:
                agg: dict[str, dict[str, Any]] = {}
                for it in neg_items:
                    ind = it.get("industry") or "未知"
                    if not ind:
                        continue
                    sc = float(it["fusion_score"])
                    a = agg.setdefault(
                        ind, {"industry": ind, "count": 0, "sum_score": 0.0}
                    )
                    a["count"] += 1
                    a["sum_score"] += sc
                rows = []
                for a in agg.values():
                    rows.append(
                        {
                            "industry": a["industry"],
                            "count": a["count"],
                            "avg_score": round(a["sum_score"] / a["count"], 4),
                        }
                    )
                rows.sort(key=lambda x: x["count"], reverse=True)
                return fn(rows)[:8]

            # 做空首选行业：负分股票最多的行业（下跌持续）
            short_industries = _top_industry(
                lambda rows: sorted(rows, key=lambda x: x["count"], reverse=True)
            )
            # 抗跌行业：银行/半导体/元器件 等负分但实际错杀的
            resistant_industries = [
                r
                for r in _top_industry(lambda rows: rows)
                if r["industry"]
                in ("银行", "半导体", "元件", "光学光电子", "通信设备", "电子")
            ]

            summary["negative_analysis"] = {
                "negative_count": len(neg_items),
                "negative_pct": round(len(neg_items) / max(len(signals), 1) * 100, 1),
                "neg_buckets": neg_buckets,
                "neg_by_tier": neg_by_tier,
                "short_candidates_count": len(short_candidates),
                "short_candidates": [
                    {
                        "symbol": it.get("symbol"),
                        "name": it.get("stock_name"),
                        "score": float(it["fusion_score"]),
                        "tier": it.get("market_cap_tier"),
                        "industry": it.get("industry"),
                    }
                    for it in sorted(
                        short_candidates, key=lambda x: float(x["fusion_score"])
                    )[:10]
                ],
                "mistake_candidates_count": len(mistake_candidates),
                "mistake_candidates": [
                    {
                        "symbol": it.get("symbol"),
                        "name": it.get("stock_name"),
                        "score": float(it["fusion_score"]),
                        "tier": it.get("market_cap_tier"),
                        "industry": it.get("industry"),
                    }
                    for it in sorted(
                        mistake_candidates, key=lambda x: float(x["fusion_score"])
                    )[:10]
                ],
                "extreme_neg_count": len(extreme_neg),
                "short_industries": short_industries,
                "resistant_industries": resistant_industries,
            }
            # 每条信号打负分标签（前端高亮/筛选用）
            short_syms = {str(it.get("symbol")) for it in short_candidates}
            mistake_syms = {str(it.get("symbol")) for it in mistake_candidates}
            extreme_syms = {str(it.get("symbol")) for it in extreme_neg}
            # 抗跌行业（负分但常被错杀）：银行/半导体/元器件/光学光电子/通信设备/电子
            resistant_set = {r["industry"] for r in resistant_industries}
            for it in signals:
                sym = str(it.get("symbol") or "")
                if sym in extreme_syms:
                    it["negative_tag"] = "极端负分"
                elif sym in short_syms:
                    it["negative_tag"] = "做空候选"
                elif sym in mistake_syms:
                    it["negative_tag"] = "错杀候选"
                elif (
                    it.get("fusion_score") is not None and float(it["fusion_score"]) < 0
                ):
                    ind = str(it.get("industry") or "")
                    if ind in resistant_set:
                        it["negative_tag"] = "抗跌行业"
                    else:
                        it["negative_tag"] = "负分"
        except Exception as exc:  # pragma: no cover - 负分分析失败不影响主流程
            logger.warning("负分分析失败: %s", exc)

    payload = {
        "summary": summary,
        "page": 1,
        "page_size": len(signals) or 1,
        "total": len(signals),
        "items": signals,
    }
    _INFER_DETAIL_CACHE[cache_key] = (time.time(), payload)
    return payload


@router.delete("/inference/runs/{run_id}", summary="删除推理运行记录（用户态）")
async def delete_model_inference_run(
    run_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    delete = await model_inference_persistence.delete_run(
        run_id=run_id, tenant_id=tenant_id, user_id=user_id
    )
    if not delete.get("deleted"):
        raise HTTPException(status_code=404, detail="推理批次不存在或已删除")
    _INFER_DETAIL_CACHE.clear()
    return delete


# 模型分数曲线主数据源：模型目录 pred.parquet（训练生成时的全量历史分数序列），
# 不依赖每日推理批次；按「模型文件 + 股票」缓存全量序列，窗口在内存里切片
# （换窗口/换基准日不再重扫 100MB+ 文件）。
_PRED_HIST_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_PRED_HIST_TTL = 600.0
_PRED_HIST_CACHE_MAX = 256
# pred.parquet 路径 / 最后日期（Parquet footer 统计 + mtime 缓存）的唯一实现在
# backend/shared/pred_freshness.py；这里保留旧私有名供本模块与测试使用。
_pred_parquet_path = pred_parquet_path
_pred_last_date = pred_last_date


def _meta_int(meta: dict[str, Any], *keys: str) -> int | None:
    """从 metadata 里取正整数（兼容 jsonb 字符串与数字）。"""
    for key in keys:
        value = meta.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            parsed = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            return parsed
    return None


def _model_metadata(model: dict[str, Any] | None) -> dict[str, Any]:
    meta = (model or {}).get("metadata_json") or {}
    return meta if isinstance(meta, dict) else {}


def _model_horizon(model: dict[str, Any] | None) -> int | None:
    return _meta_int(_model_metadata(model), "target_horizon_days", "target_horizon")


def _model_execution_lag(model: dict[str, Any] | None) -> int:
    meta = _model_metadata(model)
    value = meta.get("execution_lag_days")
    try:
        lag = int(str(value).strip()) if value is not None else 1
    except (TypeError, ValueError):
        lag = 1
    return max(0, lag)


def _model_target_mode(model: dict[str, Any] | None) -> str | None:
    meta = _model_metadata(model)
    value = meta.get("target_mode")
    return str(value).strip().lower() if value else None


def _model_dropdown_item(
    model: dict[str, Any], *, include_last_date: bool = True
) -> dict[str, Any]:
    """模型下拉/曲线元数据：名称 + 周期 + 产物可用性 + 新鲜度。

    前端必须能区分「模型没训练好」与「界面漏了」：``has_pred`` 为 False 的
    模型仍列出，但置灰并给出原因；``pred_last_date`` 过期时显性提示。

    ``include_last_date`` 默认 True：Parquet footer 统计是毫秒级；统计缺失的
    文件才回退 DuckDB 全列 max。``pred_mtime`` 仍保留，供前端在精确日期缺失时
    显示「文件时间」近似值。
    """
    meta = _model_metadata(model)
    storage_path = str(model.get("storage_path") or "").strip()
    pred_path = _pred_parquet_path(storage_path) if storage_path else None
    pred_last = (
        _pred_last_date(storage_path)
        if include_last_date and pred_path is not None
        else None
    )
    pred_mtime: str | None = None
    if pred_path is not None:
        try:
            pred_mtime = (
                datetime.fromtimestamp(pred_path.stat().st_mtime).date().isoformat()
            )
        except OSError:
            pred_mtime = None
    return {
        "model_id": str(model.get("model_id") or ""),
        "display_name": meta.get("display_name")
        or meta.get("model_name")
        or str(model.get("model_id") or ""),
        "is_default": bool(model.get("is_default")),
        "train_start": str(meta.get("train_start") or "")[:10],
        "train_end": str(meta.get("train_end") or "")[:10],
        "horizon": _model_horizon(model),
        "target_mode": _model_target_mode(model),
        "execution_lag_days": _model_execution_lag(model),
        "has_pred": pred_path is not None,
        "pred_last_date": pred_last,
        "pred_mtime": pred_mtime,
        "asset_gaps": model_asset_gaps(storage_path)
        if storage_path
        else ["注册表无 storage_path"],
    }


def _read_stock_pred_history(
    storage_path: str,
    sym_key: str,
    cutoff: date,
    model_id: str,
    anchor: date | None = None,
    ticker_mode: bool = False,
    include_rank: bool = False,
) -> list[dict[str, Any]]:
    """从模型目录 pred.parquet 读取该股历史分数时序（可按需含每日截面排名）。

    兼容多种列名（pred/fusion_score/score、trade_date/date/datetime、
    symbol/instrument 前缀/后缀/小写式均可）；无文件或读取失败返回 []。
    cutoff/anchor 在内存里切片（缓存的是「模型 + 股票」全量序列），
    换窗口不会重扫文件。

    symbol 匹配按市场分派：ticker_mode=False（CN）按数字段匹配（SH600519/600519.SH/
    sh600519 归一为 600519）；ticker_mode=True（US/HK）按去非字母数字后的整串匹配
    （BRK.B 与 BRK-B 同一只）—— 纯字母 ticker 用数字段会变成空串匹配不到任何行。

    include_rank=True 时额外计算每日截面排名；默认关闭——图表不需要它，
    而全窗口 RANK() 会把一次单股查询放大成全市场窗口函数。
    """
    import time as _time

    parquet_file = _pred_parquet_path(storage_path)
    if parquet_file is None:
        return []
    try:
        mtime = parquet_file.stat().st_mtime
    except OSError:
        return []

    cache_key = (
        f"{parquet_file}|{mtime}|{'tk' if ticker_mode else 'cn'}:{sym_key}"
        f"|{'rank' if include_rank else 'plain'}"
    )
    hit = _PRED_HIST_CACHE.get(cache_key)
    if hit and _time.time() - hit[0] < _PRED_HIST_TTL:
        all_items = hit[1]
    else:
        all_items = []
        try:
            import duckdb

            escaped = str(parquet_file).replace("'", "''")
            con = duckdb.connect()
            try:
                cols = [
                    r[0]
                    for r in con.execute(
                        f"SELECT * FROM read_parquet('{escaped}') LIMIT 0"
                    ).description
                ]
                score_col = next(
                    (c for c in ("pred", "fusion_score", "score") if c in cols), None
                )
                date_col = next(
                    (c for c in ("trade_date", "date", "datetime") if c in cols), None
                )
                sym_col = next((c for c in ("symbol", "instrument") if c in cols), None)
                if score_col and date_col and sym_col:
                    # 先全市场截面算 RANK 再过滤该股（过滤在窗口前做会使排名恒为 1）。
                    # 排名口径与 A 套（engine_signal_scores）对齐：剔除 B 股（SH900/SZ200）、
                    # 北交所（BJ）、指数（SH000/SZ399），两套数据源切换时排名不再跳变。
                    # 注意这些前缀剔除是 CN 专属规则：美股有真 ticker「BJ」，非 CN 一律不套。
                    if ticker_mode:
                        key_expr = (
                            f"regexp_replace(UPPER(CAST({sym_col} AS VARCHAR)),"
                            " '[^A-Z0-9]', '', 'g')"
                        )
                        excl = ""
                    else:
                        # regexp_extract 抽连续数字段，兼容 SH600000/600000.SH/sh600000
                        # （注：duckdb 的 regexp_replace 默认只替换首个匹配，不能用于去前缀）
                        key_expr = (
                            f"regexp_extract(CAST({sym_col} AS VARCHAR), '[0-9]+', 0)"
                        )
                        excl = f"""
                              AND NOT (
                                  UPPER(CAST({sym_col} AS VARCHAR)) LIKE 'SH000%'
                                  OR UPPER(CAST({sym_col} AS VARCHAR)) LIKE 'SZ399%'
                                  OR UPPER(CAST({sym_col} AS VARCHAR)) LIKE 'SH900%'
                                  OR UPPER(CAST({sym_col} AS VARCHAR)) LIKE 'SZ200%'
                                  OR UPPER(CAST({sym_col} AS VARCHAR)) LIKE 'BJ%'
                              )"""
                    if include_rank:
                        rows = con.execute(
                            f"""
                            WITH d AS (
                                SELECT CAST({date_col} AS DATE) AS td,
                                       CAST({score_col} AS DOUBLE) AS sc,
                                       {key_expr} AS sym_key,
                                       RANK() OVER (PARTITION BY CAST({date_col} AS DATE)
                                                    ORDER BY CAST({score_col} AS DOUBLE) DESC) AS rk,
                                       COUNT(*) OVER (PARTITION BY CAST({date_col} AS DATE)) AS tot
                                FROM read_parquet('{escaped}')
                                WHERE CAST({score_col} AS DOUBLE) IS NOT NULL
                                  {excl}
                            )
                            SELECT td, sc, rk, tot FROM d
                            WHERE sym_key = ? ORDER BY td DESC
                            """,
                            [sym_key],
                        ).fetchall()
                    else:
                        rows = con.execute(
                            f"""
                            SELECT CAST({date_col} AS DATE) AS td,
                                   CAST({score_col} AS DOUBLE) AS sc
                            FROM read_parquet('{escaped}')
                            WHERE CAST({score_col} AS DOUBLE) IS NOT NULL
                              AND {key_expr} = ?
                              {excl}
                            ORDER BY td DESC
                            """,
                            [sym_key],
                        ).fetchall()
                    all_items = [
                        {
                            "trade_date": str(r[0])[:10],
                            "fusion_score": float(r[1]),
                            "signal_side": None,
                            "score_rank": int(r[2])
                            if include_rank and len(r) > 2
                            else None,
                            "total_in_market": int(r[3])
                            if include_rank and len(r) > 3
                            else None,
                            "run_id": "",
                            "created_at": None,
                            "data_trade_date": None,
                            "signal_model_id": model_id,
                            "source": "pred_parquet",
                        }
                        for r in rows
                    ]
            finally:
                try:
                    con.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "读取模型 pred.parquet 分数历史失败 %s: %s", parquet_file, exc
            )
            all_items = []

        if len(_PRED_HIST_CACHE) >= _PRED_HIST_CACHE_MAX:
            # 简单 LRU：过期项先删，仍满则整体清空（与旧行为一致的兜底）。
            now = _time.time()
            stale = [
                k
                for k, (at, _) in _PRED_HIST_CACHE.items()
                if now - at >= _PRED_HIST_TTL
            ]
            for k in stale:
                _PRED_HIST_CACHE.pop(k, None)
            if len(_PRED_HIST_CACHE) >= _PRED_HIST_CACHE_MAX:
                _PRED_HIST_CACHE.clear()
        _PRED_HIST_CACHE[cache_key] = (_time.time(), all_items)

    # 窗口在内存里切片：缓存的是该股全量序列，换 cutoff/anchor 不再扫文件。
    start = cutoff.isoformat()
    stop = anchor.isoformat() if anchor else None
    sliced = [
        item
        for item in all_items
        if item["trade_date"] >= start and (stop is None or item["trade_date"] <= stop)
    ]
    # 同一裸码可能以多种写法（600519.SH / SH600519）同时出现在 pred.parquet，
    # 按日去重（保留倒序里的第一条），避免图上同一天两个点。
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in sliced:
        d = item["trade_date"]
        if d in seen:
            continue
        seen.add(d)
        out.append(item)
    return out


async def _load_stock_pred_history(
    *,
    tenant_id: str,
    user_id: str,
    model_id: str | None,
    sym: str,
    cutoff: date,
    anchor: date | None = None,
    market: str | None = None,
    include_rank: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """读模型目录 pred.parquet 的全量历史分数序列。

    model_id 为空时取用户设置的默认模型（个股终端下方分数曲线就是此路径，只展默认模型）；
    仅推理批次详情页等明确指定模型的调用方会传 model_id。
    market 决定 symbol 匹配口径（CN 数字段 / 非 CN 整串 ticker）与默认模型的市场过滤。
    Returns (items, model)；模型缺失/无文件/读空时 items 为 []，调用方回退 engine_signal_scores。
    """
    try:
        if model_id:
            model = await model_registry_service.get_model(
                tenant_id=tenant_id, user_id=user_id, model_id=model_id
            )
        else:
            # 默认模型按市场过滤：不过滤会把 A 股默认模型的 pred.parquet 拿去匹配美股 ticker
            # （读空后曲线只剩信号表，个股终端换市场时表现为分数曲线消失）
            model = await model_registry_service.get_default_model(
                tenant_id=tenant_id, user_id=user_id, market=market
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("分数曲线模型解析失败: %s", exc)
        return [], None

    storage_path = str((model or {}).get("storage_path") or "").strip()
    if not model or not storage_path:
        return [], None

    # symbol 匹配按市场分派：非 CN（US ticker / HK 4-5 位.HK）按整串匹配，
    # 数字裁剪对 AAPL 这类 ticker 会得到空串 → pred.parquet 一行都读不到（曲线只剩信号表 1 个点）。
    if market and str(market).upper() != "CN":
        sym_key = re.sub(r"[^A-Z0-9]", "", str(sym or "").upper())
        ticker_mode = True
    else:
        sym_key = re.sub(r"[^0-9]", "", sym)
        ticker_mode = False
    if not sym_key:
        return [], None
    items = await asyncio.to_thread(
        _read_stock_pred_history,
        storage_path,
        sym_key,
        cutoff,
        str(model.get("model_id") or ""),
        anchor,
        ticker_mode,
        include_rank,
    )
    return (items or []), model


@router.get(
    "/inference/stock/{symbol}/history", summary="查询单只股票历史推理分数（用户态）"
)
async def get_stock_inference_history(
    symbol: str,
    days: int = Query(180, ge=7, le=7300, description="回溯天数"),
    model_id: str | None = Query(
        None, description="按模型过滤，缺省返回所有模型的最新批次"
    ),
    end_date: str | None = Query(
        None,
        description="窗口终点YYYY-MM-DD（含当日），缺省今日；个股推理下方30天曲线以基准日为终点，保证与上方K线重叠",
    ),
    market: str | None = Query(
        None, description="模型列表市场过滤（CN/HK/US）；缺省按 symbol 形态推断"
    ),
    include_rank: bool = Query(
        False,
        description="是否计算每日截面排名；默认关闭（图表不需要，且全窗口 RANK 很重）",
    ),
    include_models: bool = Query(
        True,
        description="是否返回模型下拉列表；多模型小卡可传 false 减少 100+ 模型元数据的重复传输",
    ),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """返回某只股票的历史模型分数（供 K 线下方分数曲线叠加）。

    主数据源为模型目录的 pred.parquet（训练生成的全量历史分数），不受每日推理批次影响；
    model_id 为空时取用户默认模型（个股终端下方曲线），显式传 model_id 时取该模型（推理批次详情）。
    无 pred.parquet 时才回退 engine_signal_scores 批次（按交易日去重取最新批次）。
    end_date 指定时窗口为 [end_date-days, end_date]，否则为 [今日-days, 今日]。
    """
    tenant_id, user_id = _owner_scope(current_user)
    _t0 = time.perf_counter()
    from datetime import timedelta as _td
    from backend.shared.stock_utils import StockCodeUtil

    sym = str(symbol).strip().upper()
    # 有效市场：显式 market 优先，否则按 symbol 形态推断（推断不出为 None，保持旧行为不过滤）。
    # 同时决定 pred.parquet 的 symbol 匹配口径与默认模型的市场过滤，故在取数前解析一次。
    eff_market = (
        str(market).upper().strip() if market else StockCodeUtil.detect_market(sym)
    )
    try:
        anchor = date.fromisoformat(str(end_date)[:10]) if end_date else date.today()
    except (ValueError, TypeError):
        anchor = date.today()
    cutoff = anchor - _td(days=days)

    # 归一化 symbol：兼容纯数字 / SH前缀 / suffix 三种格式。
    # 港股必须先归到 4 位 + .HK：pred.parquet 的 symbol 列就是该形态（实测
    # `2057.HK`），而 `_load_stock_pred_history` 对非 CN 按「去非字母数字后整串」
    # 匹配，裸码 `2057` 得到 key `2057`、库里是 `2057HK` → 分数曲线静默 0 点；
    # 5 位 `00700` 更会因前导零得到 `00700` 与库里 `0700HK` 也不同键。
    if eff_market == "HK":
        sym = norm = StockCodeUtil.to_hk_suffix(sym)
    else:
        norm = sym
        if "." not in norm and not norm.startswith(("SH", "SZ", "BJ")):
            norm = StockCodeUtil.to_suffix(norm)

    params: dict[str, Any] = {
        "cutoff": cutoff,
        "tenant_id": tenant_id,
        "user_id": user_id,
    }
    # symbol 多口径匹配：engine_signal_scores.symbol 约定为纯数字（600519），
    # 但调用方常传后缀式（600519.SH）/前缀式（SH600519），单等值匹配会静默查空。
    # 用 ANY(变体数组) 保持索引可用（research 侧同理）。
    try:
        _sym_variants = {
            sym,
            StockCodeUtil.to_prefix(sym),
            StockCodeUtil.to_suffix(sym),
            re.sub(r"[^0-9]", "", sym),
        }
        _sym_variants |= {s.lower() for s in list(_sym_variants)}
        _sym_variants = {s for s in _sym_variants if s}
    except Exception:  # noqa: BLE001
        _sym_variants = {sym}
    params["syms"] = sorted(_sym_variants)
    # model_id 可能是 run_id（共识行 run_model_id 缺失时前端回退用 run_id 展示，
    # 如 "Run 20260831 6F803500"）：先解析为真实 model_id；解析不出（垃圾输入
    # 或 run 无模型关联）则退化为不过滤，走全模型最新批次曲线兜底，避免小卡空白。
    resolved_model_id: str | None = model_id
    if model_id:
        try:
            async with get_session(read_only=True) as _rs:
                _mid = await _rs.execute(
                    text(
                        "SELECT model_id FROM qm_model_inference_runs WHERE run_id = :r LIMIT 1"
                    ),
                    {"r": model_id},
                )
                _found = str(_mid.scalar() or "").strip()
                if _found:
                    resolved_model_id = _found
        except Exception:  # noqa: BLE001
            pass
    model_filter_sql = ""
    if resolved_model_id:
        # 仅当确认为注册模型时才过滤；否则（run_id 无关联/非法输入）不过滤兜底。
        try:
            from backend.shared.model_registry import model_registry_service as _mrs

            _m = await _mrs.get_model(
                tenant_id=tenant_id, user_id=user_id, model_id=resolved_model_id
            )
        except Exception:  # noqa: BLE001
            _m = None
        if _m:
            model_filter_sql = "AND e.run_id IN (SELECT run_id FROM qm_model_inference_runs WHERE model_id = :model_id)"
            params["model_id"] = resolved_model_id
        else:
            resolved_model_id = None

    # 先读 pred.parquet（主数据源）：读到了就完全不需要扫信号表。
    # 旧实现先跑 0.4-0.6s 的 engine_signal_scores SQL，pred 非空时又把结果整段丢弃；
    # pred 行本来就不带 signal_side/rank（前端信号三角同样为空），跳过不改变语义。
    pred_items, pred_model = await _load_stock_pred_history(
        tenant_id=tenant_id,
        user_id=user_id,
        model_id=resolved_model_id,
        sym=sym,
        cutoff=cutoff,
        anchor=anchor,
        market=eff_market,
        include_rank=include_rank,
    )

    items: list[dict[str, Any]] = pred_items
    if not pred_items:
        # 性能：先用 (tenant_id, symbol, trade_date) 索引取该股每日最新一条（毫秒级），
        # 排名用相关子查询只统计所在 run 内的行（idx_ess_run_id），避免对全市场做窗口函数
        # （旧写法 CTE 对所有股票 RANK() 后才过滤 symbol，500 天要 20s，现 ~0.6s）。
        # 排名仍在同一批 run 内计算：同一天多个 run 各自内部排名，取最新批次那条。
        # 有 end_date（个股推理以基准日为终点）时加 trade_date 上限，保证与上方K线重叠。
        end_filter = "AND e.trade_date <= :anchor" if end_date else ""
        if end_date:
            params["anchor"] = anchor
        async with get_session(read_only=True) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            f"""
                        WITH mine AS (
                            SELECT DISTINCT ON (e.trade_date)
                                   e.trade_date, e.run_id, e.fusion_score, e.signal_side, e.created_at
                            FROM engine_signal_scores e
                            WHERE e.symbol = ANY(:syms)
                              AND e.trade_date >= :cutoff
                              {end_filter}
                              AND e.tenant_id = :tenant_id AND e.user_id = :user_id
                              {model_filter_sql}
                            ORDER BY e.trade_date, e.created_at DESC
                        )
                        SELECT m.trade_date, m.fusion_score, m.signal_side,
                               (SELECT COUNT(*) + 1 FROM engine_signal_scores e2
                                WHERE e2.run_id = m.run_id
                                  AND e2.tenant_id = :tenant_id AND e2.user_id = :user_id
                                  AND e2.fusion_score > m.fusion_score) AS score_rank,
                               m.run_id, m.created_at, r.data_trade_date, r.model_id AS signal_model_id
                        FROM mine m
                        LEFT JOIN qm_model_inference_runs r ON r.run_id = m.run_id
                        ORDER BY m.trade_date DESC
                        """
                        ),
                        params,
                    )
                )
                .mappings()
                .all()
            )

        # 按交易日去重（同一天多批次只取最新 created_at 的一条）
        by_date: dict[str, dict[str, Any]] = {}
        for row in rows:
            # 日期口径统一为数据日 T（与 pred.parquet 一致）：engine_signal_scores
            # .trade_date 是信号生效日 T+1，run 记录里的 data_trade_date 才是 T。
            # 两套数据源切换（pred.parquet 主源 ↔ 批次回退）时曲线不再错位一天。
            d = str(row.get("data_trade_date") or row["trade_date"])[:10]
            if d not in by_date:
                by_date[d] = dict(row)
                by_date[d]["trade_date"] = d
                if by_date[d].get("data_trade_date") is not None:
                    by_date[d]["data_trade_date"] = str(by_date[d]["data_trade_date"])
                if by_date[d].get("created_at") is not None:
                    by_date[d]["created_at"] = by_date[d]["created_at"].isoformat()

        items = sorted(by_date.values(), key=lambda x: x["trade_date"], reverse=True)

    # 附带股票名称/板块/行业（从 stocks 表）
    stock_meta: dict[str, Any] = {}
    try:
        async with get_session(read_only=True) as s2:
            r2 = (
                (
                    await s2.execute(
                        text(
                            "SELECT name, industry, sector FROM stocks WHERE symbol = :sym"
                        ),
                        {"sym": norm},
                    )
                )
                .mappings()
                .first()
            )
        if r2:
            stock_meta = dict(r2)
    except Exception:  # pragma: no cover
        pass

    # 板块：按代码前缀（A股5大板块 + 北交所）
    code = re.sub(r"[^0-9]", "", sym)
    if code.startswith("688"):
        board = "科创板"
    elif code.startswith("30"):
        board = "创业板"
    elif code.startswith(("002", "003")):
        board = "中小板"
    elif code.startswith(("000", "001")):
        board = "深主板"
    elif code.startswith("60"):
        board = "沪主板"
    elif code.startswith(("4", "8", "9")):
        board = "北交所"
    else:
        board = "其他"

    # 曲线模型下拉：返回该用户全部可用模型（供个股终端切换），而非仅当前分数对应的单一模型。
    # 每个选项带 horizon / target_mode / has_pred / pred_last_date —— 前端据此
    # 显示「T+N」「无 pred 产物」「最后分数日」，并置灰不可用项。
    models: list[dict[str, Any]] = []
    try:
        from backend.shared.model_registry import model_registry_service

        all_models = await model_registry_service.list_models(
            tenant_id=tenant_id,
            user_id=user_id,
            # 模型下拉必须按市场过滤：不过滤会把 A 股/港股/美股模型混在一起
            # （个股终端右上角模型选择器的现象）。显式 market 优先，否则按
            # symbol 形态推断；推断不出（None）则保持旧行为不过滤。
            market=eff_market,
        )
        models = [_model_dropdown_item(m) for m in all_models]
    except Exception as _e:
        logger.debug(f"加载模型列表失败，回退单模型: {_e}")
    # 若用户暂无模型记录（历史数据），回退到单模型兜底
    if not models and pred_model:
        models = [_model_dropdown_item(pred_model)]
    # 多模型小卡只要分数，不需要下拉列表：省掉 100+ 条模型元数据的重复传输。
    if not include_models:
        models = []

    # 当前分数对应的模型：pred 主源直接是 pred_model；回退批次时按显式 model_id
    # 或默认模型解析。解析不到就只回分数，不编造模型元数据。
    chosen_model: dict[str, Any] | None = pred_model
    if chosen_model is None and resolved_model_id:
        try:
            from backend.shared.model_registry import model_registry_service as _mrs

            chosen_model = await _mrs.get_model(
                tenant_id=tenant_id, user_id=user_id, model_id=resolved_model_id
            )
        except Exception:  # noqa: BLE001
            chosen_model = None
    model_meta = (
        _model_dropdown_item(chosen_model, include_last_date=True)
        if chosen_model
        else None
    )
    # 把选中模型的精确 pred_last_date 合并进下拉列表；其余模型保留 pred_mtime
    # 近似值（避免为 100+ 个模型逐个扫 parquet）。
    if model_meta and include_models:
        for idx, item in enumerate(models):
            if item.get("model_id") == model_meta.get("model_id"):
                models[idx] = model_meta
                break
        else:
            models.insert(0, model_meta)
    # 下拉排序：默认模型 → 有 pred 产物 → 产物文件更新。两级稳定排序，
    # 组内保持 pred_mtime 倒序；无产物的模型排最后但仍然可见（可解释）。
    models.sort(key=lambda m: m.get("pred_mtime") or "", reverse=True)
    models.sort(
        key=lambda m: (
            0 if m.get("is_default") else 1,
            0 if m.get("has_pred") else 1,
        )
    )

    # T+N 窗口（唯一口径 = backend/shared/score_window.py）：
    # 锚点 = 最后一条真实分数日（不是今天）；过期只标 stale_days，不假装是今日预测。
    last_score_date = str(items[0]["trade_date"])[:10] if items else None
    window: dict[str, Any] | None = None
    window_warning: str | None = None
    target_map: dict[date, date | None] = {}
    if items and chosen_model is not None:
        horizon = _model_horizon(chosen_model)
        lag = _model_execution_lag(chosen_model)
        if horizon is None:
            window_warning = "模型未记录 target_horizon_days，无法计算 T+N 窗口"
        else:
            try:
                dates = [date.fromisoformat(str(it["trade_date"])[:10]) for it in items]
                target_map = label_targets_bulk(eff_market or "CN", dates, horizon, lag)
                lw = label_window(
                    eff_market or "CN",
                    date.fromisoformat(str(last_score_date)),
                    horizon,
                    lag,
                )
                window = {
                    "data_date": lw.data_date.isoformat(),
                    "entry_date": lw.entry_date.isoformat(),
                    "target_date": lw.target_date.isoformat(),
                    "horizon": lw.horizon,
                    "execution_lag_days": lw.execution_lag_days,
                    "window_dates": [d.isoformat() for d in lw.window_dates],
                }
            except (CalendarUnavailable, ValueError) as exc:
                window_warning = f"交易日历不可用，未生成 T+N 窗口：{exc}"
    for item in items:
        try:
            d = date.fromisoformat(str(item["trade_date"])[:10])
            target = target_map.get(d)
            item["target_date"] = target.isoformat() if target else None
        except (KeyError, TypeError, ValueError):
            item["target_date"] = None

    stale_days: int | None = None
    if last_score_date:
        try:
            stale_days = (date.today() - date.fromisoformat(last_score_date)).days
        except ValueError:
            stale_days = None

    logger.info(
        "score-series symbol=%s model=%s rows=%d source=%s models=%d window=%s elapsed_ms=%.1f",
        sym,
        (model_meta or {}).get("model_id"),
        len(items),
        "pred_parquet" if pred_items else "inference_runs",
        len(models),
        bool(window),
        (time.perf_counter() - _t0) * 1000,
    )

    return {
        "symbol": sym,
        "normalized_symbol": norm,
        "name": stock_meta.get("name") or "",
        "industry": stock_meta.get("industry") or "",
        "board": board,
        "total": len(items),
        "items": items,
        "models": models,
        "model": model_meta,
        "window": window,
        "window_warning": window_warning,
        "last_score_date": last_score_date,
        "stale_days": stale_days,
        "score_source": "pred_parquet" if pred_items else "inference_runs",
        "source": "pred_parquet" if pred_items else "signal_scores",
    }


@router.get(
    "/inference/stock/{symbol}/score-series",
    summary="查询单只股票的历史推理分数与 T+N 窗口（用户态）",
)
async def get_stock_score_series(
    symbol: str,
    days: int = Query(180, ge=7, le=7300, description="回溯天数"),
    model_id: str | None = Query(None, description="按模型过滤；缺省取用户默认模型"),
    end_date: str | None = Query(
        None, description="窗口终点 YYYY-MM-DD（含当日），单票研判用它防前视"
    ),
    market: str | None = Query(None, description="市场过滤（CN/HK/US）"),
    include_rank: bool = Query(False, description="是否计算每日截面排名"),
    include_models: bool = Query(True, description="是否返回模型下拉列表"),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    """`/history` 的语义化别名：响应额外带 model/window/last_score_date/stale_days。

    两个路径共用同一实现，新增字段全部是增量的；旧调用方不受影响。
    """
    return await get_stock_inference_history(
        symbol=symbol,
        days=days,
        model_id=model_id,
        end_date=end_date,
        market=market,
        include_rank=include_rank,
        include_models=include_models,
        current_user=current_user,
    )


@router.get("/inference/settings/{model_id}", summary="获取模型自动推理设置（用户态）")
async def get_model_inference_settings(
    model_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    settings = await model_inference_persistence.get_settings(
        tenant_id=tenant_id,
        user_id=user_id,
        model_id=model_id,
    )
    if settings.get("last_run_json") and not settings.get("last_run"):
        settings["last_run"] = settings["last_run_json"]
    settings["next_run"] = (
        _render_next_run(settings.get("next_run_at"))
        if settings.get("next_run_at")
        else settings.get("next_run")
    )
    return settings


def _read_latest_run_id_from_redis(latest_key: str) -> str:
    """双读最新推理 run_id：哨兵 Redis + 独立 stream Redis，任意命中即返回。

    与 EngineSignalStreamPublisher.mark_latest_run() 双写对应，避免
    SIGNAL_STREAM_REDIS_HOST 分裂导致的调度台空白。
    """
    # 1) 哨兵 Redis（api 默认）
    try:
        sentinel = get_redis_sentinel_client()
        val = sentinel.get(latest_key)
        if val:
            decoded = (
                val.decode("utf-8") if isinstance(val, (bytes, bytearray)) else str(val)
            )
            if decoded.strip():
                return decoded.strip()
    except Exception as exc:
        logger.debug("读取哨兵 Redis latest 失败: %s", exc)

    # 2) 独立 stream Redis（与 engine 写入侧一致）
    stream_host = str(os.getenv("SIGNAL_STREAM_REDIS_HOST", "")).strip()
    if stream_host:
        try:
            from redis import Redis as _Redis  # noqa: PLC0415

            stream_client = _Redis(
                host=stream_host,
                port=int(os.getenv("SIGNAL_STREAM_REDIS_PORT", "6379")),
                db=int(os.getenv("SIGNAL_STREAM_REDIS_DB", "0")),
                password=os.getenv("SIGNAL_STREAM_REDIS_PASSWORD") or None,
                decode_responses=False,
                socket_timeout=2.0,
                socket_connect_timeout=2.0,
            )
            val2 = stream_client.get(latest_key)
            if val2:
                decoded2 = (
                    val2.decode("utf-8")
                    if isinstance(val2, (bytes, bytearray))
                    else str(val2)
                )
                if decoded2.strip():
                    return decoded2.strip()
        except Exception as exc:
            logger.debug("读取 stream Redis latest 失败: %s", exc)
    return ""


async def _fallback_latest_run_from_db(
    tenant_id: str, user_id: str
) -> dict[str, Any] | None:
    """Redis 缺失/TTL 过期时，从 DB 回退最新 completed 推理批次。

    模拟交易调度台必须始终能回显“最新可用推理”，不能因 Redis 丢失就空白。
    """
    try:
        # 复用 list_runs 的 per-date 去重口径，取最新一天且 signals_count 最大的批次
        res = await model_inference_persistence.list_runs(
            tenant_id=tenant_id,
            user_id=user_id,
            status="completed",
            page=1,
            page_size=1,
        )
        items = res.get("items") or []
        if items:
            return items[0]
    except Exception as exc:
        logger.warning("DB 回退查询最新推理失败: %s", exc)
    # 兜底：直接查 qm_model_inference_runs 最近一条 completed（不按去重）
    try:
        async with get_session(read_only=True) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT * FROM qm_model_inference_runs
                        WHERE tenant_id = :tenant_id AND user_id = :user_id AND status = 'completed'
                        ORDER BY prediction_trade_date DESC, created_at DESC
                        LIMIT 1
                        """
                        ),
                        {"tenant_id": tenant_id, "user_id": user_id},
                    )
                )
                .mappings()
                .first()
            )
            if row:
                # 复用 persistence 的行转换，避免时区/日期格式漂移
                from backend.services.engine.services.model_inference_persistence import (
                    model_inference_persistence as _p,
                )

                return _p._row_to_run(dict(row))
    except Exception as exc:
        logger.warning("DB 直查最新推理回退失败: %s", exc)
    return None


@router.get("/inference/latest", summary="获取当前生效推理批次（用户态）")
async def get_model_inference_latest(
    model_id: str | None = Query(
        None, description="模型ID，可选，用于检查是否与当前生效模型匹配"
    ),
    per_model: bool = Query(
        False,
        description="true=返回该模型自己最近一个已完成批次（资讯中心切模型用）；"
        "false=返回交易侧当前生效批次",
    ),
    current_user: dict = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    latest_key = f"qm:signal:latest:{tenant_id}:{user_id}"
    latest_run_id = _read_latest_run_id_from_redis(latest_key)

    run: dict[str, Any] | None = None
    if per_model and model_id:
        # 指定模型时以该模型最近一个已完成批次为准。Redis 键是全局「当前生效」，
        # 直接拿它会把所有模型都指到同一个 run —— 切模型后榜单/截面不动的根因。
        page = await model_inference_persistence.list_runs(
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=model_id,
            status="completed",
            page=1,
            page_size=1,
        )
        items = page.get("items") or []
        if items:
            latest_run_id = str(items[0].get("run_id") or "")
            run = (
                await model_inference_persistence.get_run(
                    run_id=latest_run_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                )
                or items[0]
            )
    elif latest_run_id:
        run = await model_inference_persistence.get_run(
            run_id=latest_run_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )
        # Redis 指向的 run 可能已被清理/过期，自动回退 DB
        if not run:
            logger.warning(
                "Redis 指向的 run_id 不存在，已自动回退 DB: key=%s run_id=%s",
                latest_key,
                latest_run_id,
            )
            run = await _fallback_latest_run_from_db(tenant_id, user_id)
            if run:
                latest_run_id = str(run.get("run_id") or "")
                # 顺手回补 Redis，避免下次仍 miss
                try:
                    get_redis_sentinel_client().set(latest_key, latest_run_id, ex=86400)
                except Exception:
                    pass
    else:
        # Redis 完全缺失/TTL 过期 -> DB 回退，保证调度台不空白
        run = await _fallback_latest_run_from_db(tenant_id, user_id)
        if run:
            latest_run_id = str(run.get("run_id") or "")
            try:
                get_redis_sentinel_client().set(latest_key, latest_run_id, ex=86400)
            except Exception:
                pass
            # 同步到独立 stream Redis（如有）
            stream_host = str(os.getenv("SIGNAL_STREAM_REDIS_HOST", "")).strip()
            if stream_host:
                try:
                    from redis import Redis as _Redis  # noqa: PLC0415

                    _rc = _Redis(
                        host=stream_host,
                        port=int(os.getenv("SIGNAL_STREAM_REDIS_PORT", "6379")),
                        db=int(os.getenv("SIGNAL_STREAM_REDIS_DB", "0")),
                        password=os.getenv("SIGNAL_STREAM_REDIS_PASSWORD") or None,
                        decode_responses=False,
                    )
                    _rc.set(latest_key, latest_run_id, ex=86400)
                except Exception:
                    pass

    if not run:
        return {
            "latest_key": latest_key,
            # 指定模型且该模型无已完成批次时，绝不回落到全局 run_id：
            # 否则前端会拿别的市场/别的模型的批次渲染，误报「批次不是本市场标的」。
            "run_id": "" if (per_model and model_id) else (latest_run_id or ""),
            "model_id": str(model_id or "") if per_model else "",
            "prediction_trade_date": "",
            "target_date": "",
            "status": "",
            "updated_at": "",
            "matched_model": False if model_id else None,
        }

    target_date = str(run.get("prediction_trade_date") or run.get("target_date") or "")
    latest_model_id = str(run.get("model_id") or "")
    matched_model = None if not model_id else (str(model_id) == latest_model_id)
    return {
        "latest_key": latest_key,
        "run_id": str(run.get("run_id") or latest_run_id),
        "model_id": latest_model_id,
        "prediction_trade_date": target_date,
        "target_date": target_date,
        "status": str(run.get("status") or ""),
        "updated_at": str(run.get("updated_at") or run.get("created_at") or ""),
        "matched_model": matched_model,
    }


@router.put("/inference/settings/{model_id}", summary="更新模型自动推理设置（用户态）")
async def update_model_inference_settings(
    model_id: str,
    payload: InferenceSettingsRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    tenant_id, user_id = _owner_scope(current_user)
    if payload.schedule_time is not None:
        raw = str(payload.schedule_time).strip()
        if raw and not re.match(r"^\d{2}:\d{2}$", raw):
            raise HTTPException(status_code=422, detail="schedule_time 格式应为 HH:MM")
    return await model_inference_persistence.update_settings(
        tenant_id=tenant_id,
        user_id=user_id,
        model_id=model_id,
        enabled=bool(payload.enabled),
        schedule_time=payload.schedule_time,
    )


@router.post(
    "/training-runs/{run_id}/complete", summary="训练完成回调（用户态内部接口）"
)
async def training_complete_callback(
    run_id: str,
    result: dict[str, Any],
    x_internal_call_secret: str = Header(default="", alias="X-Internal-Call-Secret"),
):
    return await complete_training_run(run_id, result, x_internal_call_secret)
