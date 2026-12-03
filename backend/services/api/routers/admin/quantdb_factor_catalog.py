"""Admin APIs for the versioned, direct-QuantDB training factor catalog."""

from __future__ import annotations

import asyncio
import re
import uuid
import json
import logging
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text

from backend.services.api.user_app.middleware.auth import require_admin
from backend.services.engine.data_platform.quantdb_factor_reader import (
    DEFAULT_FACTOR_SOURCE,
    EXCLUDED_FROM_DISCOVERY,
    EXCLUDED_FROM_TRAINING,
    FACTOR_SOURCE_DIRS,
    KEY_COLUMNS,
    REQUIRED_COLUMNS,
    QuantDBFactorError,
    QuantDBFactorReader,
    default_source_for,
    market_data_dir,
    normalize_market,
    sources_for_market,
)
from backend.services.api.routers.admin.research_factor_registration import (
    MAX_CODES,
    RegistrationError,
    register_research_factors,
)
from backend.services.engine.data_platform.quantdb_factor_dictionary import definition_for
from backend.services.engine.factor_report.training_stats import build_fields_stats
from backend.services.engine.factor_research.store import FactorDataset
from backend.shared.database_manager_v2 import get_session

router = APIRouter(dependencies=[Depends(require_admin)])

log = logging.getLogger(__name__)

_VALID_SOURCE = set(FACTOR_SOURCE_DIRS)
_VALID_STATUS = {"draft", "published", "archived"}

_B_FEATURE_EXPLANATIONS: dict[str, str] = {}
_B_FEATURE_EXPLANATIONS_MTIME: float = 0.0


def _feature_explanations() -> dict[str, str]:
    """特征字典（B）{feature_key: explanation} 映射，供 A 目录回退展示用户编辑的长描述。

    B 页保存的用户解释优先于代码字典；文件缺失/解析失败时返回空映射，
    A 行为保持不变。按 mtime 缓存，避免每次请求读盘。
    """
    global _B_FEATURE_EXPLANATIONS, _B_FEATURE_EXPLANATIONS_MTIME
    path = Path(os.getcwd()) / "config" / "features" / "model_training_feature_catalog_v1.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    if _B_FEATURE_EXPLANATIONS and mtime == _B_FEATURE_EXPLANATIONS_MTIME:
        return _B_FEATURE_EXPLANATIONS
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    mapping: dict[str, str] = {}
    for cat in raw.get("categories", []) or []:
        if not isinstance(cat, dict):
            continue
        for feat in cat.get("features", []) or []:
            if not isinstance(feat, dict):
                continue
            key = str(feat.get("key") or "").strip()
            expl = str(feat.get("explanation") or "").strip()
            if key and expl and key not in mapping:
                mapping[key] = expl
    _B_FEATURE_EXPLANATIONS = mapping
    _B_FEATURE_EXPLANATIONS_MTIME = mtime
    return mapping

# 新建草稿时的默认勾选集（default_selected）。
# 挑选原则（共 48 个，基于 l1_l2_factors 实际发现字段）：
#   1. 每个 子类族 只保留一个代表因子，避免高度冗余拖慢 LightGBM 训练；
#   2. 覆盖 10 大分类，时序+截面、价量+基本面均衡；
#   3. 全部为日线可计算、定义清晰的稳健因子；
#   4. micro_*/flow_*(L2 高频) 与 concept_*(题材噪音) 默认不选，
#      需要时由管理员在草稿中手动勾选。
DEFAULT_SELECTED_FACTORS = frozenset({
    # 动量 (9): 收益阶梯 + 均线偏离 + 趋势/超买超卖代表
    "mom_ret_1d", "mom_ret_5d", "mom_ret_10d", "mom_ret_20d", "mom_ret_60d",
    "mom_ma_gap_5", "mom_ma_gap_20", "mom_macd_hist", "mom_rsi_14",
    # 波动与风险 (6): 短/中标准差、真实波幅、振幅、极值与 OHLC 波动率
    "vol_std_5", "vol_std_20", "vol_atr_14",
    "vol_amp_20", "vol_parkinson_20", "vol_gk_20",
    # 成交量与换手率 (6): 日内量能结构与分布形态
    "vol_tick_density", "vol_gini", "vol_skew",
    "vol_persistence", "vol_up_down_ratio", "vol_weighted_price",
    # 成交额与资金 (5): 活跃度水平、放量、短长额比、资金流强弱
    "amt_log", "amt_ma_20", "amt_z_20", "amt_ratio_5_20", "mfi_14",
    # 换手与流动性 (4): 换手水平、突变与标准化偏离
    "turn_1", "turn_20", "turn_ratio_1_5", "turn_z_20",
    # 技术指标 (4): 布林位置、CCI、趋势强度、回撤路径
    "tech_bb_pos", "tech_cci_20", "tech_adx_14", "tech_max_drawdown_20",
    # 基本面与估值 (5): 估值双雄 + 盈利/成长/规模
    "fun_pe", "fun_pb", "fun_roe", "fun_np_growth", "fun_mv_rank",
    # 截面风格 (3): Beta、特质波动、残差动量
    "style_beta_20", "style_idio_vol_20", "style_residual_ret_20",
    # 行业轮动 (3): 行业动量、强度、拥挤度
    "ind_ret_20", "ind_strength_20", "ind_crowding_20",
    # 筹码分布 (3): 获利盘、集中度、成本带宽
    "chip_profit_ratio_20", "chip_concentration_20", "chip_cost_90_width",
})

# 数据源元信息属于后端训练数据契约；前端不得硬编码来源或默认项。
FACTOR_SOURCE_LABELS = {
    "l1_factors": "L1 因子",
    "l2_factors": "L2 因子",
    "l1_l2_factors": "L1 + L2 合并宽表",
    "factor_dictionary": "V5 因子宽表",
    "l1_batch1_factors": "L1 批次1 附加因子（涨跌停/两融）",
    "l1_batch2_factors": "L1 批次2 附加因子（风格漂移）",
    "ccass_factors": "CCASS 持仓结构",
    "south_factors": "南向资金结构",
    "alpha_library": "Alpha 库因子",
    "rd_mined": "RD 挖掘因子",
}

