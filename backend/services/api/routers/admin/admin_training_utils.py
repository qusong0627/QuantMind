import asyncio
import json
import logging
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from docker import DockerClient
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, text

from backend.services.api.routers.admin.db import TrainingJobRecord
from backend.services.api.training_explain import normalize_explain
from backend.services.api.user_app.middleware.auth import require_admin
from backend.services.engine.training.orchestrator_base import (
    get_orchestrator,
    REGISTRY,
    attach_singleflight_release,
    supervised_launch,
)
from backend.services.engine.training.local_docker_orchestrator import LocalDockerOrchestrator
from backend.services.engine.training.training_log_stream import TrainingRunLogStream
from backend.services.engine.data_platform.quantdb_factor_reader import (
    QuantDBFactorReader,
    split_features_by_availability,
    split_qualified_source,
)
from backend.shared.database_manager_v2 import get_session
from backend.shared.model_registry import model_registry_service
from backend.shared.host_path_guard import validate_host_project_path
from backend.shared.training.preprocessing_request import normalize_preprocessing_cfg
from backend.shared.training.request import (
    ALLOWED_TARGET_MODE as _ALLOWED_TARGET_MODE,
    clamp_int as _clamp_int,
    coerce_float as _coerce_float,
    parse_date as _parse_date,
    resolve_market as _resolve_market,
)

router = APIRouter(dependencies=[Depends(require_admin)])  # 路由器级认证兜底
logger = logging.getLogger(__name__)
_FEATURE_CATALOG_FALLBACK = Path(os.getcwd()) / "config" / "features" / "model_training_feature_catalog_v1.json"
# NOTE：_TREE/_DL 类型集合已删除，唯一来源为 backend.shared.training.request.ALLOWED_MODEL_TYPES
#（此前两处各一份，hybrid 剔除时曾漏改——单源杜绝此类漂移）。
# 市场 → exchange_calendars 日历名。CRYPTO 为 7x24 无休市，不在此映射中。
# FUTURES 走芝商所 Globex（与 model_training._MARKET_CALENDAR / trading_calendar
# 的 FUTURES→CME 同口径）：缺了它训练标签 gap 会静默退化成日历日（返回 used_calendar=False）。
_MARKET_TO_XCAL = {"CN": "XSHG", "US": "XNYS", "HK": "XHKG", "FUTURES": "CME"}


# _clamp_int 下沉至 backend.shared.training.request（单源），此处 import 复用。


def _read_git_commit() -> str:
    """读 .git/HEAD（容器挂载了 /app/.git）；读不到返回空串，不阻塞提交。"""
    try:
        root = Path(__file__).resolve().parents[5]
        git_dir = root / ".git"
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head
        ref = head[5:].strip()
        ref_path = git_dir / ref
        if ref_path.exists():
            return ref_path.read_text(encoding="utf-8").strip()
        packed = git_dir / "packed-refs"
        if packed.exists():
            for line in packed.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
        return ""
    except Exception:  # noqa: BLE001 — 血缘是增值信息，不得阻塞训练
        return ""