# 建表只做一次（见 _ensure_schema 的死锁说明）。进程内布尔 + 单锁：
# 首次 acquire 之后本进程不再取锁，因此不存在跨事件循环复用的问题。
_schema_ready = False
_SCHEMA_LOCK = asyncio.Lock()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS qm_quantdb_factor_field (
    market VARCHAR(16) NOT NULL DEFAULT 'CN',
    dataset_id VARCHAR(64) NOT NULL,
    column_name VARCHAR(128) NOT NULL,
    data_type VARCHAR(64),
    schema_hash VARCHAR(128) NOT NULL DEFAULT '',
    min_date DATE,
    max_date DATE,
    is_present BOOLEAN NOT NULL DEFAULT TRUE,
    discovered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (market, dataset_id, column_name)
);
CREATE TABLE IF NOT EXISTS qm_training_factor_catalog_version (
    version_id VARCHAR(64) PRIMARY KEY,
    market VARCHAR(16) NOT NULL DEFAULT 'CN',
    version_name VARCHAR(128) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'draft',
    source_dataset VARCHAR(64),
    created_by VARCHAR(128),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    published_at TIMESTAMPTZ,
    CHECK (status IN ('draft', 'published', 'archived'))
);
CREATE TABLE IF NOT EXISTS qm_training_factor_mapping (
    mapping_id VARCHAR(64) PRIMARY KEY,
    version_id VARCHAR(64) NOT NULL REFERENCES qm_training_factor_catalog_version(version_id) ON DELETE CASCADE,
    source_dataset VARCHAR(64) NOT NULL,
    source_column VARCHAR(128) NOT NULL,
    feature_key VARCHAR(128) NOT NULL,
    display_name VARCHAR(256) NOT NULL,
    category_id VARCHAR(64) NOT NULL,
    category_name VARCHAR(128) NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    default_selected BOOLEAN NOT NULL DEFAULT FALSE,
    required BOOLEAN NOT NULL DEFAULT FALSE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    UNIQUE(version_id, source_dataset, feature_key),
    UNIQUE(version_id, source_dataset, source_column)
);
CREATE INDEX IF NOT EXISTS idx_qm_training_factor_mapping_version
    ON qm_training_factor_mapping(version_id, source_dataset, category_id, sort_order);
CREATE TABLE IF NOT EXISTS qm_quantdb_factor_source_status (
    market VARCHAR(16) NOT NULL DEFAULT 'CN',
    dataset_id VARCHAR(64) NOT NULL,
    files INTEGER NOT NULL DEFAULT 0,
    column_count INTEGER NOT NULL DEFAULT 0,
    schema_hash VARCHAR(128) NOT NULL DEFAULT '',
    min_date DATE,
    max_date DATE,
    ready BOOLEAN NOT NULL DEFAULT FALSE,
    missing_required TEXT NOT NULL DEFAULT '[]',
    reason TEXT,
    refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (market, dataset_id)
);
"""


class CatalogVersionCreate(BaseModel):
    version_name: str = Field(min_length=1, max_length=128)
    source_dataset: str = DEFAULT_FACTOR_SOURCE


class CatalogVersionClone(BaseModel):
    version_name: str = Field(min_length=1, max_length=128)


class FactorMappingInput(BaseModel):
    mapping_id: str | None = None
    source_dataset: str
    source_column: str = Field(min_length=1, max_length=128)
    feature_key: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=256)
    category_id: str = Field(min_length=1, max_length=64)
    category_name: str = Field(min_length=1, max_length=128)
    enabled: bool = True
    default_selected: bool = False
    required: bool = False
    sort_order: int = 0


class MappingUpdate(BaseModel):
    mapping: FactorMappingInput


def _validate_source(source: str) -> str:
    """因子源校验：静态注册源直接放行；其余按命名规则放行动态数据集。

    动态目录（未来新增的 6_ml_datasets/xxx_factors）由“刷新字段”扫描注册进
    qm_quantdb_factor_source_status 后即可建目录/发布；读取层
    QuantDBFactorReader.validate_source 会二次校验目录真实存在与排除清单。
    factor_defs/alpha_library 等「清单库」可显式发布目录（跨库组合训练需要），
    只是不参与「刷新字段」自动发现（见 EXCLUDED_FROM_DISCOVERY）。
    """
    if source in _VALID_SOURCE:
        return source
    if source in EXCLUDED_FROM_TRAINING or not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]*", source
    ):
        raise HTTPException(status_code=400, detail=f"Unknown factor source: {source}")
    return source


def _category_for(column: str) -> tuple[str, str]:
    prefix = column.split("_", 1)[0].lower()
    categories = {
        "turn": ("turnover", "换手与流动性"), "amt": ("amount", "成交额与资金"),
        "mom": ("momentum", "动量"), "vol": ("volatility", "波动率"),
        "tech": ("technical", "技术指标"), "fun": ("fundamental", "基本面"),
        "chip": ("chip", "筹码"), "style": ("style", "风格"),
        "ind": ("industry", "行业"), "concept": ("concept", "概念"),
        "micro": ("microstructure", "微观结构"), "flow": ("money_flow", "资金流"),
    }
    return categories.get(prefix, ("other", "其他因子"))


async def _ensure_schema(session) -> None:
    """建表 / 补列（幂等）。**进程内只跑一次**——这是并发正确性要求，不是优化。

    DDL 在对象已存在时照样取锁（PG 15 实测）：``CREATE INDEX IF NOT EXISTS``
    在 mapping 表上取 ``ShareLock``，``ALTER TABLE ... ADD COLUMN IF NOT EXISTS``
    在 version 表上取 ``AccessExclusiveLock``。于是 DDL 事务的取锁序是
    ``mapping → version``，而注册事务是 ``version（建草稿）→ mapping（写映射）``
    —— 两者交叉构成 ABBA 死锁（``ShareLock`` 与 ``RowExclusiveLock`` 冲突）。
    只要请求路径上还存在 DDL 事务，这个环就随时可能闭环；把 DDL 收回进程启动期
    才是根治（此前「每个读路径都跑一遍 DDL」也让训练页的读查询平白无故挡写）。
    """
    global _schema_ready
    if _schema_ready:
        return
    async with _SCHEMA_LOCK:
        if _schema_ready:
            return
        await _create_schema(session)
        _schema_ready = True


async def _create_schema(session) -> None:
    for statement in _SCHEMA_SQL.split(";"):
        if statement.strip():
            await session.execute(text(statement))
    # 存量库迁移：版本表补 market 列（既有 CN 版本默认归属 CN）
    await session.execute(text(
        "ALTER TABLE qm_training_factor_catalog_version "
        "ADD COLUMN IF NOT EXISTS market VARCHAR(16) NOT NULL DEFAULT 'CN'"
    ))


async def _active_version(
    session, source_dataset: str | None = None, market: str = "CN"
) -> dict[str, Any] | None:
    source_clause = " AND source_dataset = :source_dataset" if source_dataset else ""
    result = await session.execute(text(
        "SELECT version_id, version_name, status, source_dataset, market, created_at, published_at "
        "FROM qm_training_factor_catalog_version WHERE status = 'published' AND market = :market"
        f"{source_clause} ORDER BY published_at DESC NULLS LAST, created_at DESC LIMIT 1"
    ), {"market": normalize_market(market),
        "source_dataset": source_dataset} if source_dataset else {"market": normalize_market(market)})
    row = result.mappings().first()
    return dict(row) if row else None


def _missing_source_status(source: str, path: Path) -> dict[str, Any]:
    """已注册但目录不存在：明确未就绪，绝不拿陈旧状态行冒充 ready。"""
    return {
        "dataset_id": source,
        "path": str(path),
        "files": 0,
        "column_count": 0,
        "columns": [],
        "column_types": {},
        "schema_hash": "",
        "min_date": None,
        "max_date": None,
        "ready": False,
        "missing_required": list(REQUIRED_COLUMNS),
        "reason": f"数据集目录不存在：{path}",
        "refreshed_at": None,
    }


def _unrefreshed_source_status(source: str, path: Path) -> dict[str, Any]:
    """Fast explicit state for a source that has not been scanned yet."""
    return {
        "dataset_id": source,
        "path": str(path),
        "files": 0,
        "column_count": 0,
        "columns": [],
        "column_types": {},
        "schema_hash": "",
        "min_date": None,
        "max_date": None,
        "ready": False,
        "missing_required": list(REQUIRED_COLUMNS),
        "reason": "字段尚未刷新，请点击“刷新字段”执行数据扫描",
        "refreshed_at": None,
    }


async def _cached_factor_sources(
    session, market: str = "CN"
) -> dict[str, dict[str, Any]]:
    """Read readiness from the registry, never by scanning parquet on page load."""
    market = normalize_market(market)
    rows = (await session.execute(text("""
        SELECT dataset_id, files, column_count, schema_hash, min_date, max_date,
               ready, missing_required, reason, refreshed_at
        FROM qm_quantdb_factor_source_status
        WHERE market = :market
    """), {"market": market})).mappings().all()
    cached = {str(row["dataset_id"]): dict(row) for row in rows}
    sources: dict[str, dict[str, Any]] = {}
    reader = QuantDBFactorReader(market=market)
    # 静态注册源恒展示；已扫描过的动态数据集（含目录后来移除的）按目录真实
    # 存在过滤，避免历史行残留导致页面出现幽灵源
    known = list(sources_for_market(market))
    extras = [
        dataset
        for dataset in cached
        if dataset not in known
        and dataset not in EXCLUDED_FROM_DISCOVERY
        and (reader.data_dir / "6_ml_datasets" / dataset).is_dir()
    ]
    for source in known + extras:
        try:
            path = reader.dataset_path(source)
        except QuantDBFactorError:
            # 状态表里残留的非法/排除名单 → 静默跳过，不能带进响应
            log.warning("跳过非法因子源 %s（market=%s）", source, market)
            continue
        if not path.is_dir():
            # 注册了但盘上没有（同步未覆盖 / 目录已移除）：只降级该源，
            # 不能因为一个缺失目录把整个源列表打成 500（2026-12-03 线上）。
            sources[source] = _missing_source_status(source, path)
            continue
        row = cached.get(source)
        if not row:
            sources[source] = _unrefreshed_source_status(source, path)
            continue
        try:
            missing_required = json.loads(str(row["missing_required"] or "[]"))
        except (TypeError, json.JSONDecodeError):
            missing_required = list(REQUIRED_COLUMNS)
        sources[source] = {
            "dataset_id": source,
            "path": str(path),
            "files": int(row["files"] or 0),
            "column_count": int(row["column_count"] or 0),
            "columns": [],
            "column_types": {},
            "schema_hash": str(row["schema_hash"] or ""),
            "min_date": str(row["min_date"]) if row["min_date"] else None,
            "max_date": str(row["max_date"]) if row["max_date"] else None,
            "ready": bool(row["ready"]),
            "missing_required": missing_required,
            "reason": row["reason"],
            "refreshed_at": str(row["refreshed_at"]) if row["refreshed_at"] else None,
        }
    return sources


async def record_source_fields(
    session, source: str, status: dict[str, Any], market: str = "CN"
) -> None:
    """把一次扫描结果写入数据源状态表 + 字段注册表（两表 upsert 的唯一出处）。

    ``/sources/refresh``（自动发现）与 ``backend/scripts/bootstrap_factor_catalog.py``
    （清单库引导：factor_defs/alpha_library 不参与自动发现）共用同一套 SQL，
    避免两处口径漂移。
    """
    market = normalize_market(market)
    await session.execute(text("""
        INSERT INTO qm_quantdb_factor_source_status
          (market, dataset_id, files, column_count, schema_hash, min_date,
           max_date, ready, missing_required, reason, refreshed_at)
        VALUES (:market, :dataset_id, :files, :column_count, :schema_hash,
                :min_date, :max_date, :ready, :missing_required, :reason, NOW())
        ON CONFLICT (market, dataset_id) DO UPDATE SET
          files = EXCLUDED.files, column_count = EXCLUDED.column_count,
          schema_hash = EXCLUDED.schema_hash, min_date = EXCLUDED.min_date,
          max_date = EXCLUDED.max_date, ready = EXCLUDED.ready,
          missing_required = EXCLUDED.missing_required, reason = EXCLUDED.reason,
          refreshed_at = NOW()
    """), {
        "market": market,
        "dataset_id": source,
        "files": status["files"],
        "column_count": len(status["columns"]),
        "schema_hash": status["schema_hash"],
        "min_date": date.fromisoformat(status["min_date"]) if status["min_date"] else None,
        "max_date": date.fromisoformat(status["max_date"]) if status["max_date"] else None,
        "ready": status["ready"],
        "missing_required": json.dumps(status["missing_required"]),
        "reason": status["reason"],
    })
    # 本次扫描未出现的列翻转为 is_present=FALSE（保留历史行，不物理删除）
    await session.execute(text("""
        UPDATE qm_quantdb_factor_field SET is_present = FALSE, discovered_at = NOW()
        WHERE market = :market AND dataset_id = :source
    """), {"market": market, "source": source})
    for column in status["columns"]:
        await session.execute(text("""
            INSERT INTO qm_quantdb_factor_field
              (market, dataset_id, column_name, data_type, schema_hash, min_date, max_date, is_present, discovered_at)
            VALUES (:market, :dataset_id, :column_name, :data_type, :schema_hash, :min_date, :max_date, TRUE, NOW())
            ON CONFLICT (market, dataset_id, column_name) DO UPDATE SET
              data_type = EXCLUDED.data_type, schema_hash = EXCLUDED.schema_hash, min_date = EXCLUDED.min_date,
              max_date = EXCLUDED.max_date, is_present = TRUE, discovered_at = NOW()
        """), {
            "market": market, "dataset_id": source, "column_name": column,
            "data_type": status["column_types"].get(column), "schema_hash": status["schema_hash"],
            "min_date": date.fromisoformat(status["min_date"]) if status["min_date"] else None,
            "max_date": date.fromisoformat(status["max_date"]) if status["max_date"] else None,
        })




async def _catalog_payload(session, version: dict[str, Any], source_dataset: str) -> dict[str, Any]:
    rows = (await session.execute(text("""
        SELECT mapping_id, source_dataset, source_column, feature_key, display_name,
               category_id, category_name, enabled, default_selected, required, sort_order
        FROM qm_training_factor_mapping
        WHERE version_id = :version_id AND source_dataset = :source_dataset
        ORDER BY category_name, sort_order, feature_key
    """), {"version_id": version["version_id"], "source_dataset": source_dataset})).mappings().all()
    categories: dict[str, dict[str, Any]] = {}
    b_explanations = _feature_explanations()
    for row in rows:
        # 兼容早期草稿：曾错误地把 dictionary.explanation 存入
        # display_name。训练页卡片只应显示短名称，完整说明留给后台编辑。
        stored_display_name = str(row["display_name"])
        dictionary = definition_for(str(row["source_column"]))
        display_name = (
            str(dictionary["display_name"])
            if "具体计算口径" in stored_display_name
            else stored_display_name
        )
        # 长描述优先级：B 特征字典用户编辑 > 代码字典精确条目；模板化
        # 兜底文案（含“具体计算口径”）不透出，留空由前端提示补充。
        fkey = str(row["feature_key"])
        doc_expl = str(dictionary.get("explanation") or "")
        if "具体计算口径" in doc_expl:
            doc_expl = ""
        explanation = b_explanations.get(fkey) or doc_expl
        category = categories.setdefault(str(row["category_id"]), {
            "id": str(row["category_id"]), "name": str(row["category_name"]),
            "order": len(categories), "feature_count": 0, "features": [],
        })
        category["features"].append({
            "feature_id": str(row["mapping_id"]), "key": str(row["feature_key"]),
            "feature_name": display_name, "source_dataset": str(row["source_dataset"]),
            "source_column": str(row["source_column"]), "enabled": bool(row["enabled"]),
            "default_selected": bool(row["default_selected"]), "required": bool(row["required"]),
            "category_id": str(row["category_id"]), "category_name": str(row["category_name"]),
            "order_no": int(row["sort_order"]), "explanation": explanation,
        })
        category["feature_count"] += 1
    return {
        "version_id": version["version_id"], "version_name": version["version_name"],
        "source_dataset": source_dataset, "status": version["status"],
        "feature_count": sum(c["feature_count"] for c in categories.values()),
        "categories": list(categories.values()), "source": "quantdb_factor_catalog",
    }


async def load_active_factor_catalog(source_dataset: str = DEFAULT_FACTOR_SOURCE) -> dict[str, Any] | None:
    """Public compatibility helper used by the user-facing training catalog API."""
    source_dataset = _validate_source(source_dataset)
    async with get_session() as session:
        await _ensure_schema(session)
        version = await _active_version(session, source_dataset)
        return await _catalog_payload(session, version, source_dataset) if version else None


def _training_coverage(source: str, status: dict[str, Any]) -> dict[str, Any]:
    """Convert the cached discovery manifest to the user training API shape."""
    suggested_periods = None
    if status["min_date"] and status["max_date"]:
        start = date.fromisoformat(str(status["min_date"]))
        end = date.fromisoformat(str(status["max_date"]))
        span_days = max((end - start).days, 1)
        # 70% / 15% / 15% chronological split.  The reader filters to actual
        # trading dates, so boundaries may fall on a non-trading day safely.
        train_end = start.fromordinal(start.toordinal() + int(span_days * 0.70))
        val_end = start.fromordinal(start.toordinal() + int(span_days * 0.85))
        suggested_periods = {
            "train": [start.isoformat(), train_end.isoformat()],
            "val": [(train_end.fromordinal(train_end.toordinal() + 1)).isoformat(), val_end.isoformat()],
            "test": [(val_end.fromordinal(val_end.toordinal() + 1)).isoformat(), end.isoformat()],
        }
    return {
        "source": "quantdb_factors",
        "dataset_id": source,
        "snapshot_dir": status["path"],
        "file_count": int(status["files"]),
        "scanned_files": int(status["files"]),
        "failed_files": 0,
        "total_rows": 0,
        "min_date": status["min_date"],
        "max_date": status["max_date"],
        "schema_hash": status["schema_hash"],
        "ready": bool(status["ready"]),
        "missing_required": list(status["missing_required"]),
        "reason": status["reason"],
        "refreshed_at": status["refreshed_at"],
        "suggested_periods": suggested_periods,
    }


async def load_quantdb_training_sources(market: str = "CN") -> dict[str, Any]:
    """Return all trainable-source choices from the cached market manifest.

    This is deliberately database/manifest-only: opening the training page must
    never scan parquet partitions.
    """
    market = normalize_market(market)
    async with get_session() as session:
        await _ensure_schema(session)
        statuses = await _cached_factor_sources(session, market)
        rows = (await session.execute(text("""
            SELECT version_id, source_dataset, published_at
            FROM qm_training_factor_catalog_version
            WHERE status = 'published' AND market = :market
        """), {"market": market})).mappings().all()
    published = {str(row["source_dataset"]): dict(row) for row in rows}
    # 各已发布版本的启用特征数（此前这里是写死的 0，前端因子源列表因此
    # 在所有市场都显示「0 个特征」，与实际可用数量不符）
    counts: dict[str, int] = {}
    if published:
        count_rows = (await session.execute(text("""
            SELECT source_dataset, COUNT(*) AS n
            FROM qm_training_factor_mapping
            WHERE version_id = ANY(:version_ids) AND enabled
            GROUP BY source_dataset
        """), {"version_ids": [v["version_id"] for v in published.values()]})).mappings().all()
        counts = {str(r["source_dataset"]): int(r["n"]) for r in count_rows}
    sources = []
    # 按 statuses（静态源 + 已注册且目录存在的动态数据集，如 rd_mined）迭代，
    # 不是静态清单——动态数据集不能注册完就在训练页消失
    for source, status in statuses.items():
        version = published.get(source)
        sources.append({
            "id": source,
            "name": FACTOR_SOURCE_LABELS.get(source, source),
            "default": source == default_source_for(market),
            "ready": bool(status["ready"]),
            "published": version is not None,
            "trainable": bool(status["ready"]) and version is not None,
            "feature_count": counts.get(source, 0),
            "catalog_version": version["version_id"] if version else None,
            "schema_hash": status["schema_hash"],
            "reason": status["reason"] if not status["ready"] else (
                None if version else "尚未发布因子目录"
            ),
        })
    return {
        "default_source": default_source_for(market),
        "market": market,
        "sources": sources,
    }


async def load_quantdb_training_catalog(
    source_dataset: str, market: str = "CN"
) -> dict[str, Any]:
    """Return the sole user-facing QuantDB training catalog for one source.

    An unpublished source is a valid empty state.  It must never fall back to
    old parquet/database feature dictionaries, because that would show fields
    unrelated to the selected QuantDB source.
    """
    source_dataset = _validate_source(source_dataset)
    market = normalize_market(market)
    async with get_session() as session:
        await _ensure_schema(session)
        statuses = await _cached_factor_sources(session, market)
        # 归属判定按 statuses（含动态数据集）而非静态清单：rd_mined 这类
        # 动态源不在 sources_for_market 里，按清单拦会把自己的因子源 422 掉
        if source_dataset not in statuses:
            raise HTTPException(
                status_code=422,
                detail=f"因子源 {source_dataset} 不属于市场 {market}",
            )
        status = statuses[source_dataset]
        version = await _active_version(session, source_dataset, market)
        coverage = _training_coverage(source_dataset, status)
        if not version:
            return {
                "catalog_status": "unpublished",
                "version_id": "",
                "version_name": "",
                "market": market,
                "source_dataset": source_dataset,
                "status": "unpublished",
                "feature_count": 0,
                "categories": [],
                "source": "quantdb_factor_catalog",
                "data_coverage": coverage,
                "message": "尚未发布因子目录",
            }
        catalog = await _catalog_payload(session, version, source_dataset)
        catalog["catalog_status"] = "ready" if status["ready"] else "source_not_ready"
        catalog["market"] = market
        catalog["data_coverage"] = coverage
        catalog["message"] = None if status["ready"] else status["reason"]
        return catalog


@router.get("/sources")
async def get_factor_sources(
    market: str = Query("CN"),
    current_user: dict = Depends(require_admin),
):
    """Return cached direct-read readiness for the market's factor sources."""
    _ = current_user
    market = normalize_market(market)
    async with get_session() as session:
        await _ensure_schema(session)
        sources = await _cached_factor_sources(session, market)
    return {
        "sources": sources,
        "labels": {s: FACTOR_SOURCE_LABELS.get(s, s) for s in sources},
        "market": market,
        "default_source": default_source_for(market),
    }