def _build_lineage(payload: dict[str, Any]) -> dict[str, Any]:
    """训练血缘：git 版本、镜像、配置哈希、目录版本、数据指纹、seed。

    唯一目的：任何模型都能回答「用哪份代码、哪份数据、哪套目录、哪个 seed 训的」。
    """
    import hashlib

    volatile = {"generated_at", "tenant_id", "user_id", "job_name", "display_name"}
    stable = {k: v for k, v in payload.items() if k not in volatile}
    encoded = json.dumps(stable, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    lgb_params = payload.get("lgb_params") if isinstance(payload.get("lgb_params"), dict) else {}
    return {
        "git_commit": _read_git_commit(),
        "app_image": str(os.getenv("APP_IMAGE") or os.getenv("IMAGE_NAME") or ""),
        "config_hash": hashlib.sha256(encoded).hexdigest()[:16],
        "factor_catalog_versions": dict(payload.get("factor_catalog_versions") or {}),
        "factor_schema_hash": str(payload.get("factor_schema_hash") or ""),
        "seed": int(lgb_params.get("seed") or 42),
    }


def _coerce_flag(value: Any, default: bool) -> bool:
    """宽松布尔解析：真布尔原样；字符串按 "0/false/no/off" 为假（大小写不敏感）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("0", "false", "no", "off")


def _coerce_sample_weight_for_market(
    market: str | None, sample_weight: dict[str, Any]
) -> list[str]:
    """tradeable_mask/st 仅 CN 支持；非 CN 自动关闭并返回提示。

    训练端 `sample_weights.build_weights` 也会 fail-closed，但那是加载完
    全量数据（实测约 30 分钟）之后才抛。提交期直接关掉，避免整单白跑；
    同时写进 system_notices，训练日志里能看到「已自动关闭」。
    """
    market_key = str(market or "CN").strip().upper()
    if market_key == "CN":
        return []
    disabled = [
        label
        for key, label in (("tradeable_mask", "可交易掩码"), ("st", "剔除 ST"), ("capacity", "容量/手数"))
        if sample_weight.get(key)
    ]
    if not disabled:
        return []
    sample_weight["tradeable_mask"] = False
    sample_weight["st"] = False
    sample_weight["capacity"] = False
    return [
        f"样本权重「{'/'.join(disabled)}」仅支持 CN 市场（当前 market={market_key}），已自动关闭"
    ]


def _shift_trading_days_back(anchor: datetime, n_days: int, market: str) -> tuple[datetime, bool]:
    """从 anchor 往前数 n_days 个交易日，返回 (结果日期, 是否用了交易日历)。

    label 是 close(T+N)/close(T)-1，N 计的是交易日，因此 gap 必须按交易日算：
    10 个日历日只夹约 6 个交易日，会让 train 尾部的 label 窗口伸进 valid 区间。
    CRYPTO 或日历不可用时退化为日历日（返回 False，调用方据此提示用户）。
    """
    cal_name = _MARKET_TO_XCAL.get(str(market or "CN").upper())
    if not cal_name:
        return anchor - timedelta(days=n_days), False
    try:
        import exchange_calendars as xcals

        cal = xcals.get_calendar(cal_name)
        # 往前取足够长的窗口（含周末与长假，2 倍 + 30 天足够覆盖春节/国庆）
        lookback = max(n_days * 2 + 30, 45)
        sessions = cal.sessions_in_range(
            (anchor - timedelta(days=lookback)).strftime("%Y-%m-%d"),
            anchor.strftime("%Y-%m-%d"),
        )
        # 只保留严格早于 anchor 的交易日，取倒数第 n_days 个
        prior = [s for s in sessions if s.strftime("%Y-%m-%d") < anchor.strftime("%Y-%m-%d")]
        if len(prior) < n_days:
            return anchor - timedelta(days=n_days), False
        return datetime.strptime(prior[-n_days].strftime("%Y-%m-%d"), "%Y-%m-%d"), True
    except Exception as exc:
        logger.warning("trading-day gap unavailable (market=%s): %s", market, exc)
        return anchor - timedelta(days=n_days), False
_TRAINING_BASE_FEATURES = [
    "mom_ret_1d",
    "mom_ret_5d",
    "mom_ret_20d",
    "liq_volume",
    "liq_amount",
    "fun_turnover_1",
]
_training_log_stream = TrainingRunLogStream()
DEFAULT_TRAINING_IMAGE = (
    os.getenv("TRAINING_IMAGE") or "quantmind-oss:latest"
).strip()


class _SetDefaultModelRequest(BaseModel):
    model_id: str


class _SetStrategyBindingRequest(BaseModel):
    model_id: str


def _resolve_admin_scope(
    *,
    current_user: dict[str, Any],
    tenant_id: str | None,
    user_id: str | None,
) -> tuple[str, str]:
    resolved_tenant = str(tenant_id or current_user.get("tenant_id") or "default").strip() or "default"
    resolved_user = str(user_id or current_user.get("user_id") or current_user.get("sub") or "").strip()
    if not resolved_user:
        raise HTTPException(status_code=422, detail="user_id is required")
    return resolved_tenant, resolved_user


# _parse_date / _coerce_float 下沉至 backend.shared.training.request（单源），此处 import 复用。


def _feature_market_declarations() -> dict[str, list[str]]:
    """从文件目录构建 {feature_key: [market, ...]} 映射，供市场过滤使用。

    catalog 中每个特征带 "markets" 数组；未收录于 catalog 的特征（如 DB 独有）
    返回空列表，表示不限制市场（向后兼容）。
    """
    if not _FEATURE_CATALOG_FALLBACK.exists():
        return {}
    try:
        raw = json.loads(_FEATURE_CATALOG_FALLBACK.read_text(encoding="utf-8"))
    except Exception:
        return {}

    mapping: dict[str, list[str]] = {}
    categories = raw.get("categories") if isinstance(raw, dict) else []
    if not isinstance(categories, list):
        return {}
    for category in categories:
        features = category.get("features") if isinstance(category, dict) else []
        if not isinstance(features, list):
            continue
        for feature in features:
            if not isinstance(feature, dict):
                continue
            key = str(feature.get("key") or "").strip()
            if not key:
                continue
            markets = feature.get("markets")
            if isinstance(markets, list):
                declared = [str(m).upper() for m in markets if str(m).strip()]
            else:
                declared = []
            mapping[key] = declared
    return mapping


def _market_allows_feature(market: str | None, declared: list[str]) -> bool:
    """特征是否适用于目标市场。

    declared 为空（catalog 未声明/未收录）时放行，避免误伤 DB 独有特征。
    """
    market_upper = str(market or "").upper()
    if not market_upper:
        return True
    if not declared:
        return True
    return market_upper in declared


def _load_allowed_features_from_file(market: str | None = None) -> list[str]:
    if not _FEATURE_CATALOG_FALLBACK.exists():
        return []
    try:
        raw = json.loads(_FEATURE_CATALOG_FALLBACK.read_text(encoding="utf-8"))
    except Exception:
        return []

    keys: list[str] = []
    categories = raw.get("categories") if isinstance(raw, dict) else []
    if not isinstance(categories, list):
        return []
    for category in categories:
        features = category.get("features") if isinstance(category, dict) else []
        if not isinstance(features, list):
            continue
        for feature in features:
            if not isinstance(feature, dict):
                continue
            if feature.get("enabled", True) is False:
                continue
            key = str(feature.get("key") or "").strip()
            if not key or key in keys:
                continue
            markets = feature.get("markets")
            declared = (
                [str(m).upper() for m in markets if str(m).strip()]
                if isinstance(markets, list)
                else []
            )
            if not _market_allows_feature(market, declared):
                continue
            keys.append(key)
    return keys


async def _load_allowed_features_from_db(market: str | None = None) -> list[str]:
    sql = text(
        """
        WITH active_version AS (
            SELECT version_id
            FROM qm_feature_set_version
            WHERE status = 'active'
            ORDER BY effective_at DESC, created_at DESC
            LIMIT 1
        )
        SELECT i.feature_key
        FROM qm_feature_set_item i
        JOIN active_version v ON v.version_id = i.version_id
        WHERE COALESCE(i.enabled, TRUE) = TRUE
        ORDER BY i.order_no ASC
        """
    )
    try:
        async with get_session(read_only=True) as session:
            rows = (await session.execute(sql)).mappings().all()
    except Exception:
        return []
    # DB 的 qm_feature_set_item 无 market 字段，用文件 catalog 的 markets 声明过滤
    market_map = _feature_market_declarations()
    keys: list[str] = []
    for row in rows:
        key = str(row.get("feature_key") or "").strip()
        if not key or key in keys:
            continue
        if not _market_allows_feature(market, market_map.get(key, [])):
            continue
        keys.append(key)
    return keys


async def _load_allowed_features(market: str | None = None) -> list[str]:
    db_keys = await _load_allowed_features_from_db(market=market)
    if db_keys:
        return db_keys
    return _load_allowed_features_from_file(market=market)


# _normalize_context / _resolve_market / _normalize_prediction_mode 已下沉至
# backend.shared.training.request（单源），此处 import 复用；context 清洗走 req.context。


def _extract_objective(model_type: str, req) -> str | None:
    """按主模型取出 objective（用于目标能力冲突检测）。"""
    mt = str(model_type or "").strip().lower()
    if mt == "lightgbm":
        return str((req.lgb_params or {}).get("objective") or "").strip() or None
    if mt == "xgboost":
        return str((req.xgb_params or {}).get("objective") or "").strip() or None
    if mt == "catboost":
        return str((req.catboost_params or {}).get("loss_function") or "").strip() or None
    return None


def _sample_weight_requested(payload: dict[str, Any]) -> bool:
    sw = payload.get("sample_weight")
    if not isinstance(sw, dict):
        return False
    tradeable = str(sw.get("tradeable_mask", "")).strip().lower() in ("1", "true", "yes", "on")
    st = str(sw.get("st", "")).strip().lower() in ("1", "true", "yes", "on")
    date_equal = str(sw.get("date_equal", "")).strip().lower() in ("1", "true", "yes", "on")
    try:
        half_life = float(sw.get("time_decay_half_life_days") or 0)
    except (TypeError, ValueError):
        half_life = 0.0
    try:
        new_listing_days = int(float(sw.get("new_listing_days") or 0))
    except (TypeError, ValueError):
        new_listing_days = 0
    capacity = str(sw.get("capacity", "")).strip().lower() in ("1", "true", "yes", "on")
    return bool(tradeable or st or date_equal or half_life > 0 or new_listing_days > 0 or capacity)


def _target_gate_mode(env_key: str) -> str:
    value = str(os.getenv(env_key, "strict") or "strict").strip().lower()
    return value if value in {"strict", "warn", "off"} else "strict"


def _normalize_payload(payload: dict[str, Any], allowed_features: list[str]) -> dict[str, Any]:
    from backend.shared.training.request import TrainingRequest

    # 收尾 2：纯输入校验收敛进 TrainingRequest（422 与现状逐字相同）；
    # 本函数只做 DB 耦合校验与推导装配。
    req = TrainingRequest.validate_request(payload)

    if allowed_features:
        allowed_set = set(allowed_features)
        invalid = [feature for feature in req.features if feature not in allowed_set]
        if invalid:
            sample = ", ".join(invalid[:8])
            raise HTTPException(
                status_code=422,
                detail=f"Unknown features: {sample}. Please refresh feature catalog and retry.",
            )

    # 多模型支持：model_types[0] 作为主模型（向后兼容）
    model_type = req.model_type
    model_types = req.model_types
    if model_types:
        model_type = model_types[0]

    # LightGBM max_depth=-1 convention is invalid for XGBoost; strip it
    xgb_params = dict(req.xgb_params)
    if isinstance(xgb_params.get("max_depth"), (int, float)) and xgb_params["max_depth"] < 0:
        xgb_params = {k: v for k, v in xgb_params.items() if k != "max_depth"}

    # ── WFA 稳定性诊断配置（可选） ──
    wfa_config = None
    raw_wfa = req.wfa
    if raw_wfa:
        if not isinstance(raw_wfa, dict):
            raise HTTPException(status_code=422, detail="wfa must be an object")
        wfa_strategy = str(raw_wfa.get("strategy", "rolling")).strip().lower()
        if wfa_strategy not in ("rolling", "expanding"):
            raise HTTPException(status_code=422, detail="wfa.strategy must be one of: rolling, expanding")
        wfa_enabled = bool(raw_wfa.get("enabled", True))
        wfa_config = {
            "enabled": wfa_enabled,
            "strategy": wfa_strategy,
            "n_windows": _clamp_int(raw_wfa.get("n_windows"), 4, 1, 12),
            "train_years": _clamp_int(raw_wfa.get("train_years"), 3, 1, 8),
            "val_months": _clamp_int(raw_wfa.get("val_months"), 12, 1, 36),
            "step_months": _clamp_int(raw_wfa.get("step_months"), 12, 1, 36),
            "start": str(raw_wfa.get("start") or "").strip(),
            "max_train_end": str(raw_wfa.get("max_train_end") or "").strip(),
        }

    # ── P3.2 多种子稳定性审计（可选；只读验证集） ──
    seed_audit_config = None
    raw_seed_audit = req.seed_audit
    if raw_seed_audit:
        if not isinstance(raw_seed_audit, dict):
            raise HTTPException(status_code=422, detail="seed_audit must be an object")
        seed_audit_enabled = bool(raw_seed_audit.get("enabled", True))
        seed_audit_config = {
            "enabled": seed_audit_enabled,
            "n_seeds": _clamp_int(raw_seed_audit.get("n_seeds"), 3, 2, 5),
            "seeds": raw_seed_audit.get("seeds") if isinstance(raw_seed_audit.get("seeds"), list) else None,
            "std_threshold": raw_seed_audit.get("std_threshold", 0.02),
            "min_ic": raw_seed_audit.get("min_ic", 0.0),
            "max_seconds": raw_seed_audit.get("max_seconds", 1800),
        }

    # ── P3.3 Optuna 自动调参（训练段 purged CV；不碰 val/test） ──
    optuna_config = None
    raw_optuna = req.optuna
    if raw_optuna:
        if not isinstance(raw_optuna, dict):
            raise HTTPException(status_code=422, detail="optuna must be an object")
        optuna_metric = str(raw_optuna.get("metric") or "rank_ic").strip().lower()
        if optuna_metric not in ("rank_ic", "ic", "rank_icir", "auc"):
            optuna_metric = "rank_ic"
        optuna_config = {
            "enabled": bool(raw_optuna.get("enabled", True)),
            "n_trials": _clamp_int(raw_optuna.get("n_trials"), 20, 5, 100),
            "cv_folds": _clamp_int(raw_optuna.get("cv_folds"), 3, 2, 6),
            "timeout_seconds": _clamp_int(raw_optuna.get("timeout_seconds"), 1800, 60, 7200),
            "metric": optuna_metric,
            "sampler_seed": _clamp_int(raw_optuna.get("sampler_seed"), 42, 0, 2**31 - 1),
        }
        if optuna_config["enabled"]:
            _lgb_objective = str((getattr(req, "lgb_params", {}) or {}).get("objective") or "").strip().lower()
            if _lgb_objective in ("lambdarank", "rank_xendcg") or _lgb_objective.startswith("rank:"):
                raise HTTPException(
                    status_code=422,
                    detail="optuna 与排序损失互斥（rank loss 不支持自动调参）",
                )

    # display/日期/数值/特征/params 校验已收敛进 TrainingRequest。

    # ── Target Contract：解析结果由 submit_training_job 注入 _target_meta ──
    # 直接调用本函数的测试/旧路径没有 _target_meta：从 req 平铺字段合成 legacy，
    # 与生产 legacy 路径走同一套 spec 校验，避免“测试路径绕过”。
    from backend.shared.training.capabilities import (
        CapabilityError,
        ObjectiveConflictError,
        validate_target_model_combo,
    )
    from backend.shared.training.target_registry import apply_payload_overrides
    from backend.shared.training.target_spec import (
        TargetSpecError,
        spec_from_dict,
        spec_from_label_fields,
    )

    target_meta_in = payload.get("_target_meta")
    if not isinstance(target_meta_in, dict):
        legacy_fields = {
            "target_horizon_days": req.target_horizon_days,
            "target_mode": req.target_mode,
            "execution_price": req.execution_price,
            "label_transform": req.label_transform,
            "label_top_pct": req.label_top_pct,
            "label_drop_extreme_pct": req.label_drop_extreme_pct,
            "execution_cost_bps": req.execution_cost_bps,
        }
        legacy_spec = None
        try:
            legacy_spec = spec_from_label_fields(
                legacy_fields, market=str((req.context or {}).get("market") or "CN")
            )
        except TargetSpecError as exc:
            raise HTTPException(
                status_code=422, detail=f"{exc.code}: {exc.message}"
            ) from exc
        target_meta_in = {
            "id": "legacy",
            "version": 0,
            "status": "legacy",
            "source": "legacy",
            "base_hash": legacy_spec.spec_hash(),
            "base_spec": legacy_spec.canonical_dict(),
        }

    try:
        base_spec = spec_from_dict(target_meta_in["base_spec"])
        effective_spec = apply_payload_overrides(base_spec, req.label_overrides)
    except TargetSpecError as exc:
        raise HTTPException(
            status_code=422, detail=f"{exc.code}: {exc.message}"
        ) from exc

    label_fields = effective_spec.to_label_fields()
    if target_meta_in.get("source") == "legacy":
        # 旧请求原样透传平铺字段（含分类下无意义的 transform 占位），
        # 保证 legacy config 与训练行为逐值不变；spec 仅用于校验/追溯。
        label_fields = {
            "target_horizon_days": req.target_horizon_days,
            "target_mode": req.target_mode,
            "execution_price": req.execution_price,
            "label_transform": req.label_transform,
            "label_top_pct": req.label_top_pct,
            "label_drop_extreme_pct": req.label_drop_extreme_pct,
            "execution_cost_bps": req.execution_cost_bps,
        }
    label_fields["execution_cost_bps"] = float(req.execution_cost_bps or 0.0)
    _industry_requested = (
        bool((req.context or {}).get("industry_as_feature"))
        or str(label_fields.get("label_transform") or "").startswith("industry_excess")
    )
    if _industry_requested:
        from backend.shared.training.pit_universe import industry_pit_status
        _qdb = (
            str((payload.get("data") or {}).get("quantdb_dir") or "").strip()
            or os.getenv("QM_QUANTDB_DATA_DIR")
            or "/data/quantdb"
        )
        _pit = industry_pit_status(_qdb)
        if not _pit.get("ready"):
            raise HTTPException(
                status_code=422,
                detail=(
                    "industry_pit_unavailable: 行业 PIT 未就绪或覆盖 <95% "
                    f"(coverage={_pit.get('coverage_pct')}%)；请关闭行业特征/行业中性目标"
                ),
            )
    if target_meta_in.get("source") == "registry" and float(req.execution_cost_bps or 0.0) > 0:
        raise HTTPException(
            status_code=422,
            detail=(
                "execution_cost_bps 不支持 registry target：成本未进入 Target Contract hash；"
                "请用 legacy 目标或等 spec 支持"
            ),
        )
    # 重训/滚动派发携带原模型的 target_hash：覆盖后必须逐字节复现，否则拒绝。
    expected_target_hash = str(payload.get("expected_target_hash") or "").strip()
    if expected_target_hash and expected_target_hash != effective_spec.spec_hash():
        raise HTTPException(
            status_code=422,
            detail=(
                "target_hash_drift: 覆盖后的目标 hash 与原模型不一致 "
                f"({effective_spec.spec_hash()} != {expected_target_hash})；"
                "请检查 target_ref/label_overrides"
            ),
        )
    target_horizon_days = int(label_fields["target_horizon_days"])
    target_mode = str(label_fields["target_mode"])
    if target_mode not in _ALLOWED_TARGET_MODE:
        raise HTTPException(
            status_code=422,
            detail="target_mode must be one of: return, classification",
        )

    prediction_mode = req.prediction_mode
    if target_meta_in.get("source") == "registry":
        # registry 目标必须与 prediction_mode 严格一致；legacy 保留旧行为
        wants_quantile = prediction_mode == "quantile"
        if wants_quantile != effective_spec.needs_quantile_prediction:
            raise HTTPException(
                status_code=422,
                detail=(
                    "target_prediction_mode_mismatch: family="
                    f"{effective_spec.family} 与 prediction_mode={prediction_mode} 不一致"
                ),
            )
        if effective_spec.needs_quantile_prediction:
            prediction_mode = "quantile"

    capability_gate = _target_gate_mode("QM_TARGET_CAPABILITY_GATE")
    if capability_gate != "off":
        model_types_for_gate = req.model_types or [req.model_type]
        try:
            validate_target_model_combo(
                model_types_for_gate,
                target_mode=target_mode,
                prediction_mode=prediction_mode,
                market=str((req.context or {}).get("market") or "CN"),
                sample_weight=_sample_weight_requested(payload),
                objective=_extract_objective(req.model_type, req),
            )
        except (CapabilityError, ObjectiveConflictError) as exc:
            if capability_gate == "strict":
                raise HTTPException(
                    status_code=422, detail=f"{exc.code}: {exc.message}"
                ) from exc
            logger.warning(
                "target capability gate (warn): %s: %s", exc.code, exc.message
            )

    # 预检：把“加载 30 分钟后才失败”的路径提前到提交期
    if str(label_fields["execution_price"]) == "open" and not str(
        payload.get("factor_source") or ""
    ).strip():
        raise HTTPException(
            status_code=422,
            detail=(
                "target_execution_price_unsupported: execution_price=open 仅支持"
                "直读 QuantDB 因子源（需要 factor_source）"
            ),
        )
    _size_proxies = {"total_cap", "fun_total_mv", "fun_float_mv"}
    if str(label_fields["label_transform"]).startswith("size_excess") and not (
        _size_proxies & set(req.features)
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "target_size_excess_requires_total_cap: label_transform=size_excess_*"
                " 要求特征列表包含市值列（total_cap / fun_total_mv / fun_float_mv）"
            ),
        )
    _label_market = str((req.context or {}).get("market") or "CN").strip().upper()
    if str(label_fields["label_transform"]).startswith("industry_excess") and _label_market != "CN":
        raise HTTPException(
            status_code=422,
            detail="target_industry_excess_requires_cn: industry_excess_* 仅支持 CN 行业分类",
        )

    target_meta_out = {
        "id": str(target_meta_in.get("id") or "legacy"),
        "version": int(target_meta_in.get("version") or 0),
        "status": str(target_meta_in.get("status") or "legacy"),
        "source": str(target_meta_in.get("source") or "legacy"),
        "base_hash": str(target_meta_in.get("base_hash") or ""),
        "effective_hash": effective_spec.spec_hash(),
        "spec": effective_spec.canonical_dict(),
        "overrides": dict(req.label_overrides or {}),
        "contract_flags": {
            "capability_gate": capability_gate,
            "diagnostic_gate": _target_gate_mode("QM_LABEL_DIAGNOSTIC_GATE"),
        },
    }

    # label_formula/training_window 取 req 清洗值；effective 日期形状 schema 已验，此处复核。
    effective_trade_date = str(payload.get("effective_trade_date") or "").strip()
    if effective_trade_date:
        _parse_date(effective_trade_date, "effective_trade_date")

    raw_feature_categories = payload.get("feature_categories", []) or []
    feature_categories: list[str] = []
    if isinstance(raw_feature_categories, list):
        for item in raw_feature_categories:
            val = str(item).strip()
            if val and val not in feature_categories:
                feature_categories.append(val)

    context = req.context
    explain = normalize_explain(payload.get("explain"))

    normalized: dict[str, Any] = {
        "job_name": req.job_name,
        "display_name": req.display_name,
        "model_type": model_type,
        "train_start": req.train_start,
        "train_end": req.train_end,
        "val_ratio": req.val_ratio,
        "num_boost_round": req.num_boost_round,
        "early_stopping_rounds": req.early_stopping_rounds,
        "features": req.features,
        "feature_categories": feature_categories,
        "target_horizon_days": target_horizon_days,
        "target_mode": target_mode,
        "target_meta": target_meta_out,
        "target_hash": target_meta_out["effective_hash"],
        "expected_target_hash": expected_target_hash or None,
        "execution_price": label_fields["execution_price"],
        "label_transform": label_fields["label_transform"],
        "label_top_pct": label_fields["label_top_pct"],
        "label_drop_extreme_pct": label_fields["label_drop_extreme_pct"],
        "execution_cost_bps": label_fields.get("execution_cost_bps", 0.0),
        "label_formula": req.label_formula,
        "effective_trade_date": req.effective_trade_date,
        "training_window": req.training_window,
        "context": context,
        "explain": explain,
        "lgb_params": req.lgb_params,
        "xgb_params": xgb_params,
        "catboost_params": req.catboost_params,
        "dl_params": req.dl_params,
        "ensemble": req.ensemble,
        # 分位推理模式透传：此前被白名单剥掉，orchestrator 收不到
        # prediction_mode 永远回落 point，导致训练时选了「收益率分位推理」
        # 但模型 metadata 始终是 point，推理中心提示未启用分位推理。
        "prediction_mode": prediction_mode,
        # 全局股票池引用透传：orchestrator 侧 resolve_training_pool 解析成
        # DataCfg 池字段（成分在编排器侧解析后随 config.yaml 进容器）。
        # 为空表示全市场训练（保持旧行为）。
        "pool_id": str(payload.get("pool_id") or "").strip() or None,
        "node_id": str(payload.get("node_id") or "local").strip() or "local",
    }
    # Stacking 集成参数 + Optuna 超参搜索 + 截面预处理（显式透传）
    if "n_folds" in payload:
        normalized["n_folds"] = _clamp_int(payload.get("n_folds"), 3, 2, 10)
    if "meta_alpha" in payload:
        try:
            normalized["meta_alpha"] = float(payload.get("meta_alpha"))
        except (TypeError, ValueError):
            pass
    if isinstance(payload.get("optuna"), dict):
        normalized["optuna"] = {
            "enabled": bool(payload["optuna"].get("enabled", False)),
            "n_trials": _clamp_int(payload["optuna"].get("n_trials"), 20, 5, 100),
        }
    # 训练时是否停掉其他 Docker 容器（前端开关透传）。
    # 此前未透传，orchestrator 收到 None 回落到环境变量默认 true，导致开关无效。
    if "pause_others" in payload:
        normalized["pause_others"] = bool(payload["pause_others"])
    preprocessing_cfg = normalize_preprocessing_cfg(payload.get("preprocessing"))
    if preprocessing_cfg is not None:
        normalized["preprocessing"] = preprocessing_cfg
    # WP3 样本权重：可交易 mask / ST / 时间衰减（缺数据时训练端 fail-closed）
    if isinstance(payload.get("sample_weight"), dict):
        raw_sw = payload["sample_weight"]
        try:
            half_life = max(0, int(float(raw_sw.get("time_decay_half_life_days") or 0)))
        except (TypeError, ValueError):
            half_life = 0
        try:
            new_listing_days = max(0, min(730, int(float(raw_sw.get("new_listing_days") or 0))))
        except (TypeError, ValueError):
            new_listing_days = 0
        normalized["sample_weight"] = {
            "tradeable_mask": _coerce_flag(raw_sw.get("tradeable_mask"), False),
            "st": _coerce_flag(raw_sw.get("st"), False),
            "time_decay_half_life_days": half_life,
            "date_equal": _coerce_flag(raw_sw.get("date_equal"), False),
            "new_listing_days": new_listing_days,
            "capacity": _coerce_flag(raw_sw.get("capacity"), False),
            "capital_per_name": _clamp_int(raw_sw.get("capital_per_name"), 50_000, 1_000, 1_000_000_000),
            "max_participation": max(0.001, min(1.0, float(raw_sw.get("max_participation") or 0.10))),
            "min_lot": _clamp_int(raw_sw.get("min_lot"), 100, 1, 10_000),
        }
        # 提交期即拦截：tradeable_mask/st 只有 CN 有行情/ST 数据，
        # 非 CN 市场必须让任务在**启动前**失败，而不是加载完 30 分钟数据后
        # 才由 train.py 抛 RuntimeError（2026-11-22 CUSTOM 重训实测）。
        # req.context 是 dict（不是 ContextCfg），必须按 dict 取 market。
        context_market = (
            context.get("market") if isinstance(context, dict) else getattr(context, "market", None)
        )
        notices = _coerce_sample_weight_for_market(
            str(context_market or "CN"), normalized["sample_weight"]
        )
        if notices:
            normalized.setdefault("system_notices", [])
            normalized["system_notices"].extend(notices)
    # 因子筛选配置透传：此前被白名单剥掉，orchestrator 收不到 factor_selection，
    # 永远走默认 top-80 筛选，用户显式指定的 n_top（如 L2 特征集 150）失效
    if isinstance(payload.get("factor_selection"), dict):
        raw_fs = payload["factor_selection"]
        normalized["factor_selection"] = {
            "method": str(raw_fs.get("method") or "").strip().lower(),
            "n_top": _clamp_int(raw_fs.get("n_top"), 150, 10, 300),
            "ic_threshold": float(raw_fs.get("ic_threshold", 0.01)),
            "icir_threshold": float(raw_fs.get("icir_threshold", 0.15)),
            "correlation_threshold": float(raw_fs.get("correlation_threshold", 0.9)),
            # 质量闸门（PFS 扰动保真度 / DH 多样性增益）：显式归一化为真布尔，
            # 字符串 "false"/"0"/"off" 一律按关闭解析（防 bool("false")=True 坑）
            "pfs_enabled": _coerce_flag(raw_fs.get("pfs_enabled"), True),
            "pfs_threshold": float(raw_fs.get("pfs_threshold", 0.9)),
            "dh_enabled": _coerce_flag(raw_fs.get("dh_enabled"), True),
            "dh_min_gain": float(raw_fs.get("dh_min_gain", 0.1)),
        }
    if "auto_feature_filter" in payload:
        # 注意：不能用 `payload.get(...) or "true"` —— False 会被 falsy 兜底吞掉
        # 变成 "true"，导致用户关闭筛选后编排器仍注入 factor_selection。
        raw_aff = payload.get("auto_feature_filter")
        normalized["auto_feature_filter"] = str(
            raw_aff if raw_aff is not None else "true"
        ).strip().lower()
    if "allow_missing_features" in payload:
        # 显式放行「请求特征缺失」必须透传到编排器；否则提交侧跳过缺列闸后
        # 编排器仍按默认硬阻断，两边口径相反。
        normalized["allow_missing_features"] = _coerce_flag(
            payload.get("allow_missing_features"), False
        )
    # 训练时长预算（分钟），默认 120
    normalized["max_time_minutes"] = _clamp_int(payload.get("max_time_minutes"), 120, 10, 1440)
    if wfa_config:
        normalized["wfa"] = wfa_config
    if seed_audit_config:
        normalized["seed_audit"] = seed_audit_config
    if optuna_config:
        normalized["optuna"] = optuna_config
    if model_types and len(model_types) > 1:
        normalized["model_types"] = model_types
    if payload.get("factor_source"):
        normalized["factor_source"] = str(payload["factor_source"])
        normalized["factor_catalog_version"] = str(payload.get("factor_catalog_version") or "")
        normalized["factor_catalog_versions"] = dict(payload.get("factor_catalog_versions") or {})
        normalized["factor_field_sources"] = dict(payload.get("factor_field_sources") or {})
        normalized["factor_schema_hash"] = str(payload.get("factor_schema_hash") or "")
        normalized["factor_catalog_published_at"] = str(payload.get("factor_catalog_published_at") or "")
        normalized["factor_coverage"] = dict(payload.get("factor_coverage") or {})

    # 训练血缘与特征漏斗（WP1）：请求原文 / 解析后 / 缺失清单全部随 run 落盘。
    for key in ("requested_features_original", "resolved_features", "missing_features"):
        if key in payload:
            normalized[key] = payload[key]
    normalized["lineage"] = _build_lineage(payload)

    # 滚动训练溯源（P1）：campaign 关联信息透传（白名单成员，见
    # recipe_registry.build_rolling_meta），随 config.yaml 落到 metadata.json。
    # sanitize_rolling_meta 只保留六个合法键，防请求方夹带任意负载进训练产物。
    from backend.shared.training.recipe_registry import sanitize_rolling_meta

    rolling_meta = sanitize_rolling_meta(payload.get("rolling_meta"))
    if rolling_meta:
        normalized["rolling_meta"] = rolling_meta

    # 训练起止（split gap 推导用； TrainingRequest 已校验可解析，此处不再抛错）
    dt_train_start = _parse_date(req.train_start, "train_start")
    dt_train_end = _parse_date(req.train_end, "train_end")

    explicit_fields = ["valid_start", "valid_end", "test_start", "test_end"]
    has_explicit_split = any(payload.get(k) for k in explicit_fields)
    if has_explicit_split:
        missing = [k for k in explicit_fields if not payload.get(k)]
        if missing:
            raise HTTPException(status_code=422, detail=f"Explicit split requires fields: {missing}")

        valid_start = str(payload["valid_start"]).strip()
        valid_end = str(payload["valid_end"]).strip()
        test_start = str(payload["test_start"]).strip()
        test_end = str(payload["test_end"]).strip()

        dt_valid_start = _parse_date(valid_start, "valid_start")
        dt_valid_end = _parse_date(valid_end, "valid_end")
        dt_test_start = _parse_date(test_start, "test_start")
        dt_test_end = _parse_date(test_end, "test_end")

        # 自动调整数据间隔(Gap)以防数据泄漏，提升用户体验
        # 信号在 T 日生成、T+1 执行；若预测未来 H 天收益，Train 结束与
        # Val 开始之间至少应留下 H+1 天，避免执行价/未来价格跨入下一分段。
        # 不再阻断(422)，而是由后端自动向后平移日期。
        gap_days = int(normalized.get("target_horizon_days") or 1) + 1

        # 记录修正通知
        adjustment_notices = []

        earliest_valid_start = dt_train_end + timedelta(days=gap_days)
        if dt_valid_start < earliest_valid_start:
            old_val = valid_start
            dt_valid_start = earliest_valid_start
            valid_start = str(dt_valid_start.date())
            adjustment_notices.append(f"valid_start 从 {old_val} 自动修正为 {valid_start} (由于预测跨度 {gap_days}d)")

        earliest_test_start = dt_valid_end + timedelta(days=gap_days)
        if dt_test_start < earliest_test_start:
            old_val = test_start
            dt_test_start = earliest_test_start
            test_start = str(dt_test_start.date())
            adjustment_notices.append(f"test_start 从 {old_val} 自动修正为 {test_start} (由于预测跨度 {gap_days}d)")

        if not (dt_train_start <= dt_train_end < dt_valid_start <= dt_valid_end < dt_test_start <= dt_test_end):
            raise HTTPException(
                status_code=422,
                    detail=f"Date order must satisfy train_start <= train_end < valid_start <= valid_end < test_start <= test_end. {' '.join(adjustment_notices)}",
            )

        normalized.update(
            {
                "valid_start": valid_start,
                "valid_end": valid_end,
                "test_start": test_start,
                "test_end": test_end,
                "system_notices": [
                    *(normalized.get("system_notices") or []),
                    *adjustment_notices,
                ],
            }
        )

    required_artifacts = payload.get(
        "required_artifacts",
        ["model.lgb", "pred.pkl", "metadata.json", "config.yaml", "result.json"],
    )
    if not isinstance(required_artifacts, list) or not all(isinstance(x, str) for x in required_artifacts):
        raise HTTPException(status_code=422, detail="required_artifacts must be a string array")
    normalized["required_artifacts"] = [x.strip() for x in required_artifacts if x.strip()]

    normalized["deploy_to_production"] = bool(payload.get("deploy_to_production", False))

    # WP5 损失函数组合校验：排序损失需要按日分组，与分位推理/Optuna 互斥。
    _lgb_obj = str((normalized.get("lgb_params") or {}).get("objective") or "").lower()
    _rank_loss = _lgb_obj in ("lambdarank", "rank_xendcg")
    if _rank_loss and str(normalized.get("prediction_mode") or "point") == "quantile":
        raise HTTPException(
            status_code=422,
            detail="prediction_mode=quantile 与排序损失 (rank_xendcg/lambdarank) 互斥",
        )
    if (
        _rank_loss
        and isinstance(normalized.get("optuna"), dict)
        and normalized["optuna"].get("enabled")
    ):
        raise HTTPException(
            status_code=422,
            detail="optuna 与排序损失互斥（分组搜索未支持，请先关掉 optuna）",
        )

    generated_at = str(payload.get("generated_at") or "").strip()
    if generated_at:
        normalized["generated_at"] = generated_at

    return normalized


def _find_physically_missing(
    reader: Any,
    *,
    features: list[str],
    feature_sources: dict[str, str],
    anchor: str,
    columns_of: Any = None,
) -> list[str]:
    """目录映射存在 ≠ 物理列存在：返回物理列缺失的特征名。"""
    _, missing = split_features_by_availability(
        reader, features, feature_sources, anchor=anchor, columns_of=columns_of
    )
    return missing


def _missing_features_detail(missing: list[str]) -> str:
    preview = "、".join(missing[:12])
    if len(missing) > 12:
        preview += f" …(+{len(missing) - 12})"
    return (
        f"以下 {len(missing)} 个特征在已发布目录里有映射、但物理列不存在（目录陈旧）："
        f"{preview}。请刷新并重新发布对应因子目录；跨库特征请用 '库:列' 显式限定"
        "（如 'tdx_ind:tdx_amihud'）。"
    )


def _assert_features_physically_available(
    reader: Any,
    *,
    features: list[str],
    feature_sources: dict[str, str],
    anchor: str,
    columns_of: Any = None,
) -> None:
    """目录映射存在 ≠ 物理列存在：陈旧映射会导致训练**静默少列**。

    2026-11-19 实例：``l1_factors`` 目录残留 24 个 ``tdx_*`` 映射（该库最新
    parquet 已无这些列），100 特征模型的 12 个 tdx 特征被静默丢掉，最终
    只有 34 个特征入模，模型名仍叫“100特征”。提交时按物理 schema 再核一遍，
    缺失即 422 并列出特征名，绝不带着缺特征进训练。
    """
    missing = _find_physically_missing(
        reader,
        features=features,
        feature_sources=feature_sources,
        anchor=anchor,
        columns_of=columns_of,
    )
    if missing:
        raise HTTPException(status_code=422, detail=_missing_features_detail(missing))


async def _resolve_quantdb_factor_payload(payload: dict[str, Any], market: str) -> tuple[dict[str, Any], list[str]]:
    """校验已发布目录并 pin 逻辑名到原始列（支持跨库组合：库=包，读时拼接）。

    跨库写法（2026-09-23）：
    - ``factor_catalog_versions: {"库": version_id}`` 声明参与的副库（可选值；
      缺省时取该库当前 active 发布版本）；显式在 features 里写 ``"库:列"`` 的库
      若未声明，也自动取 active 版本；
    - ``features`` 可写裸名（按 锚库 → 声明序 依次解析，首个命中者胜）或
      ``"库:列"``（显式限定，输出列名取裸列名）。
    产出的 ``factor_field_sources`` 值对副库写 ``"库:列"``、锚库写裸列名，
    与旧载荷（恒等映射）逐字兼容；读取端 QuantDBFactorReader 解析该语法。
    """
    source = str(payload.get("factor_source") or "").strip()
    if not source:
        return payload, await _load_allowed_features(market=market)
    version_id = str(payload.get("factor_catalog_version") or "").strip()
    if not version_id:
        raise HTTPException(status_code=422, detail="factor_catalog_version is required for QuantDB direct training")
    reader = QuantDBFactorReader(market=market)
    try:
        status = reader.assert_ready(
            source,
            start=str(payload.get("train_start") or "") or None,
            end=str(payload.get("test_end") or payload.get("valid_end") or payload.get("train_end") or "") or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"QuantDB factor source is not ready: {exc}") from exc

    requested = [str(item).strip() for item in (payload.get("features") or []) if str(item).strip()]
    if not requested:
        raise HTTPException(status_code=422, detail="At least one enabled QuantDB factor must be selected")

    declared = payload.get("factor_catalog_versions") or {}
    if not isinstance(declared, dict):
        raise HTTPException(status_code=422, detail="factor_catalog_versions must be an object of {dataset: version_id}")
    dataset_versions: dict[str, str] = {source: version_id}
    for lib_raw, vid_raw in declared.items():
        lib, vid = str(lib_raw).strip(), str(vid_raw).strip()
        if lib and lib != source:
            dataset_versions[lib] = vid
    # features 里显式限定的库若未声明版本，取该库 active 发布版本
    for item in requested:
        lib = split_qualified_source(item)[0]
        if lib and lib != source:
            dataset_versions.setdefault(lib, "")

    async with get_session() as session:
        per_lib: dict[str, dict[str, str]] = {}
        resolved_versions: dict[str, str] = {}
        published_at: dict[str, str] = {}
        for lib, vid in dataset_versions.items():
            if vid:
                version = (await session.execute(text("""
                    SELECT version_id, published_at FROM qm_training_factor_catalog_version
                    WHERE version_id = :version_id AND status = 'published'
                      AND source_dataset = :source AND market = :market
                """), {"version_id": vid, "source": lib, "market": market})).mappings().first()
                if not version:
                    raise HTTPException(
                        status_code=422,
                        detail=f"factor_catalog_version for {lib} is not the active published source version",
                    )
            else:
                version = (await session.execute(text("""
                    SELECT version_id, published_at FROM qm_training_factor_catalog_version
                    WHERE status = 'published' AND source_dataset = :source AND market = :market
                    ORDER BY published_at DESC NULLS LAST LIMIT 1
                """), {"source": lib, "market": market})).mappings().first()
                if not version:
                    raise HTTPException(
                        status_code=422,
                        detail=f"QuantDB 因子源 {lib} 没有已发布目录版本（先刷新字段并发布）",
                    )
            rows = (await session.execute(text("""
                SELECT feature_key, source_column FROM qm_training_factor_mapping
                WHERE version_id = :version_id AND source_dataset = :source AND enabled
            """), {"version_id": version["version_id"], "source": lib})).mappings().all()
            per_lib[lib] = {str(row["feature_key"]): str(row["source_column"]) for row in rows}
            resolved_versions[lib] = str(version["version_id"])
            published_at[lib] = str(version["published_at"] or "")

    pinned_features: list[str] = []
    pinned_sources: dict[str, str] = {}
    used_versions: dict[str, str] = {}
    seen: set[str] = set()
    for item in requested:
        explicit_lib, key = split_qualified_source(item)
        key = key if explicit_lib else item
        if explicit_lib:
            if explicit_lib not in per_lib or key not in per_lib[explicit_lib]:
                raise HTTPException(
                    status_code=422,
                    detail=f"Features are not enabled in pinned QuantDB catalog: {item}",
                )
            lib, column = explicit_lib, per_lib[explicit_lib][key]
        else:
            hit = next(
                ((lib, mapping[key]) for lib, mapping in per_lib.items() if key in mapping),
                None,
            )
            if hit is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"Features are not enabled in pinned QuantDB catalog: {key}",
                )
            lib, column = hit
        resolved_ref = column if lib == source else f"{lib}:{column}"
        if key in seen:
            # 输出列名 = 逻辑名，重名必然撞列。同来源重复（载荷里同一特征写两遍）
            # 静默去重；**来源不同则响亮报错**——否则用户显式点名的那个特征会被
            # 悄悄丢掉，直到模型少了一列才被发现。
            if pinned_sources[key] != resolved_ref:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Feature {key!r} is requested from two different sources: "
                        f"{pinned_sources[key]!r} and {resolved_ref!r}"
                    ),
                )
            continue
        seen.add(key)
        pinned_features.append(key)
        pinned_sources[key] = resolved_ref
        used_versions[lib] = resolved_versions[lib]

    pinned = dict(payload)
    pinned["features"] = pinned_features
    pinned["factor_field_sources"] = pinned_sources
    pinned["factor_catalog_versions"] = used_versions
    pinned["factor_schema_hash"] = status.schema_hash
    pinned["factor_catalog_published_at"] = published_at.get(source, "")
    pinned["factor_coverage"] = {
        "min_date": status.min_date,
        "max_date": status.max_date,
        "datasets": {
            lib: {"version_id": vid, "published_at": published_at.get(lib, "")}
            for lib, vid in used_versions.items()
        },
    }
    # 目录映射齐全不代表物理列还在（陈旧映射）。请求显式放行时跳过阻断，
    # 但缺失特征仍写进 payload/metadata（编排器默认也会阻断）。
    allow_missing = _coerce_flag(payload.get("allow_missing_features"), False)
    col_cache: dict[str, set[str]] = {source: {str(c) for c in status.columns}}

    def _columns_of(lib: str) -> set[str]:
        if lib not in col_cache:
            col_cache[lib] = {str(c) for c in reader.describe(lib).columns}
        return col_cache[lib]

    missing_physical = _find_physically_missing(
        reader,
        features=pinned_features,
        feature_sources=pinned_sources,
        anchor=source,
        columns_of=_columns_of,
    )
    if missing_physical and not allow_missing:
        raise HTTPException(status_code=422, detail=_missing_features_detail(missing_physical))
    pinned["requested_features_original"] = list(requested)
    pinned["resolved_features"] = list(pinned_features)
    pinned["missing_features"] = missing_physical
    allowed = [key for mapping in per_lib.values() for key in mapping]
    return pinned, allowed


def _normalize_artifacts(raw: Any) -> list[dict[str, str]]:
    if isinstance(raw, dict):
        raw = raw.get("items") or raw.get("files") or []
    if not isinstance(raw, list):
        return []

    artifacts: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            name = item.strip()
            if name:
                artifacts.append({"name": name})
            continue
        if not isinstance(item, dict):
            continue

        name = str(item.get("name") or item.get("filename") or item.get("file") or "").strip()
        if not name:
            continue
        artifact: dict[str, str] = {"name": name}
        url = str(item.get("url") or "").strip()
        key = str(item.get("key") or item.get("cos_key") or "").strip()
        if url:
            artifact["url"] = url
        if key:
            artifact["key"] = key
        artifacts.append(artifact)

    return artifacts


def _extract_metrics(raw: dict[str, Any]) -> dict[str, dict[str, float]] | None:
    metrics = raw.get("metrics")
    if isinstance(metrics, dict):
        normalized: dict[str, dict[str, float]] = {}
        for stage in ("train", "val", "test"):
            stage_metrics = metrics.get(stage)
            if not isinstance(stage_metrics, dict):
                return None
            rmse = _coerce_float(stage_metrics.get("rmse"))
            auc = _coerce_float(stage_metrics.get("auc"))
            if rmse is None or auc is None:
                return None
            normalized[stage] = {"rmse": rmse, "auc": auc}
        return normalized

    train_rmse = _coerce_float(raw.get("train_rmse", raw.get("rmse")))
    train_auc = _coerce_float(raw.get("train_auc", raw.get("auc")))
    val_rmse = _coerce_float(raw.get("val_rmse"))
    val_auc = _coerce_float(raw.get("val_auc"))
    test_rmse = _coerce_float(raw.get("test_rmse"))
    test_auc = _coerce_float(raw.get("test_auc"))
    if None in (train_rmse, train_auc, val_rmse, val_auc, test_rmse, test_auc):
        return None

    return {
        "train": {"rmse": float(train_rmse), "auc": float(train_auc)},
        "val": {"rmse": float(val_rmse), "auc": float(val_auc)},
        "test": {"rmse": float(test_rmse), "auc": float(test_auc)},
    }


def _build_default_metadata(request_payload: dict[str, Any], run_id: str) -> dict[str, Any]:
    context = request_payload.get("context") if isinstance(request_payload.get("context"), dict) else {}
    lgb_params = request_payload.get("lgb_params") if isinstance(request_payload.get("lgb_params"), dict) else {}
    features = request_payload.get("features") if isinstance(request_payload.get("features"), list) else []
    submitted_features = [str(item).strip() for item in features if str(item).strip()]
    raw_original = request_payload.get("requested_features_original")
    original_features = (
        [str(item).strip() for item in raw_original if str(item).strip()]
        if isinstance(raw_original, list) and raw_original
        else list(submitted_features)
    )
    raw_resolved = request_payload.get("resolved_features")
    resolved_features = (
        [str(item).strip() for item in raw_resolved if str(item).strip()]
        if isinstance(raw_resolved, list) and raw_resolved
        else list(submitted_features)
    )
    raw_missing = request_payload.get("missing_features")
    missing_features = (
        [str(item).strip() for item in raw_missing if str(item).strip()]
        if isinstance(raw_missing, list)
        else []
    )
    auto_appended_features = [feature for feature in _TRAINING_BASE_FEATURES if feature not in submitted_features]
    feature_categories = (
        request_payload.get("feature_categories")
        if isinstance(request_payload.get("feature_categories"), list)
        else []
    )
    display_name = str(
        request_payload.get("display_name")
        or request_payload.get("job_name")
        or run_id
    ).strip() or run_id

    return {
        "model_id": run_id,
        "model_name": display_name,
        "display_name": display_name,
        "target_horizon_days": int(request_payload.get("target_horizon_days") or 1),
        "target_mode": str(request_payload.get("target_mode") or "return"),
        "label_formula": str(request_payload.get("label_formula") or ""),
        "training_window": str(request_payload.get("training_window") or ""),
        "feature_count": len(features),
        "requested_feature_count": len(submitted_features),
        "requested_features": submitted_features,
        # WP1 输入可审计：请求原文 → 目录解析 → 实际入模，三段都可对账
        "requested_features_original": original_features,
        "requested_feature_count_original": len(original_features),
        "resolved_features": resolved_features,
        "resolved_feature_count": len(resolved_features),
        "missing_features": missing_features,
        "lineage": dict(request_payload.get("lineage") or {}),
        "auto_appended_feature_count": len(auto_appended_features),
        "auto_appended_features": auto_appended_features,
        "feature_categories": [str(x) for x in feature_categories if str(x).strip()],
        "benchmark": str(context.get("benchmark") or "SH000300"),
        "objective": str(lgb_params.get("objective") or "regression"),
        "metric": str(lgb_params.get("metric") or "l2"),
        "generated_at": str(
            request_payload.get("generated_at")
            or datetime.now(timezone.utc).isoformat()
        ),
    }


def _normalize_training_result_payload(
    result: dict[str, Any],
    request_payload: dict[str, Any],
    run_id: str,
    status: str,
) -> tuple[dict[str, Any], str | None]:
    raw = result if isinstance(result, dict) else {}
    metadata = _build_default_metadata(request_payload, run_id)
    incoming_meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    metadata.update({k: v for k, v in incoming_meta.items() if v is not None})

    default_summary_status = "进行中"
    default_summary_message = "训练任务执行中。"
    if status == "completed":
        default_summary_status = "训练完成"
        default_summary_message = "训练流程执行完成"
    elif status == "failed":
        default_summary_status = "训练失败"
        default_summary_message = "训练任务失败"

    summary_raw = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    summary_status = str(summary_raw.get("status") or default_summary_status)
    summary_message = str(
        summary_raw.get("message")
        or summary_raw.get("notes")
        or raw.get("message")
        or default_summary_message
    )

    metrics = _extract_metrics(raw)
    artifacts = _normalize_artifacts(raw.get("artifacts") or raw.get("files") or raw.get("required_artifacts"))

    error_text = str(raw.get("error") or "").strip()
    validation_error: str | None = None
    model_registration = raw.get("model_registration") if isinstance(raw.get("model_registration"), dict) else {}

    if status == "completed":
        missing_fields: list[str] = []
        if metrics is None:
            missing_fields.append("metrics")
        if not artifacts:
            missing_fields.append("artifacts")
        if not summary_status or not summary_message:
            missing_fields.append("summary")
        if not isinstance(metadata, dict):
            missing_fields.append("metadata")

        if missing_fields:
            validation_error = f"Training result incomplete: missing {', '.join(missing_fields)}"
            error_text = validation_error
            summary_status = "结果不完整"
            summary_message = "训练回调缺少关键字段，任务已标记失败。"

    if status == "failed" and not error_text:
        error_text = "训练任务失败"

    normalized: dict[str, Any] = {
        "metrics": metrics,
        "artifacts": artifacts,
        "summary": {
            "status": summary_status,
            "message": summary_message,
        },
        "metadata": metadata,
        "model_registration": model_registration,
        "error": error_text or None,
        "logs": str(raw.get("logs") or ""),
    }

    # WFA 稳定性诊断：透传到顶层，供训练结果页展示
    raw_wfa = raw.get("wfa")
    if isinstance(raw_wfa, dict) and raw_wfa.get("enabled"):
        normalized["wfa"] = raw_wfa
    # 若顶层缺失但 metadata 里存在（兼容旧回调），补到顶层
    elif isinstance(metadata.get("wfa"), dict):
        normalized["wfa"] = metadata["wfa"]

    # 数据漂移检测（PSI）：透传到顶层，供训练结果页展示
    raw_drift = raw.get("drift")
    if isinstance(raw_drift, dict) and raw_drift.get("enabled"):
        normalized["drift"] = raw_drift
    elif isinstance(metadata.get("drift"), dict):
        normalized["drift"] = metadata["drift"]

    return normalized, validation_error


def _merge_log_text(*parts: str, max_lines: int = 600) -> str:
    seen: set[str] = set()
    merged_lines: list[str] = []
    for part in parts:
        text = str(part or "").strip()
        if not text:
            continue
        for line in text.splitlines():
            normalized_line = line.rstrip()
            if not normalized_line or normalized_line in seen:
                continue
            seen.add(normalized_line)
            merged_lines.append(normalized_line)
    if max_lines > 0 and len(merged_lines) > max_lines:
        merged_lines = merged_lines[-max_lines:]
    return "\n".join(merged_lines).strip()


# ── P0-3：训练单飞锁（串行约束代码化；宿主内存 ~44G 真上限 + 全局 OOM 血泪）──


async def _holder_job_is_stale(holder_run_id: str) -> bool:
    """锁持有者是否陈旧（终态/行丢失）→ 可自愈释放。查询异常按占用处理（保守）。"""
    from backend.shared.training_singleflight import holder_is_stale

    try:
        async with get_session(read_only=True) as session:
            rec = await session.get(TrainingJobRecord, str(holder_run_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Singleflight] 持有者状态查询失败，按占用处理: %s", exc)
        return False
    return holder_is_stale(getattr(rec, "status", None) if rec else None)


async def _acquire_training_singleflight(run_id: str, normalized_payload: dict) -> None:
    """取训练单飞锁；占用中 → 409（含持有者 run_id）。

    自愈：持有者已终态/行丢失（上次进程异常退出没释放 → 锁卡死）→ CAS 释放后重试一次。
    Redis 不可达时**软降级放行**（告警）：串行是内存保护，但不该变成新的单点故障。
    """
    from backend.shared.training_singleflight import (
        get_holder,
        lock_ttl_seconds,
        release,
        try_acquire,
    )

    try:
        from backend.shared.redis_sentinel_client import get_redis_sentinel_client

        redis_client = get_redis_sentinel_client()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Singleflight] Redis 客户端不可用，训练锁软降级放行: %s", exc)
        return

    ttl = lock_ttl_seconds(normalized_payload.get("max_time_minutes"))

    def _attempt() -> tuple[bool, str | None]:
        acq = try_acquire(redis_client, run_id, ttl)
        return acq, (None if acq else get_holder(redis_client))

    try:
        acquired, holder = _attempt()
        if not acquired and holder is None:
            # SET NX 失败但读不到持有者：要么锁刚过期（重试即得），要么 Redis
            # 写路径异常（客户端 set 吞异常 → False；复审 HIGH-3）。重试一次
            # 仍失败且仍无持有者 → 按基础设施故障**软降级放行**，绝不把
            # Redis 故障误报成「训练进行中」把提交入口全锁死。
            acquired, holder = _attempt()
            if not acquired and holder is None:
                logger.warning(
                    "[Singleflight] 取锁失败且无持有者（Redis 写路径异常？），软降级放行"
                )
                return
        if (
            not acquired
            and holder
            and holder != run_id
            and await _holder_job_is_stale(holder)
        ):
            logger.warning(
                "[Singleflight] 持有者 %s 已陈旧（终态/行丢失），自愈释放后重试", holder
            )
            release(redis_client, holder)
            acquired, holder = _attempt()
            if not acquired and holder is None:
                logger.warning("[Singleflight] 自愈后 Redis 失联，软降级放行")
                return
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Singleflight] 取锁异常，软降级放行: %s", exc)
        return

    if not acquired:
        raise HTTPException(
            status_code=409,
            detail=(
                f"训练进行中（run_id={holder or 'unknown'}）：训练为串行资源"
                "（宿主内存上限），请等待完成或取消后再提交"
            ),
        )


def _release_training_singleflight(run_id: str) -> None:
    """best-effort 释放（CAS 属主校验，错删不了他人的锁）。"""
    try:
        from backend.shared.redis_sentinel_client import get_redis_sentinel_client
        from backend.shared.training_singleflight import release

        release(get_redis_sentinel_client(), run_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Singleflight] release %s failed: %s", run_id, exc)


async def _mark_never_launched_failed(run_id: str, exc: Exception) -> None:
    """提交期失败且任务从未进入编排 → 把残留 pending 行标 failed（best-effort）。

    不标的话该行会被单飞锁自愈判定视为「活跃持有者」（pending 属活跃态），
    新提交将一直 409 直到回收器扫到或用户手动取消。
    """
    try:
        async with get_session() as session:
            rec = await session.get(TrainingJobRecord, run_id)
            if rec and str(rec.status or "") in ("pending", "provisioning"):
                rec.status = "failed"
                rec.progress = 100
                rec.logs = (
                    rec.logs or ""
                ) + f"[ERROR] 提交期失败，任务未进入编排: {exc}\n"
                await session.commit()
    except Exception as inner:  # noqa: BLE001
        logger.warning("[Singleflight] 失败标记写入失败 %s: %s", run_id, inner)


async def _delete_unlaunched_job(run_id: str) -> None:
    """提交被 409 拒绝时清除刚落的 holder 行（任务从未发生，不留残留）。

    HIGH-2 修复后提交顺序是「先落行、再取锁」，取锁失败必须回收该行，
    否则 admin 列表会积压永远为 pending 的幽灵任务。仅删 pending 且无
    instance_id 的行（防御：状态若已被并发方推进则不动）。
    """
    try:
        async with get_session() as session:
            rec = await session.get(TrainingJobRecord, run_id)
            if (
                rec is not None
                and str(rec.status or "") == "pending"
                and not rec.instance_id
            ):
                await session.delete(rec)
                await session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Singleflight] 清理未启动任务行失败 %s: %s", run_id, exc)


def _new_training_run_id() -> str:
    """训练 run_id 唯一构造点：UTC 时钟源（naive 会被 TZ/DST 抖动污染 run_id 排序）。

    独立成函数是为了可测：运行时测试以固定 UTC 时钟 + 断言「必须传 timezone.utc」
    的 mock 直接调用本函数（naive 写法（``now`` 不传 tz）会当场炸，而不是静默偏 8 小时）。
    """
    return f"train_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}"


def _validate_local_training_host_path(payload: dict[str, Any]) -> None:
    """本地 Docker 训练前校验宿主机项目路径（见 host_path_guard）。"""
    node_id = str(payload.get("node_id") or "local").strip()
    if node_id != "local":
        return
    error = validate_host_project_path(os.getenv("HOST_PROJECT_PATH"))
    if error:
        raise HTTPException(status_code=422, detail=error)


async def submit_training_job(
    payload: dict[str, Any],
    background_tasks: BackgroundTasks,
    current_user: dict[str, Any],
) -> dict[str, Any]:
    _validate_local_training_host_path(payload)

    # 先解析目标市场（显式字段或 benchmark 推断），再按市场过滤可用特征
    context_raw = payload.get("context", {})
    context = context_raw if isinstance(context_raw, dict) else {}
    benchmark_hint = str(context.get("benchmark") or "SH000300").strip()
    market = _resolve_market(context.get("market"), benchmark_hint)
    payload, allowed_features = await _resolve_quantdb_factor_payload(payload, market)

    # ── Target Contract 解析（DB 在 API 侧；容器只收冻结 spec）──
    from backend.shared.training.target_registry import (
        TargetRegistryError,
        record_blocked_resolve,
        resolve_target_for_payload,
    )

    allow_draft = bool(payload.get("allow_draft_target")) and bool(
        current_user.get("is_admin")
    )
    # 重训复现凭证：带原模型 target_hash 时允许 deprecated 目标（同 hash 才通过
    # _normalize_payload 的 hash 校验；用户无法凭一个错误 hash 绕过）。
    allow_deprecated = bool(str(payload.get("expected_target_hash") or "").strip())
    try:
        target_meta = await resolve_target_for_payload(
            payload,
            market=market,
            allow_draft=allow_draft,
            allow_deprecated=allow_deprecated,
        )
    except TargetRegistryError as exc:
        ref = payload.get("target_ref") if isinstance(payload.get("target_ref"), dict) else {}
        await record_blocked_resolve(
            target_id=str(ref.get("id") or ref.get("target_id") or "unknown"),
            version=int(ref.get("version") or 0),
            actor=str(
                current_user.get("username")
                or current_user.get("user_id")
                or current_user.get("sub")
                or "unknown"
            ),
            job_id=None,
            code=exc.code,
            message=exc.message,
        )
        raise HTTPException(
            status_code=exc.http_status, detail=f"{exc.code}: {exc.message}"
        ) from exc
    payload = {**payload, "_target_meta": target_meta}

    try:
        normalized_payload = _normalize_payload(payload, allowed_features)
    except HTTPException as exc:
        detail = str(exc.detail or "")
        if detail.startswith("target_"):
            ref = target_meta
            await record_blocked_resolve(
                target_id=str(ref.get("id") or "unknown"),
                version=int(ref.get("version") or 0),
                actor=str(
                    current_user.get("username")
                    or current_user.get("user_id")
                    or current_user.get("sub")
                    or "unknown"
                ),
                job_id=None,
                code=detail.split(":", 1)[0],
                message=detail,
            )
        raise
    run_id = _new_training_run_id()

    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "unknown")

    # 身份注入：orchestrator 侧 resolve_training_pool 需要 tenant/user 来解析
    # 用户级私有池（global 池不需要，但带着无副作用）。
    normalized_payload["tenant_id"] = tenant_id
    normalized_payload["user_id"] = user_id

    # ── P0-3 单飞锁：训练串行是内存保护（~44G 真上限），占用即 409 ────────────
    # 顺序纪律（复审 HIGH-2，2026-10-08）：**先落 holder 行并提交，再取锁**。
    # 反序存在「锁已发布、holder 行未提交」窗口：并发提交在窗口内
    # session.get 读不到持有者行 → 被 _holder_job_is_stale 误判「行丢失」
    # → 自愈抢占 → 双跑（44G 宿主最恶性的失败模式）。
    async with get_session() as session:
        record = TrainingJobRecord(
            id=run_id,
            tenant_id=tenant_id,
            user_id=user_id,
            status="pending",
            request_payload=normalized_payload,
            progress=0,
        )
        session.add(record)
        await session.commit()

    try:
        await _acquire_training_singleflight(run_id, normalized_payload)
    except HTTPException:
        # 占用被拒 409：任务从未发生，回收刚落的 holder 行
        await _delete_unlaunched_job(run_id)
        raise

    # 取锁成功 → 启动续租心跳（设计 §4.3；HIGH-4）。心跳自终止：
    # 锁被释放/易主后连续两次续租被拒即退出。
    from backend.shared.training_singleflight import (
        lock_ttl_seconds as _lock_ttl,
        start_renewal as _start_renewal,
    )

    _start_renewal(run_id, _lock_ttl(normalized_payload.get("max_time_minutes")))

    launch_task = None
    try:
        _training_log_stream.append_log(
            run_id=run_id,
            tenant_id=tenant_id,
            user_id=user_id,
            line=f"[SYSTEM] 训练任务已创建: {run_id}",
            status="pending",
            progress=0,
        )

        # 训练节点选择（payload.node_id: "local" 或 "autodl-xxx"，默认本地）
        node_id = str(
            normalized_payload.get("node_id") or payload.get("node_id") or "local"
        )
        orchestrator = get_orchestrator(node_id=node_id)
        logger.warning(
            f"[SYSTEM] Dispatching training job {run_id}. node={node_id} payload_keys={list(normalized_payload.keys())}"
        )
        launch_task = REGISTRY.register(
            supervised_launch(
                orchestrator,
                run_id=run_id,
                payload=normalized_payload,
                tenant_id=tenant_id,
                user_id=user_id,
            ),
            run_id=run_id,
        )
        # 编排 task 全部结束后释放单飞锁（launch 协程结束时轮询循环仍在管 → 不释放）
        attach_singleflight_release(launch_task, run_id)

        # 预检特征可用性，告知前端哪些特征在 parquet 中不存在
        valid_features, missing_features = (
            LocalDockerOrchestrator._filter_features_by_parquet(
                run_id, normalized_payload.get("features", [])
            )
        )

        return {
            "runId": run_id,
            "status": "pending",
            "payload": normalized_payload,
            "validFeatureCount": len(valid_features),
            "missingFeatureCount": len(missing_features),
            "missingFeatures": missing_features[:30],
        }
    except Exception as exc:  # noqa: BLE001
        # 任务从未进入编排（建行失败 / 编排器构造失败）→ 立即释放锁并把残留
        # 的 pending 行标 failed，否则它会以「活跃持有者」姿态卡死后续提交
        if launch_task is None:
            _release_training_singleflight(run_id)
            await _mark_never_launched_failed(run_id, exc)
        raise



_CANCELABLE_STATUSES = ("pending", "provisioning", "running", "waiting_callback")


async def _stop_run_container_best_effort(
    run_id: str, tenant_id: str, user_id: str
) -> None:
    """取消兜底：该 run 无受管 task 时直接停容器（复审 HIGH-1 次生路径）。

    正常路径由编排器轮询循环读取消标记后停容器；但 API 重启后尚未重挂、
    或编排 task 已消亡时没有任何循环可读标记——容器会继续训练，而单飞锁
    已被释放 → 下次提交即双跑。此处用判尸模块的探针 + 编排器取消原语
    直接停（含恢复被暂停的其它容器）。进程模式无重挂语义，不做兜底。
    """
    try:
        from backend.services.engine.training.job_reaper import (
            _orchestrator,
            _probe_docker,
        )

        state, cid = await asyncio.to_thread(_probe_docker, run_id)
        if state in ("running", "created", "paused") and cid:
            orchestrator = _orchestrator()
            await orchestrator._cancel_container(run_id, cid, tenant_id, user_id)
            work_dir = (
                Path(os.getenv("HOST_DATA_DIR") or "/data") / "training_jobs" / run_id
            )
            await asyncio.to_thread(orchestrator._resume_others, work_dir, run_id)
            logger.warning(
                "[Singleflight] 取消兜底：无受管 task，已直接停容器 %s (%s)",
                run_id,
                cid[:12],
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Singleflight] 取消兜底停容器失败 %s: %s", run_id, exc)


async def cancel_training_run(run_id: str, current_user: dict[str, Any]) -> dict[str, Any]:
    """取消一个进行中的训练任务（用户态/管理端共用）。

    流程：校验归属与状态 → 置 redis 取消标记 → best-effort 中断编排 task →
    立即把 DB 状态置 cancelled 并写日志。真正的资源回收（docker stop / ssh kill）
    由编排器轮询循环读到取消标记后执行，避免容器/远端进程泄漏。
    """
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "unknown")

    async with get_session() as session:
        # FOR UPDATE：与 complete_training_run 的回调锁同序（双方都锁行）——
        # 「取消 vs 完成回调」竞态谁先锁谁赢：先锁的回调把状态落 completed，
        # 取消方读到后 409；先锁的取消落 cancelled，回调读到后忽略（不注册
        # 模型）。无锁时两边各自读到旧状态，取消会把 completed 覆写回
        # cancelled 而模型已注册（复审 HIGH-1 次生面，2026-10-08）。
        stmt = (
            select(TrainingJobRecord)
            .where(
                TrainingJobRecord.id == run_id,
                TrainingJobRecord.tenant_id == tenant_id,
                TrainingJobRecord.user_id == user_id,
            )
            .with_for_update()
        )
        record = (await session.execute(stmt)).scalar_one_or_none()

        if not record:
            raise HTTPException(status_code=404, detail="Training run not found")

        status = str(record.status or "")
        if status not in _CANCELABLE_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"Training run is not cancelable (status={status or 'unknown'})",
            )

        record.status = "cancelled"
        record.logs = (record.logs or "") + "[SYSTEM] 训练已被用户取消\n"
        record.progress = max(int(record.progress or 0), 0)
        await session.commit()

    # 滚动重训台账回流（P1 · §4.2）：取消 = run 终态。台账行不能停在
    # dispatched——那会把该窗口装成「仍在跑」挡掉真正需要的重派发。
    # best-effort：台账回流失败绝不能把取消请求变成 500。
    from backend.shared.rolling_campaigns import mark_outcome_by_run_safe

    await mark_outcome_by_run_safe(run_id, status="failed", reason="cancelled")

    cancel_flag_confirmed = _training_log_stream.mark_cancel_requested(run_id)
    task_cancelled = REGISTRY.cancel(run_id)
    if not task_cancelled or cancel_flag_confirmed is False:
        # 无受管 task → 没有轮询循环会读取消标记，直接停容器兜底。
        # 标记未确认落库（Redis 不可用，NEW-E）同样必须直杀：取消处理器读不到
        # 标记会把取消当进程关停，资源不会被停（远端训练继续跑 = 双跑隐患）。
        await _stop_run_container_best_effort(run_id, tenant_id, user_id)
    _training_log_stream.append_log(
        run_id=run_id,
        tenant_id=tenant_id,
        user_id=user_id,
        line="[SYSTEM] 取消请求已提交，正在停止训练容器/进程…",
        status="cancelled",
    )

    return {"runId": run_id, "status": "cancelled", "cancelled": True}


async def _build_training_run_detail(record: TrainingJobRecord) -> dict[str, Any]:
    """由任务记录组装详情（DB 记录 + 实时流快照 + 结果归一化）。

    所有权校验收在调用方：owner 路径（用户训练页）与 admin 路径（后台详情弹窗）
    共用这段收尾逻辑，避免两套状态判定各自漂移。
    """
    run_id = record.id
    effective_status = str(record.status or "")
    raw_result = record.result if isinstance(record.result, dict) else {}
    normalized_result, normalize_error = _normalize_training_result_payload(
        raw_result,
        record.request_payload if isinstance(record.request_payload, dict) else {},
        record.id,
        effective_status,
    )

    if effective_status == "completed" and normalize_error:
        effective_status = "failed"
        normalized_result["error"] = normalize_error

    live_snapshot = _training_log_stream.fetch_snapshot(run_id, line_limit=600) or {}
    live_status = str(live_snapshot.get("status") or "").strip()
    live_progress_raw = live_snapshot.get("progress")
    live_logs = str(live_snapshot.get("logs") or "").strip()

    progress = int(record.progress or 0)
    if live_progress_raw is not None:
        try:
            progress = max(progress, int(live_progress_raw))
        except Exception:
            pass

    # 远端编排（AutoDL）常只把终态写进 Redis，DB 会一直停在 pending。
    # 若仍以 DB 为准，前端会把已失败任务显示成「训练中」。
    if live_status in {"completed", "failed", "cancelled"}:
        effective_status = live_status
    elif effective_status not in {"completed", "failed", "cancelled"} and live_status in {
        "pending",
        "provisioning",
        "running",
        "waiting_callback",
    }:
        effective_status = live_status

    if effective_status == "failed" and not normalized_result.get("error"):
        last_line = str(live_snapshot.get("last_line") or "").strip()
        if last_line:
            normalized_result["error"] = last_line

    merged_logs = _merge_log_text(record.logs or "", live_logs)

    return {
        "runId": record.id,
        "status": effective_status,
        "progress": progress,
        "logs": merged_logs,
        "result": normalized_result,
        "isCompleted": effective_status in ["completed", "failed", "cancelled"],
    }


async def get_training_run_for_owner(run_id: str, current_user: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "unknown")

    async with get_session(read_only=True) as session:
        stmt = select(TrainingJobRecord).where(
            TrainingJobRecord.id == run_id,
            TrainingJobRecord.tenant_id == tenant_id,
            TrainingJobRecord.user_id == user_id,
        )
        record = (await session.execute(stmt)).scalar_one_or_none()

    if not record:
        raise HTTPException(status_code=404, detail="Training run not found")

    return await _build_training_run_detail(record)


async def get_training_run_request_for_owner(
    run_id: str, current_user: dict[str, Any]
) -> dict[str, Any]:
    """返回该任务**提交时的请求载荷**（钉扎后），供前端「请求预览」在恢复态显示真实提交内容。

    与轮询端点分开：载荷含全部特征与 ``factor_field_sources``（本任务实测 ~24KB），
    放进 3s 轮询会把带宽与渲染开销按轮次放大；此端点由前端在恢复时一次性拉取。
    """
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "unknown")

    async with get_session(read_only=True) as session:
        stmt = select(TrainingJobRecord).where(
            TrainingJobRecord.id == run_id,
            TrainingJobRecord.tenant_id == tenant_id,
            TrainingJobRecord.user_id == user_id,
        )
        record = (await session.execute(stmt)).scalar_one_or_none()

    if not record:
        raise HTTPException(status_code=404, detail="Training run not found")

    request = record.request_payload if isinstance(record.request_payload, dict) else {}
    return {"runId": record.id, "request": request}


async def get_training_run_for_admin(run_id: str) -> dict[str, Any]:
    """后台训练任务详情：管理员看全部用户（列表已是全量，详情不再按 owner 过滤）。

    在共用收尾段之上补弹窗展示字段：任务展示名 / 用户 / 租户 / 创建时间 / 请求参数，
    以及注册模型显示名（权威源 = qm_user_models.metadata_json.display_name）。
    """
    async with get_session(read_only=True) as session:
        stmt = select(TrainingJobRecord).where(TrainingJobRecord.id == run_id)
        record = (await session.execute(stmt)).scalar_one_or_none()

    if not record:
        raise HTTPException(status_code=404, detail="Training run not found")

    detail = await _build_training_run_detail(record)

    req_payload = record.request_payload if isinstance(record.request_payload, dict) else {}
    display_name = str(req_payload.get("display_name") or req_payload.get("job_name") or "").strip()

    model_registration = (detail.get("result") or {}).get("model_registration") or {}
    registered_model_id = (
        str(model_registration.get("model_id") or "").strip() if isinstance(model_registration, dict) else ""
    )
    registered_model_display_name = ""
    if registered_model_id:
        from .realtime import _load_model_display_names

        names = await _load_model_display_names([registered_model_id])
        registered_model_display_name = names.get(registered_model_id, "")

    detail.update(
        {
            "run_id": record.id,
            "tenant_id": record.tenant_id,
            "user_id": record.user_id,
            "display_name": display_name,
            "created_at": str(record.created_at or ""),
            "updated_at": str(record.updated_at or ""),
            "request_payload": req_payload,
            "registered_model_display_name": registered_model_display_name,
        }
    )
    return detail


async def get_latest_training_run_for_owner(
    current_user: dict[str, Any],
) -> dict[str, Any] | None:
    """查询当前用户「最近/活跃」的训练主任务，用于前端切页后恢复进度。

    优先从 redis 的用户活跃索引读（训练实时流会持续维护该 key，TTL 与状态一致）；
    索引失效/无缓存时回退 DB：先找进行中主任务，再回退最近创建主任务。
    都没有时返回 None。
    """
    tenant_id = str(current_user.get("tenant_id") or "default")
    user_id = str(current_user.get("user_id") or current_user.get("sub") or "unknown")

    # 1) 优先 redis 活跃索引 -> run_id -> 复用单任务查询（含实时快照合并）
    idx = _training_log_stream.fetch_active_run_id(tenant_id, user_id)
    if idx and idx.get("run_id"):
        try:
            return await get_training_run_for_owner(str(idx["run_id"]), current_user)
        except HTTPException:
            # redis 里的 run 在 DB 已不存在（被清理），落到 DB 兜底
            pass

    active_statuses = ("pending", "provisioning", "running", "waiting_callback")

    async with get_session(read_only=True) as session:
        # 先找进行中的任务（倒序最新一条）
        stmt = (
            select(TrainingJobRecord)
            .where(
                TrainingJobRecord.tenant_id == tenant_id,
                TrainingJobRecord.user_id == user_id,
                TrainingJobRecord.status.in_(active_statuses),
            )
            .order_by(TrainingJobRecord.updated_at.desc(), TrainingJobRecord.created_at.desc())
        )
        rows = (await session.execute(stmt)).scalars().all()

        candidate = rows[0] if rows else None

        # 无进行中任务时，回退最近创建的任务
        if candidate is None:
            stmt_all = (
                select(TrainingJobRecord)
                .where(
                    TrainingJobRecord.tenant_id == tenant_id,
                    TrainingJobRecord.user_id == user_id,
                )
                .order_by(TrainingJobRecord.created_at.desc())
            )
            all_rows = (await session.execute(stmt_all)).scalars().all()
            candidate = all_rows[0] if all_rows else None

    if candidate is None:
        return None
    return await get_training_run_for_owner(candidate.id, current_user)


def _verify_internal_call_secret(provided: str) -> None:
    """P0-3: 强制 fail-closed 的 internal secret 校验。

    三个独立失败路径均返回 401：
    1. env 缺失（INTERNAL_CALL_SECRET 未配置）→ 401 + 详细日志
    2. header 缺失或空字符串 → 401
    3. header 值不匹配 → 401

    用 secrets.compare_digest 替代 ==，避免 timing attack。
    """
    from backend.shared.auth import get_internal_call_secret

    expected = get_internal_call_secret()
    if not expected:
        logger.error(
            "INTERNAL_CALL_SECRET env not set; refusing internal callback"
        )
        raise HTTPException(
            status_code=401,
            detail="Internal call secret not configured",
        )
    if not provided:
        raise HTTPException(
            status_code=401,
            detail="Missing X-Internal-Call-Secret",
        )
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=401,
            detail="Invalid internal call secret",
        )


def _registration_outcome(registration: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """由注册结果判定训练 run 状态（纯函数，可单测）。

    - ready → completed。
    - candidate + gate_reasons（软门禁暂留）：训练本身成功，模型待手动激活，
      run 保持 completed，summary 如实提示，不再误报“模型注册失败”。
    - 其余（failed / 无原因的 candidate）→ failed。
    返回 (run_status, summary, error)。
    """
    status = str(registration.get("status") or "")
    if status == "ready":
        return "completed", {}, ""
    gate_reasons = [
        str(r).strip() for r in (registration.get("gate_reasons") or []) if str(r).strip()
    ]
    if status == "candidate" and gate_reasons:
        message = str(registration.get("message") or "").strip() or (
            f"样本外质量门禁：{'；'.join(gate_reasons)}，未自动激活。"
            "请人工评估后在模型管理页手动激活。"
        )
        return (
            "completed",
            {"status": "质量门禁暂留候选", "message": message},
            "",
        )
    reg_error = str(registration.get("error") or "model registration failed").strip()
    return (
        "failed",
        {"status": "模型注册失败", "message": reg_error},
        reg_error,
    )


async def complete_training_run(
    run_id: str,
    result: dict[str, Any],
    x_internal_call_secret: str,
) -> dict[str, Any]:
    _verify_internal_call_secret(x_internal_call_secret)

    incoming_status = str(result.get("status", "completed"))
    status = incoming_status if incoming_status in ("completed", "failed") else "completed"

    async with get_session() as session:
        # FOR UPDATE：与 cancel_training_run 同序互斥（见该函数注释），
        # 保证「取消 vs 完成回调」竞态有确定赢家，不会走出「显示 cancelled
        # 但模型已注册」或「已取消又被翻回 completed」的撕裂终态。
        record = (
            await session.execute(
                select(TrainingJobRecord)
                .where(TrainingJobRecord.id == run_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not record:
            raise HTTPException(status_code=404, detail="Training run not found")

        if str(record.status or "") == "cancelled":
            # 用户已取消（容器可能正在退出）：迟到的完成回调不得把终态翻回
            # completed 并注册模型（复审 HIGH-1 次生面，2026-10-08）
            record.logs = (
                record.logs or ""
            ) + "[SYSTEM] 任务已取消，忽略迟到的完成回调\n"
            await session.commit()
            _training_log_stream.update_state(
                run_id=run_id,
                tenant_id=str(record.tenant_id or "default"),
                user_id=str(record.user_id or ""),
                status="cancelled",
                progress=100,
                last_line="[CANCELLED] late callback ignored",
            )
            return {"ok": True, "runId": run_id, "status": "cancelled", "ignored": True}

        normalized_result, validation_error = _normalize_training_result_payload(
            result,
            record.request_payload if isinstance(record.request_payload, dict) else {},
            run_id,
            status,
        )

        if status == "completed" and validation_error:
            status = "failed"
            normalized_result["error"] = validation_error
            normalized_result["summary"] = {
                "status": "结果不完整",
                "message": "训练回调缺少关键字段，任务已标记失败。",
            }

        if status == "completed":
            try:
                registration = await model_registry_service.register_model_from_training_run(
                    tenant_id=str(record.tenant_id or "default"),
                    user_id=str(record.user_id or ""),
                    run_id=run_id,
                    request_payload=record.request_payload if isinstance(record.request_payload, dict) else {},
                    result_payload=normalized_result,
                )
                normalized_result["model_registration"] = registration
                # 多算法训练拆分为「一个算法一条」记录：模型库的设计是单算法条目
                # （A 股历史记录、港股 13 条单模型包皆如此），不拆的话用户训了
                # 13 个模型却只能在库里看到 1 个。best-effort，失败不影响主注册。
                try:
                    base_id = str((registration or {}).get("model_id") or "")
                    if base_id and str((registration or {}).get("status")) == "ready":
                        children = await model_registry_service.split_multi_model_entries(
                            tenant_id=str(record.tenant_id or "default"),
                            user_id=str(record.user_id or ""),
                            model_id=base_id,
                        )
                        if children:
                            normalized_result["model_registration"]["sub_models"] = children
                except Exception as exc:  # noqa: BLE001
                    logger.warning("多算法模型拆分失败 %s: %s", run_id, exc)
                outcome, summary, reg_error = _registration_outcome(registration)
                if outcome == "failed":
                    status = "failed"
                    normalized_result["error"] = reg_error
                    normalized_result["summary"] = summary
                elif summary:
                    normalized_result["summary"] = summary
            except Exception as exc:
                status = "failed"
                normalized_result["model_registration"] = {
                    "model_id": "",
                    "status": "failed",
                    "error": str(exc),
                }
                normalized_result["error"] = str(exc)
                normalized_result["summary"] = {
                    "status": "模型注册失败",
                    "message": f"模型注册与同步失败: {exc}",
                }

        record.status = status
        record.progress = 100
        record.result = normalized_result

        callback_logs = str(result.get("logs") or "").strip()
        merged_logs = "\n".join([x for x in [record.logs or "", callback_logs] if x]).strip()
        # Redis 日志流 TTL 48h 后会消失：完成时把去重后的流日志尾部持久化进 DB，
        # 保证训练详情页"为什么选这些特征"的筛选日志长期可查。
        try:
            stream_logs = str(
                (_training_log_stream.fetch_snapshot(run_id, line_limit=600) or {}).get("logs") or ""
            ).strip()
            existing_lines = set((record.logs or "").splitlines()) | set(
                merged_logs.splitlines()
            )
            extra = [
                line for line in stream_logs.splitlines()
                if line and line not in existing_lines
            ]
            if extra:
                merged_logs = "\n".join(
                    [x for x in [merged_logs, "\n".join(extra)] if x]
                ).strip()
        except Exception:
            pass
        record.logs = merged_logs
        await session.commit()
        _training_log_stream.update_state(
            run_id=run_id,
            tenant_id=str(record.tenant_id or "default"),
            user_id=str(record.user_id or ""),
            status=status,
            progress=100,
            last_line=f"[{status.upper()}] callback completed",
        )
        if callback_logs:
            for line in callback_logs.splitlines()[-30:]:
                text = str(line).strip()
                if not text:
                    continue
                _training_log_stream.append_log(
                    run_id=run_id,
                    tenant_id=str(record.tenant_id or "default"),
                    user_id=str(record.user_id or ""),
                    line=text,
                    status=status,
                    progress=100,
                )

    # 训练完成后立即清理容器，避免面板长期堆积 Exited 的 qm-train-* 容器
    container_name = f"qm-train-{run_id}"
    try:
        docker = DockerClient.from_env()
        try:
            container = docker.containers.get(container_name)
        except Exception:
            container = None
        if container is not None:
            container.remove(force=True, v=True)
            logger.info("[%s] removed training container: %s", run_id, container_name)
    except Exception as exc:
        logger.warning("[%s] failed to remove container %s: %s", run_id, container_name, exc)

    # 滚动重训台账回流（P1 · §4.2）：run 终态 → campaign registered/failed。
    # 只对滚动派发的 run 生效（非滚动 run 无台账行，是无害 no-op）；
    # best-effort——台账回流失败绝不能把训练回调变成 500。
    from backend.shared.rolling_campaigns import mark_outcome_by_run_safe

    reg_payload = normalized_result.get("model_registration")
    registered_model_id = (
        str(reg_payload.get("model_id") or "") if isinstance(reg_payload, dict) else ""
    )
    await mark_outcome_by_run_safe(
        run_id,
        status="registered" if status == "completed" else "failed",
        model_id=registered_model_id or None,
        reason=(
            ""
            if status == "completed"
            else str(normalized_result.get("error") or "training_failed")
        ),
    )

    # WP2/WP7 后置评估：严格评估 + 数据审计，训练完成即排队；失败不影响回调。
    if status == "completed":
        try:
            from backend.services.engine.training.pit_audit_service import schedule_audit
            from backend.services.engine.training.strict_eval_service import (
                schedule_strict_eval,
            )

            schedule_strict_eval(run_id, registered_model_id or None)
            schedule_audit(run_id, registered_model_id or None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] post-training eval scheduling failed: %s", run_id, exc)

    return {"ok": True, "runId": run_id, "status": status}