@router.post("/sources/refresh")
async def refresh_factor_sources(
    market: str = Query("CN"),
    current_user: dict = Depends(require_admin),
):
    """Scan local factor schemas for the market and upsert the raw field registry."""
    _ = current_user
    market = normalize_market(market)
    discovered = await asyncio.to_thread(
        QuantDBFactorReader(market=market).discover, market
    )
    async with get_session() as session:
        await _ensure_schema(session)
        for source, status in discovered.items():
            await record_source_fields(session, source, status, market)
    return {"sources": discovered, "market": market}


@router.get("/fields")
async def list_factor_fields(
    market: str = Query("CN"),
    source_dataset: str = Query(DEFAULT_FACTOR_SOURCE),
    include_keys: bool = Query(False),
    current_user: dict = Depends(require_admin),
):
    _ = current_user
    market = normalize_market(market)
    source_dataset = _validate_source(source_dataset)
    async with get_session() as session:
        await _ensure_schema(session)
        rows = (await session.execute(text("""
            SELECT column_name, data_type, schema_hash, min_date, max_date, is_present, discovered_at
            FROM qm_quantdb_factor_field
            WHERE market = :market AND dataset_id = :source_dataset
            ORDER BY column_name
        """), {"market": market, "source_dataset": source_dataset})).mappings().all()
    fields = [
        {
            **dict(row),
            "dictionary": definition_for(str(row["column_name"])),
        }
        for row in rows
    ]
    if not include_keys:
        fields = [row for row in fields if row["column_name"] not in KEY_COLUMNS | set(REQUIRED_COLUMNS)]
    # per-feature 质量统计（因子报告快照口径，2026-10-10）：纯新增键，仅后台
    # 「模型训练数据集」页消费。build_fields_stats 自身承诺不抛，这里仍兜一层——
    # 统计层任何故障都不许把字段列表本身拖垮（它是这一页的主数据）。
    field_columns = [str(row["column_name"]) for row in fields]
    try:
        aggregated = await asyncio.to_thread(
            build_fields_stats, market, source_dataset, field_columns
        )
        stats = aggregated.get("stats") or {}
        stats_meta = aggregated.get("meta") or {}
    except Exception:  # noqa: BLE001
        log.exception("训练目录统计聚合失败(%s/%s)", market, source_dataset)
        stats = {}
        stats_meta = {
            "available": False,
            "reason": "统计聚合异常，请查看服务日志",
            "matched": 0,
            "total": len(field_columns),
        }
    return {
        "source_dataset": source_dataset,
        "fields": fields,
        "stats": stats,
        "stats_meta": stats_meta,
    }


async def create_catalog_draft(
    session, source_dataset: str, version_name: str, market: str = "CN",
    created_by: str = "admin",
) -> str:
    """建空白草稿，返回 version_id（端点与引导脚本共用）。"""
    market = normalize_market(market)
    source_dataset = _validate_source(source_dataset)
    version_id = f"qdb-{market.lower()}-{source_dataset}-{uuid.uuid4().hex[:12]}"
    await session.execute(text("""
        INSERT INTO qm_training_factor_catalog_version
          (version_id, market, version_name, status, source_dataset, created_by)
        VALUES (:version_id, :market, :version_name, 'draft', :source_dataset, :created_by)
    """), {
        "version_id": version_id, "market": market,
        "version_name": version_name,
        "source_dataset": source_dataset,
        "created_by": created_by,
    })
    return version_id


@router.post("/versions")
async def create_draft_version(
    payload: CatalogVersionCreate,
    market: str = Query("CN"),
    current_user: dict = Depends(require_admin),
):
    """Create an empty draft. Mapping rows are explicitly added by the admin UI."""
    market = normalize_market(market)
    async with get_session() as session:
        await _ensure_schema(session)
        version_id = await create_catalog_draft(
            session, payload.source_dataset, payload.version_name, market,
            created_by=str(current_user.get("user_id") or current_user.get("sub") or "admin"),
        )
    return {"version_id": version_id, "status": "draft",
            "source_dataset": _validate_source(payload.source_dataset), "market": market}


@router.get("/versions")
async def list_catalog_versions(
    market: str = Query("CN"),
    source_dataset: str = Query(DEFAULT_FACTOR_SOURCE),
    status: str | None = Query(None, description="按状态过滤：draft | published | archived（缺省返回全部）"),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_admin),
):
    """列出某来源库在某市场下的目录版本（**含草稿**），最新在前。

    为什么必须单开这个端点：``/catalog`` 不带 version_id 时只解析「活动发布版本」
    （``_active_version`` 里写死 ``status='published'``），而带上 version_id 又要
    调用方**先知道**那个 id。于是别处写进来的草稿没有任何入口能被发现——因子研究页
    的「注册到训练目录」正是这样撞墙的：草稿确实落库了，训练数据集页却看不见，
    而发布按钮只在这一页，整条链断在这里（注册 → 看不见 → 发布不了 → 训练用不上）。

    ``mapping_count`` 用左连接带出：空草稿要显示 0，而不是让前端自己数或者缺字段。
    """
    _ = current_user
    market = normalize_market(market)
    source_dataset = _validate_source(source_dataset)
    if status is not None and status not in _VALID_STATUS:
        raise HTTPException(status_code=400, detail=f"Unknown status: {status}")
    # 与 _active_version 同风格：条件拼进 SQL，不用 CAST(:x AS text) IS NULL 那种写法
    status_clause = " AND v.status = :status" if status else ""
    params: dict[str, Any] = {
        "market": market, "source_dataset": source_dataset, "limit": limit,
    }
    if status:
        params["status"] = status
    async with get_session() as session:
        await _ensure_schema(session)
        rows = (await session.execute(text(f"""
            SELECT v.version_id, v.version_name, v.status, v.source_dataset, v.market,
                   v.created_by, v.created_at, v.published_at,
                   COUNT(m.mapping_id) AS mapping_count
            FROM qm_training_factor_catalog_version v
            LEFT JOIN qm_training_factor_mapping m ON m.version_id = v.version_id
            WHERE v.market = :market AND v.source_dataset = :source_dataset{status_clause}
            GROUP BY v.version_id
            ORDER BY v.created_at DESC
            LIMIT :limit
        """), params)).mappings().all()
    return {
        "market": market,
        "source_dataset": source_dataset,
        "versions": [
            {
                **dict(row),
                "mapping_count": int(row["mapping_count"] or 0),
                "created_at": row["created_at"].isoformat() if row["created_at"] else None,
                "published_at": row["published_at"].isoformat() if row["published_at"] else None,
            }
            for row in rows
        ],
    }


@router.get("/catalog")
async def get_factor_catalog(
    market: str = Query("CN"),
    source_dataset: str = Query(DEFAULT_FACTOR_SOURCE),
    version_id: str | None = Query(None),
    current_user: dict = Depends(require_admin),
):
    _ = current_user
    market = normalize_market(market)
    source_dataset = _validate_source(source_dataset)
    async with get_session() as session:
        await _ensure_schema(session)
        if version_id:
            row = (await session.execute(text("""
                SELECT version_id, version_name, status, source_dataset, market, created_at, published_at
                FROM qm_training_factor_catalog_version WHERE version_id = :version_id
            """), {"version_id": version_id})).mappings().first()
            version = dict(row) if row else None
        else:
            version = await _active_version(session, source_dataset, market)
        # 没有活动发布版本是管理员首次配置时的正常状态，而不是资源路由
        # 不存在或权限异常。返回 200 可以让前端安静地显示“未发布”，避免被
        # 全局鉴权拦截器误报为 Auth Error。
        if not version and not version_id:
            return {
                "catalog": None,
                "market": market,
                "source_dataset": source_dataset,
                "message": "No published factor catalog for this source",
            }
        if not version:
            raise HTTPException(status_code=404, detail="Catalog version not found")
        if version["source_dataset"] != source_dataset:
            raise HTTPException(status_code=400, detail="Catalog version belongs to a different factor source")
        if version["market"] != market:
            raise HTTPException(status_code=400, detail="Catalog version belongs to a different market")
        return await _catalog_payload(session, version, source_dataset)


@router.put("/versions/{version_id}/mappings")
async def upsert_factor_mapping(version_id: str, payload: MappingUpdate, current_user: dict = Depends(require_admin)):
    _ = current_user
    mapping = payload.mapping
    source_dataset = _validate_source(mapping.source_dataset)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", mapping.source_column):
        raise HTTPException(status_code=400, detail="Invalid source_column")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", mapping.feature_key):
        raise HTTPException(status_code=400, detail="Invalid feature_key")
    if mapping.feature_key in set(REQUIRED_COLUMNS) | {"trade_date", "symbol", "dt"}:
        raise HTTPException(status_code=400, detail="feature_key cannot overwrite key or OHLCV columns")
    async with get_session() as session:
        await _ensure_schema(session)
        version = (await session.execute(text("""
            SELECT status, source_dataset, market FROM qm_training_factor_catalog_version WHERE version_id = :version_id
        """), {"version_id": version_id})).mappings().first()
        if not version:
            raise HTTPException(status_code=404, detail="Catalog version not found")
        if version["status"] != "draft":
            raise HTTPException(status_code=409, detail="Only draft catalogs can be edited")
        if version["source_dataset"] != source_dataset:
            raise HTTPException(status_code=400, detail="Mapping source must match draft source")
        field = (await session.execute(text("""
            SELECT 1 FROM qm_quantdb_factor_field
            WHERE market = :market AND dataset_id = :dataset_id AND column_name = :column_name AND is_present
        """), {"market": version["market"], "dataset_id": source_dataset,
               "column_name": mapping.source_column})).first()
        if not field:
            raise HTTPException(status_code=400, detail="Source field is not present in the discovered schema")
        mapping_id = mapping.mapping_id or uuid.uuid4().hex
        await session.execute(text("""
            INSERT INTO qm_training_factor_mapping
             (mapping_id, version_id, source_dataset, source_column, feature_key, display_name,
              category_id, category_name, enabled, default_selected, required, sort_order)
            VALUES (:mapping_id, :version_id, :source_dataset, :source_column, :feature_key, :display_name,
                    :category_id, :category_name, :enabled, :default_selected, :required, :sort_order)
            ON CONFLICT (version_id, source_dataset, feature_key) DO UPDATE SET
              mapping_id = EXCLUDED.mapping_id, source_column = EXCLUDED.source_column,
              display_name = EXCLUDED.display_name, category_id = EXCLUDED.category_id,
              category_name = EXCLUDED.category_name, enabled = EXCLUDED.enabled,
              default_selected = EXCLUDED.default_selected, required = EXCLUDED.required,
              sort_order = EXCLUDED.sort_order
        """), {
            "mapping_id": mapping_id,
            "version_id": version_id,
            **mapping.model_dump(exclude={"mapping_id"}),
        })
    return {"mapping_id": mapping_id, "version_id": version_id}


async def find_stale_catalog_mappings(
    session, *, version_id: str
) -> list[dict[str, Any]]:
    """返回目录里「启用了、但物理列已不存在」的映射（feature_key/source_column）。

    发布闸门专用：目录映射是**快照**，库的 parquet 可能后来删列/改名。陈旧映射
    不会被读取端发现（读时按列名取不到才静默丢），必须在发布时拦住。
    判定依据是字段注册表 ``is_present``——发布前必须先跑一次「刷新字段」。
    """
    rows = (await session.execute(text("""
        SELECT m.feature_key, m.source_column
        FROM qm_training_factor_mapping m
        JOIN qm_training_factor_catalog_version v
          ON v.version_id = m.version_id
        LEFT JOIN qm_quantdb_factor_field f
          ON f.market = v.market
         AND f.dataset_id = m.source_dataset
         AND f.column_name = m.source_column
        WHERE m.version_id = :version_id
          AND m.enabled
          AND (f.column_name IS NULL OR f.is_present = FALSE)
        ORDER BY m.feature_key
    """), {"version_id": version_id})).mappings().all()
    return [
        {"feature_key": str(r["feature_key"]), "source_column": str(r["source_column"])}
        for r in rows
    ]


async def publish_catalog_version(session, version_id: str) -> None:
    """草稿 → 发布（同源同市场旧版本自动归档）。端点与引导脚本共用。"""
    version = (await session.execute(text("""
        SELECT version_id, source_dataset, market, status FROM qm_training_factor_catalog_version
        WHERE version_id = :version_id
    """), {"version_id": version_id})).mappings().first()
    if not version:
        raise HTTPException(status_code=404, detail="Catalog version not found")
    if version["status"] != "draft":
        raise HTTPException(status_code=409, detail="Only draft catalogs can be published")
    count = (await session.execute(text("""
        SELECT count(*) FROM qm_training_factor_mapping
        WHERE version_id = :version_id AND enabled
    """), {"version_id": version_id})).scalar_one()
    if not count:
        raise HTTPException(status_code=400, detail="A published catalog needs at least one enabled factor")
    # 发布闸门：启用的映射必须对应物理存在的列（字段注册表 is_present）。
    # 2026-11-19 事故：l1_factors 目录带着 24 个已删除的 tdx_* 映射发布，
    # 训练请求按裸名命中锚库后物理核对失败 → 静默少 12 列。
    # 先刷新字段（record_source_fields）再发布；确需保留旧映射请先禁用。
    stale = await find_stale_catalog_mappings(session, version_id=version_id)
    if stale:
        preview = "、".join(f"{item['feature_key']}→{item['source_column']}" for item in stale[:10])
        if len(stale) > 10:
            preview += f" …(+{len(stale) - 10})"
        raise HTTPException(
            status_code=409,
            detail=(
                f"目录里有 {len(stale)} 个启用映射的物理列已不存在（先刷新字段再发布，"
                f"或先禁用这些映射）：{preview}"
            ),
        )
    await session.execute(text("""
        UPDATE qm_training_factor_catalog_version SET status = 'archived'
        WHERE source_dataset = :source_dataset AND market = :market AND status = 'published'
    """), {"source_dataset": version["source_dataset"], "market": version["market"]})
    await session.execute(text("""
        UPDATE qm_training_factor_catalog_version
        SET status = 'published', published_at = :published_at WHERE version_id = :version_id
    """), {"version_id": version_id, "published_at": datetime.now(timezone.utc)})


async def clone_version_mappings(
    session, *, source_version_id: str, target_version_id: str
) -> int:
    """把一份目录版本的映射整体复制到另一份（保留 enabled / 勾选 / 排序）。

    新 ``mapping_id`` 加随机前缀：同一行会被复制进多个版本，主键不能撞。

    ``ON CONFLICT DO NOTHING`` 让整条动作幂等——**目标版本里已有的行优先**，
    复制不覆盖它们。补种存量草稿（``backfill_draft_from_published.py``）可重跑；
    对全新空草稿则无冲突可言，行为不变。
    """
    result = await session.execute(text("""
        INSERT INTO qm_training_factor_mapping
          (mapping_id, version_id, source_dataset, source_column, feature_key, display_name,
           category_id, category_name, enabled, default_selected, required, sort_order)
        SELECT md5(random()::text || mapping_id || clock_timestamp()::text),
               :target_version_id, source_dataset, source_column,
               feature_key, display_name, category_id, category_name, enabled,
               default_selected, required, sort_order
        FROM qm_training_factor_mapping WHERE version_id = :source_version_id
        ON CONFLICT (version_id, source_dataset, feature_key) DO NOTHING
    """), {
        "target_version_id": target_version_id,
        "source_version_id": source_version_id,
    })
    return int(result.rowcount or 0)


async def seed_draft_from_published(
    session, *, draft_id: str, market: str, source_dataset: str
) -> int:
    """新建草稿时先从线上那份抄一份，返回抄来的行数（无线上版本返回 0）。

    没有这一步，「注册 → 发布」会把线上训练口径**整份替换**成草稿的内容：
    ``publish_catalog_version`` 把旧版转 ``archived``、把草稿原样扶正，中间
    **没有合并**。2026-10-07 线上实证——``factor_defs`` 线上 1336 个启用特征，
    注册建出的草稿里只有刚注册的那 2 个，管理员一点「发布」线上就变成 2。
    管理员点注册的意图是「把这些因子加进训练口径」，不是「换成这几个」。

    抄的是**已发布那一版**，而不是「已发现字段全量」（``seed_catalog_mappings``
    那条路）：被手工关掉的特征是线上现状的一部分，不该借注册之机复活；「加几个
    因子」也不该顺带把整个来源库的字段口径刷新一遍。
    """
    published = (await session.execute(text("""
        SELECT version_id FROM qm_training_factor_catalog_version
        WHERE market = :market AND source_dataset = :source_dataset
          AND status = 'published'
        ORDER BY published_at DESC NULLS LAST, created_at DESC LIMIT 1
    """), {
        "market": market, "source_dataset": source_dataset,
    })).scalars().first()
    if not published:
        return 0
    return await clone_version_mappings(
        session,
        source_version_id=str(published),
        target_version_id=draft_id,
    )


async def seed_catalog_mappings(session, version: dict[str, Any]) -> dict[str, int]:
    """把已发现的字段全量播种为该草稿的映射（端点与引导脚本共用）。

    default_selected 默认勾选仅适用于 CN 市场（48 核心集基于 CN l1_l2
    实际字段挑选）；HK/CUSTOM 等市场默认全不勾选，由管理员按实际
    发现字段手动勾选，避免把不存在的 CN 因子带入训练。
    """
    fields = (await session.execute(text("""
        SELECT column_name FROM qm_quantdb_factor_field
        WHERE market = :market AND dataset_id = :dataset_id AND is_present
        ORDER BY column_name
    """), {"market": version["market"], "dataset_id": version["source_dataset"]})).scalars().all()
    count = 0
    default_selected_count = 0
    market_defaults = (
        DEFAULT_SELECTED_FACTORS if str(version["market"]).upper() == "CN" else frozenset()
    )
    for column in fields:
        if column in KEY_COLUMNS or column in REQUIRED_COLUMNS:
            continue
        definition = definition_for(str(column))
        cat_id = str(definition["category_id"])
        cat_name = str(definition["category_name"])
        is_default_selected = str(column) in market_defaults
        await session.execute(text("""
            INSERT INTO qm_training_factor_mapping
             (mapping_id, version_id, source_dataset, source_column, feature_key, display_name,
              category_id, category_name, enabled, default_selected, required, sort_order)
            VALUES (:mapping_id, :version_id, :source_dataset, :source_column, :feature_key, :display_name,
                    :category_id, :category_name, TRUE, :default_selected, FALSE, :sort_order)
            ON CONFLICT (version_id, source_dataset, source_column) DO NOTHING
        """), {
            "mapping_id": uuid.uuid4().hex, "version_id": version["version_id"],
            "source_dataset": version["source_dataset"], "source_column": column,
            "feature_key": column,
            "category_name": cat_name,
            "category_id": cat_id,
            "display_name": str(definition["display_name"]),
            "default_selected": is_default_selected,
            "sort_order": int(definition["sort_order"]) + count,
        })
        count += 1
        default_selected_count += int(is_default_selected)
    return {"seeded_fields": count, "enabled_fields": count,
            "default_selected_fields": default_selected_count}


async def disable_catalog_mappings(session, version_id: str, columns: Any) -> int:
    """把给定 ``source_column`` 在指定版本的映射置 ``enabled=FALSE``，返回实际禁用行数。

    ``seed_catalog_mappings`` 的来源是「已发现字段全量」——被顶替下架的
    superseded 列值仍在数据集里，会被照常播种为启用；本函数在播种之后、
    发布之前把目录面收敛回「库的活跃信息面」（T-FM-02 替换机制）。幂等：
    已禁用的行不重复计数。空列集 = 0，不触库。

    裸字符串按**一个列名**处理（评审 L1）：``str`` 也是可迭代对象，不先
    包一层会被逐字符绑定进 ``ANY``，一列也禁不掉且不报错。
    """
    if isinstance(columns, str):
        columns = [columns]
    wanted = [str(c) for c in columns or [] if str(c)]
    if not wanted:
        return 0
    result = await session.execute(text("""
        UPDATE qm_training_factor_mapping SET enabled = FALSE
        WHERE version_id = :version_id AND source_column = ANY(:columns) AND enabled
    """), {"version_id": version_id, "columns": wanted})
    return int(result.rowcount or 0)


@router.post("/versions/{version_id}/publish")
async def publish_factor_catalog(version_id: str, current_user: dict = Depends(require_admin)):
    _ = current_user
    async with get_session() as session:
        await _ensure_schema(session)
        await publish_catalog_version(session, version_id)
    return {"version_id": version_id, "status": "published"}


@router.post("/versions/{version_id}/clone")
async def clone_factor_catalog(version_id: str, payload: CatalogVersionClone, current_user: dict = Depends(require_admin)):
    """Copy an immutable published version into an independently editable draft."""
    _ = current_user
    async with get_session() as session:
        await _ensure_schema(session)
        source = (await session.execute(text("""
            SELECT source_dataset, market FROM qm_training_factor_catalog_version WHERE version_id = :version_id
        """), {"version_id": version_id})).mappings().first()
        if not source:
            raise HTTPException(status_code=404, detail="Catalog version not found")
        clone_id = f"qdb-{str(source['market']).lower()}-{source['source_dataset']}-{uuid.uuid4().hex[:12]}"
        await session.execute(text("""
            INSERT INTO qm_training_factor_catalog_version
              (version_id, market, version_name, status, source_dataset, created_by)
            VALUES (:clone_id, :market, :version_name, 'draft', :source_dataset, :created_by)
        """), {
            "clone_id": clone_id, "market": source["market"],
            "version_name": payload.version_name, "source_dataset": source["source_dataset"],
            "created_by": str(current_user.get("user_id") or current_user.get("sub") or "admin"),
        })
        await clone_version_mappings(
            session, source_version_id=version_id, target_version_id=clone_id
        )
    return {"version_id": clone_id, "source_dataset": source["source_dataset"],
            "market": source["market"], "status": "draft"}


@router.post("/versions/{version_id}/seed")
async def seed_draft_mappings(version_id: str, current_user: dict = Depends(require_admin)):
    """Convenience endpoint: add all discovered factor columns to a draft as mappings."""
    _ = current_user
    async with get_session() as session:
        await _ensure_schema(session)
        version = (await session.execute(text("""
            SELECT version_id, status, source_dataset, market FROM qm_training_factor_catalog_version
            WHERE version_id = :version_id
        """), {"version_id": version_id})).mappings().first()
        if not version:
            raise HTTPException(status_code=404, detail="Catalog version not found")
        if version["status"] != "draft":
            raise HTTPException(status_code=409, detail="Only draft catalogs can be seeded")
        seeded = await seed_catalog_mappings(session, dict(version))
    return {"version_id": version_id, **seeded}


class RegisterFromResearchRequest(BaseModel):
    """因子研究页 → 训练目录草稿的注册请求。"""

    # dataset 会经 store.artifact_dir 拼进文件系统路径，必须收死值域：
    # 放任任意字符串即可 `{"dataset":"../../../../etc"}` 读出库外文件。
    dataset: FactorDataset = "private"
    # 元素也要限长：未命中的 code 会逐字回显在 skipped 里，只限列表长度
    # 挡不住 `["A"*5_000_000] * 500` 这种请求/响应双向放大。128 对齐
    # qm_training_factor_mapping.source_column 的列宽。
    codes: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        ..., min_length=1, max_length=MAX_CODES
    )
    market: str = Field("CN", min_length=1, max_length=16)
    version_id: str | None = Field(
        None, max_length=64, description="指定草稿；不传则按来源库找/建草稿"
    )
    version_name: str | None = Field(None, max_length=128)


@router.post("/register-from-research")
async def register_from_research(
    payload: RegisterFromResearchRequest,
    current_user: dict = Depends(require_admin),
):
    """把「因子研究」页多选的因子写进训练因子目录**草稿**。

    只写草稿、不发布——发布仍是训练页上的显式动作（`/versions/{id}/publish`），
    避免研究页的操作绕过发布闸门直接改线上训练口径。响应逐条回报成功与跳过原因。

    DDL 与 DML **分两个事务**：`_ensure_schema` 只在进程首次请求时真正执行（见其
    死锁说明），但仍是独立事务提交，注册事务里就只剩纯 DML——真正的串行化交给
    `register_research_factors` 内的 advisory lock。
    """
    async with get_session() as session:
        await _ensure_schema(session)

    async with get_session() as session:
        try:
            return await register_research_factors(
                session,
                market=payload.market,
                dataset=payload.dataset,
                codes=payload.codes,
                user_id=str(
                    current_user.get("user_id") or current_user.get("sub") or "admin"
                ),
                tenant_id=str(current_user.get("tenant_id") or "default"),
                version_id=payload.version_id,
                version_name=payload.version_name,
            )
        except RegistrationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
