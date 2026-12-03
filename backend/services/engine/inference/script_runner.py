"""
InferenceScriptRunner
=====================
执行模型目录中用户编写的 inference.py 推理脚本，解析输出并写库/发布信号。

inference.py 规范
-----------------
调用方式：
    python inference.py --date YYYY-MM-DD

平台注入环境变量：
    DATABASE_URL   PostgreSQL 连接串
    MODEL_DIR      模型目录绝对路径
    TRADE_DATE     推理日期（同 --date 参数）
    OUTPUT_FORMAT  固定值 json

stdout 输出（JSON 数组，每项含 symbol 和 score）：
    [{"symbol": "sh600519", "score": 0.82}, ...]

exit code：
    0  = 成功
    1  = 致命错误
    2  = 数据质量不足，触发兜底模型推理
    其他非零 = 失败
"""

from __future__ import annotations

# 并发推理时，多个 worker 会同时执行 _persist_and_publish 写 engine_signal_scores
import asyncio
import logging
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import exchange_calendars as xcals
from sqlalchemy import create_engine, text

# QuantDB factor describe 结果缓存（TTL 300s）
# describe() 会全量扫描 parquet 求 min/max/schema，单次 ~2.6s；
# 预检/就绪检查高频调用时缓存以避免阻塞单 worker 事件循环。
_DESCRIBE_TTL = 300.0
_describe_cache: dict[str, tuple[float, Any]] = {}
_describe_lock = threading.Lock()


def _describe_cache_key(reader, source: str) -> str:
    """缓存键 = 数据目录 + 因子源。

    只按 source 做键会让三市场互相污染：api 是单进程服务 CN/HK/US，
    CN 预检写入 ``l1_factors`` 后，HK/US 在 TTL 内直接读到 CN 的 schema_hash
    与日期范围 —— 港美股硬门禁报「QuantDB schema hash differs from model
    metadata」，前端「立即执行」按钮置灰，且 300 秒内不可恢复。
    """
    data_dir = str(getattr(reader, "data_dir", "") or "").rstrip("/")
    market = str(getattr(reader, "market", "") or "")
    return f"{data_dir}::{market}::{source}"


def _cached_describe(reader, source: str) -> Any:
    now = time.monotonic()
    key = _describe_cache_key(reader, source)
    with _describe_lock:
        hit = _describe_cache.get(key)
        if hit and now - hit[0] < _DESCRIBE_TTL:
            return hit[1]
    status = reader.describe(source)
    with _describe_lock:
        _describe_cache[key] = (time.monotonic(), status)
    return status
from sqlalchemy.orm import sessionmaker

from backend.services.engine.services.event_stream import EngineSignalStreamPublisher
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.training_runtime import rebase_container_path, repo_root_dir, resolve_feature_snapshot_dir

logger = logging.getLogger(__name__)

#: ``create_task`` 的返回值必须有强引用：否则任务可能在完成前被 GC（Python 文档明示）。
#: 同步上下文（celery/线程池）走 ``asyncio.run``，不进这个集合。
_BACKGROUND_PUSH_TASKS: set[asyncio.Task] = set()

# 写库并发控制：**不在本模块做**。
#
# 曾有一个模块级 ``threading.Lock()``（`_INFER_PERSIST_LOCK`）号称「把写库串行化」。
# 它是**进程内**锁，而 Celery 是 ``--concurrency=4`` prefork（多个 fork 各持一把），
# 对「多 worker 并发写同一张表」零保护；且写库内是纯 asyncpg 同步会话，
# 单进程内本就无并发。真正防同日同模型重复推理的是 Redis 锁
# （``backend.shared.inference_lock``，见 ``execute()``），跨进程有效。
# 保留此说明以防有人再加一把无效锁。


def _coerce_trade_date(value: Any) -> date | None:
    """``YYYY-MM-DD`` 字符串 / ``date`` / ``datetime`` → ``date``；解析不了返回 ``None``。

    推理链路上交易日一路以字符串传递（``prediction_trade_date``），而 QuantDB 取价
    要按 ``date`` 比较；只有 ``None`` 一种「不可用」语义，调用方据此跳过兜底。
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _resolve_quantdb_data_dir() -> str:
    """QuantDB 因子数据目录：QUANTDB_DATA_DIR → QM_QUANTDB_DATA_DIR → hub 统一解析。

    历史默认值 /app/data/quantdb 在容器内不存在（真实挂载为 /data/quantdb），
    曾导致 quantdb_factors 模型推理前置检查永远失败、推理按钮置灰。
    """
    for key in ("QUANTDB_DATA_DIR", "QM_QUANTDB_DATA_DIR"):
        val = os.getenv(key, "").strip()
        if val and Path(val).is_dir():
            return val
    try:
        from backend.services.engine.data_platform.quantdb_hub import _resolve_data_dir
        return str(_resolve_data_dir())
    except Exception:  # noqa: BLE001
        return "/data/quantdb"


def _resolve_model_market(meta: dict) -> str:
    """从模型 metadata 解析所属市场（默认 CN），与 ``_resolve_market_factor_data_dir`` 同源。

    QuantDBFactorReader 的 market 决定 ``validate_source`` 的校验口径
    （CUSTOM 只扫因子列、不强制 OHLCV），解析目录与校验口径必须取同一个市场，
    否则自定义数据集训练的模型会被按常规市场口径误判为不可用。
    """
    try:
        from backend.services.engine.data_platform.quantdb_factor_reader import normalize_market

        return normalize_market(str((meta.get("context") or {}).get("market") or "CN"))
    except Exception:  # noqa: BLE001
        return "CN"


#: 只是「数据集选择器」、不是交易市场的取值。写库/健康/交易台都按交易市场取数，
#: 直接落这类值会让信号对自己市场不可见（2026-11-19：CUSTOM 模型 3277 条批量信号
#: 被 CN 过滤掉，证据矩阵信号环判 fail）。
_DATASET_ONLY_MARKETS = {"CUSTOM"}


def _resolve_persist_market(model_market: str, meta: dict) -> str:
    """落库用**交易市场**（CN/HK/US/…），不写数据集选择器（CUSTOM）。

    优先显式 ``context.universe_market`` / ``trading_market``；否则按基准指数
    前缀推断（SH/SZ/BJ → CN）；都不可用时回落 CN（当前自定义合并库仅由 A 股构成）。
    数据根不受影响：``quantdb_dir`` pin 仍指向自定义库。
    """
    mk = str(model_market or "").upper().strip()
    if mk and mk not in _DATASET_ONLY_MARKETS:
        return "CN" if mk == "A" else mk
    ctx = meta.get("context") if isinstance(meta.get("context"), dict) else {}
    for key in ("universe_market", "trading_market"):
        val = str(meta.get(key) or ctx.get(key) or "").upper().strip()
        if val and val not in _DATASET_ONLY_MARKETS:
            return "CN" if val == "A" else val
    bench = str(ctx.get("benchmark") or meta.get("benchmark") or "").upper()
    if bench.startswith(("SH", "SZ", "BJ")) or bench.endswith((".SH", ".SZ", ".BJ")):
        return "CN"
    return "CN"


def _known_empty_columns(library: str) -> frozenset[str]:
    """该库在物化契约里登记的「已知空列」：整列空属已知，推理按 0 填充放行。

    与 ``backend/scripts/factor_materialize/contract.py`` **共用同一份登记**：

    - ``KNOWN_EMPTY_COLUMNS``：结构性空列；
    - ``DATA_BLOCKED_COLUMNS``：上游断供导致的临时空列（如 factor1300 的
      f13_1128——2026-11-06 收入表刷新丢了 total_operating_cost，分子的
      rev_ttm−cogs_ttm 整列为空）。

    物化闸门早已对这些列放行（否则整库停更）；推理闸门若不看登记，会把用了
    这些列的模型永久锁死（预检「整列为空」，2026-12-03 实测融合模型被
    f13_1128 卡住）。**未知**空列仍按硬失败处理——那正是 2026-11-28
    fused189 27 列全空事故要抓的形态。登记一旦恢复（数据回补）必须同步删除，
    否则这里会继续放行。
    """
    try:
        from backend.scripts.factor_materialize.contract import (
            DATA_BLOCKED_COLUMNS,
            KNOWN_EMPTY_COLUMNS,
        )
    except Exception:  # noqa: BLE001 - 契约不可用时不放行（fail-closed）
        return frozenset()
    return frozenset(KNOWN_EMPTY_COLUMNS) | frozenset(
        DATA_BLOCKED_COLUMNS.get(library, ())
    )


def _resolve_market_factor_data_dir(meta: dict) -> str:
    """解析模型直读因子的数据根目录：metadata.quantdb_dir（训练时 pin）优先，否则按市场。

    pin 优先必须与推理模板 ``_quantdb_reader`` 的取数口径一致 —— 脚本实际读的是
    pin 目录，就绪检查/环境变量却按市场默认目录，两者不一致时会读错目录，
    表现为门禁失败后**静默兜底到系统模型**（跨市场迁移、自定义数据集训练的模型
    注册进常规市场时最容易踩到）。
    """
    pinned = str(meta.get("quantdb_dir") or "").strip()
    if pinned and Path(pinned).is_dir():
        return pinned
    try:
        from backend.services.engine.data_platform.quantdb_factor_reader import (
            market_data_dir, normalize_market,
        )
        market = normalize_market(
            str((meta.get("context") or {}).get("market") or "CN")
        )
        path = market_data_dir(market)
        return str(path) if path.is_dir() else _resolve_quantdb_data_dir()
    except Exception:  # noqa: BLE001
        return _resolve_quantdb_data_dir()

_PARQUET_TEMPLATE_MARKERS = (
    "QuantMind Parquet 数据源推理脚本 (inference.py 模板)",
    "QuantMind Parquet 数据源推理脚本\n=================================\n由训练流水线自动生成",
)

# 融合模型脚本特征（ensemble_src 模板头）。融合脚本也需要每次推理前
# 从最新模板同步（DL 源模型委派、窗口截断等修复），但标记与 parquet 模板不同，
# 必须单独识别，否则会被 parquet 模板误覆盖。
_ENSEMBLE_SRC_MARKERS = (
    "QuantMind 融合模型推理脚本 (inference_ensemble_src.py)",
    "融合模型推理脚本 (inference_ensemble_src.py)",
)

# 默认超时 3600 秒（1 小时），可通过环境变量覆盖
_SCRIPT_TIMEOUT_SEC = int(os.getenv("INFERENCE_SCRIPT_TIMEOUT_SEC", "3600"))
_DEFAULT_FEATURE_DIM = int(os.getenv("INFERENCE_DEFAULT_FEATURE_DIM", "48"))
_MIN_READY_SYMBOLS = int(os.getenv("INFERENCE_MIN_READY_SYMBOLS", "3000"))
_MIN_READY_RATIO = float(os.getenv("INFERENCE_MIN_READY_RATIO", "0.9"))
_MIN_READY_FLOOR = int(os.getenv("INFERENCE_MIN_READY_FLOOR", "100"))
_PREDICTION_RETENTION_DAYS = int(os.getenv("INFERENCE_PREDICTION_RETENTION_DAYS", "730"))

# Redis 标记键：记录当日推理已完成
_COMPLETED_REDIS_KEY_PREFIX = "qm:inference:completed"


@dataclass
class ExecutionResult:
    success: bool
    exit_code: int
    stdout: str
    stderr: str
    signals_count: int = 0
    run_id: str = ""
    error: str = ""
    signals: list[dict] = field(default_factory=list)
    fallback_used: bool = False  # True = 兜底模型脚本实际执行
    fallback_reason: str = ""  # 触发兜底的原因描述
    failure_stage: str = ""  # main_script/fallback_script/output_parse
    active_model_id: str = ""
    active_data_source: str = ""
    data_trade_date: str = ""
    prediction_trade_date: str = ""
    # 由 InferenceRouterService 在执行后写入的执行元信息（此处声明默认值，
    # 避免只在 router 链路赋值、直接读取时 AttributeError）
    execution_mode: str = ""
    model_switch_used: bool = False
    model_switch_reason: str = ""


class InferenceScriptRunner:
    """执行模型目录中的 inference.py 并处理结果。

    执行顺序：
    1. 主模型推理脚本（默认 inference.py）
       - exit 0 → 成功
       - exit 1 → 致命失败，返回错误
       - exit 2 → 数据质量不足，自动执行兜底模型脚本
    2. 兜底模型推理脚本（默认 inference.py）
       - exit 0 → 兜底成功，结果标记 fallback_used=True
       - 非 0   → 兜底失败，返回错误

    注：系统内置 model_qlib/兜底模型已废弃，仅在显式配置
    fallback_model_dir/fallback_model_id 时兜底才有意义。
    """

    # exit code 2: 数据质量不足，触发兜底
    _EXIT_DATA_QUALITY = 2

    def __init__(
        self,
        models_production: str | None = None,
        *,
        primary_model_dir: str | None = None,
        fallback_model_dir: str | None = None,
        primary_data_dir: str | None = None,
        fallback_data_dir: str | None = None,
        primary_model_id: str | None = None,
        fallback_model_id: str | None = None,
        primary_script_name: str | None = None,
        fallback_script_name: str | None = None,
        enable_fallback: bool = True,
    ):
        self.enable_fallback = enable_fallback
        # `models_production` 为历史兼容参数，等价于 primary_model_dir。
        # 系统内置 model_qlib/alpha158 已废弃，不再有隐式默认模型。
        resolved_primary = (
            primary_model_dir
            or models_production
            or os.getenv("MODELS_PRODUCTION", "/app/models/production")
        )
        self.primary_model_dir = Path(resolved_primary)
        # 兜底模型目录：容器内 /app/models/production/alpha158，便携包为
        # <包根>/models/production/alpha158（历史上硬编码 /app，便携包兜底永远找不到）
        self.fallback_model_dir = Path(
            fallback_model_dir
            or os.getenv("MODELS_FALLBACK_PRODUCTION", "")
            or str(repo_root_dir() / "models" / "production" / "alpha158")
        )
        self.primary_data_dir = self._normalize_provider_uri(
            str(primary_data_dir or os.getenv("QLIB_PRIMARY_DATA_PATH", ""))
        )
        self.fallback_data_dir = self._normalize_provider_uri(
            str(fallback_data_dir or os.getenv("QLIB_FALLBACK_DATA_PATH", ""))
        )
        self.primary_model_id = str(
            primary_model_id or os.getenv("PRIMARY_MODEL_ID", "")
        )
        self.fallback_model_id = str(
            fallback_model_id or os.getenv("FALLBACK_MODEL_ID", "")
        )
        self.primary_script_name = str(
            primary_script_name or os.getenv("INFERENCE_PRIMARY_SCRIPT", "inference.py")
        )
        self.fallback_script_name = str(
            fallback_script_name
            or os.getenv("INFERENCE_FALLBACK_SCRIPT", "inference.py")
        )

    @staticmethod
    def _normalize_provider_uri(provider_uri: str) -> str:
        """
        规范化 Qlib provider uri，避免相对路径在子进程 cwd 下被错误解析。

        规则：
        1) 若能在候选路径中命中真实目录，返回该绝对路径；
        2) 相对路径默认转换为 <仓库根>/<path>（容器内即 /app/<path>）。
        """
        raw = str(provider_uri or "").strip()
        if not raw:
            from backend.shared.qlib_paths import resolve_qlib_provider_uri
            raw = resolve_qlib_provider_uri()

        candidates: list[Path] = []
        p = Path(raw)
        if p.is_absolute():
            candidates.append(p)
            # 容器内构建的 metadata 常写死 /app/...；便携包/本机按仓库根重定位
            rebased = rebase_container_path(raw)
            if rebased is not None:
                candidates.append(rebased)
        else:
            candidates.append(repo_root_dir() / p)
            candidates.append(Path("/app") / p)
            candidates.append(p)

        seen = set()
        for c in candidates:
            key = str(c)
            if key in seen:
                continue
            seen.add(key)
            if c.exists():
                return str(c)

        if p.is_absolute():
            return raw
        return str(repo_root_dir() / p)

    # ------------------------------------------------------------------
    # 公开方法
    # ------------------------------------------------------------------

    def check_script_exists(self) -> bool:
        """检查主模型推理脚本是否存在。"""
        script = self.primary_model_dir / self.primary_script_name
        return script.is_file()

    def check_fallback_script_exists(self) -> bool:
        """检查兜底模型推理脚本是否存在。"""
        script = self.fallback_model_dir / self.fallback_script_name
        return script.is_file()

    def _resolve_expected_feature_dim(self) -> int:
        """
        解析主模型期望特征维度。
        优先级：
        1) metadata.json 中 feature_count
        2) feature_schema.json 中 features 长度
        3) inference.py 顶部注释中的“XX 特征”
        4) 环境变量默认值（48）
        """
        metadata_path = self.primary_model_dir / "metadata.json"
        if metadata_path.is_file():
            try:
                meta = json.loads(metadata_path.read_text(encoding="utf-8"))
                for key in ("feature_count", "feature_dim", "input_dim"):
                    val = meta.get(key)
                    if isinstance(val, int) and val > 0:
                        return val
                feature_columns = meta.get("feature_columns")
                if isinstance(feature_columns, list) and feature_columns:
                    return len(feature_columns)
                input_spec = meta.get("input_spec")
                if isinstance(input_spec, dict):
                    tensor_shape = input_spec.get("tensor_shape")
                    if isinstance(tensor_shape, list) and len(tensor_shape) >= 3:
                        try:
                            dim = int(tensor_shape[2] or 0)
                            if dim > 0:
                                return dim
                        except Exception:
                            pass
                model_info = meta.get("model_info") if isinstance(meta, dict) else None
                if isinstance(model_info, dict):
                    for key in ("feature_count", "feature_dim", "input_dim"):
                        val = model_info.get(key)
                        if isinstance(val, int) and val > 0:
                            return val
                    feature_columns = model_info.get("feature_columns")
                    if isinstance(feature_columns, list) and feature_columns:
                        return len(feature_columns)
            except Exception:
                pass

        schema_path = self.primary_model_dir / "feature_schema.json"
        if schema_path.is_file():
            try:
                schema = json.loads(schema_path.read_text(encoding="utf-8"))
                if isinstance(schema, dict):
                    for key in ("features", "feature_columns", "columns"):
                        cols = schema.get(key)
                        if isinstance(cols, list) and cols:
                            return len(cols)
            except Exception:
                pass

        main_script = self.primary_model_dir / self.primary_script_name
        if main_script.is_file():
            try:
                text_part = main_script.read_text(encoding="utf-8", errors="ignore")[
                    :4000
                ]
                match = re.search(r"(\d+)\s*特征", text_part)
                if match:
                    dim = int(match.group(1))
                    if dim > 0:
                        return dim
            except Exception:
                pass

        return _DEFAULT_FEATURE_DIM

    def _read_primary_metadata(self) -> dict:
        """读取主模型 metadata.json，失败返回空字典。"""
        meta_path = self.primary_model_dir / "metadata.json"
        if meta_path.is_file():
            try:
                return json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _try_deploy_parquet_template(self, script_path: Path) -> bool:
        """
        当 parquet 模型缺少 inference.py 时，自动从内置模板写入。
        成功返回 True，失败返回 False（不影响主流程）。
        """
        template_path = Path(__file__).parent / "templates" / "inference_parquet.py"
        if not template_path.is_file():
            logger.warning(
                "[InferenceScriptRunner] parquet 推理模板不存在: %s", template_path
            )
            return False
        try:
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text(
                template_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
            logger.info(
                "[InferenceScriptRunner] 已自动写入 parquet 推理脚本: %s", script_path
            )
            return True
        except Exception as exc:
            logger.warning("[InferenceScriptRunner] 自动写入推理脚本失败: %s", exc)
            return False

    def _try_deploy_ensemble_src_template(self, script_path: Path) -> bool:
        """融合模型 inference.py：从 ensemble_src 模板写入/同步。"""
        template_path = (
            Path(__file__).parent / "templates" / "inference_ensemble_src.py"
        )
        if not template_path.is_file():
            logger.warning(
                "[InferenceScriptRunner] 融合推理模板不存在: %s", template_path
            )
            return False
        try:
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text(
                template_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
            logger.info(
                "[InferenceScriptRunner] 已同步融合推理脚本: %s", script_path
            )
            return True
        except Exception as exc:
            logger.warning("[InferenceScriptRunner] 同步融合推理脚本失败: %s", exc)
            return False

    @staticmethod
    def _is_managed_parquet_template(script_path: Path) -> bool:
        if not script_path.is_file():
            return False
        try:
            text = script_path.read_text(encoding="utf-8", errors="ignore")
            if not any(marker in text for marker in _PARQUET_TEMPLATE_MARKERS):
                return False
            # 融合模板的 _sync_member_script 注释里也含 parquet marker 字符串，
            # 必须用 ensemble marker 排除，否则融合脚本会被误覆写成 parquet 模板。
            return not any(marker in text for marker in _ENSEMBLE_SRC_MARKERS)
        except Exception:
            return False

    def _ensure_parquet_template_script(self, script_path: Path) -> bool:
        """为平台托管的 parquet inference.py 同步最新模板。"""
        if not script_path.is_file():
            return self._try_deploy_parquet_template(script_path)

        if not self._is_managed_parquet_template(script_path):
            return True

        return self._try_deploy_parquet_template(script_path)

    @staticmethod
    def _resolve_primary_active_data_source(primary_meta: dict[str, object]) -> str:
        data_source = str(primary_meta.get("data_source") or "").lower()
        if data_source == "parquet":
            return str(resolve_feature_snapshot_dir(primary_meta.get("data_dir")))
        if data_source == "quantdb_factors":
            return _resolve_market_factor_data_dir(primary_meta)
        try:
            from backend.shared.qlib_paths import resolve_qlib_provider_uri
            return resolve_qlib_provider_uri("CN")
        except Exception:
            return str(os.getenv("QLIB_PRIMARY_DATA_PATH", "db/qlib_data"))

    def query_readiness(self, trade_date: str) -> tuple[str, dict]:
        """按 ``data_source`` 分派就绪检查，返回 ``(展示标签, 结果)``。

        唯一分派表：推理前检与运维体检脚本（`scripts/diagnose/model_readiness_audit.py`）
        共用同一份，避免两边各写一条 if/elif 链、然后慢慢分叉成两种门禁。
        """
        meta = self._read_primary_metadata()
        # 融合模型：按**成员**各自的数据面检查。成员的合并数据面
        # （quantdb_dir/factor_source 多数票）可能指向一个实际不存在的组合，
        # 用合并值判就绪会让模型「建得出来但永远点不动」。
        if (
            meta.get("is_ensemble")
            or str(meta.get("model_type") or "").lower() == "ensemble"
            or str(meta.get("framework") or "").lower() == "ensemble"
        ):
            return "融合成员数据就绪", self._query_ensemble_readiness(
                trade_date=trade_date
            )
        data_source = str(meta.get("data_source") or "").lower()
        if data_source == "quantdb_factors":
            return "QuantDB 因子数据就绪", self._query_quantdb_readiness(trade_date=trade_date)
        if data_source == "parquet":
            return "历史 Parquet 数据就绪", self._query_parquet_readiness(trade_date=trade_date)
        if data_source in ("qlib", "qlib_bin", "bin"):
            return "Qlib 二进制数据就绪", self._query_qlib_readiness(trade_date=trade_date)
        return "当日数据覆盖就绪", self._query_dimension_readiness(
            trade_date=trade_date, expected_dim=self._resolve_expected_feature_dim()
        )

    def _query_ensemble_readiness(self, trade_date: str | None = None) -> dict:
        """融合模型就绪检查：逐成员按其自身数据面检查（不再用合并数据面）。

        为什么不能沿用合并 metadata：``_inherit_data_plane_from_members`` 对
        ``quantdb_dir`` / ``factor_source`` **分别**取多数票，跨数据面成员会拼出
        不存在的组合。2026-12-03 实锤：成员分别在 /data/quantcustom(fused189)、
        /data/quantdb(factor_dictionary)、/data/quantdb(l1_factors)，合并结果
        ``/data/quantcustom + factor_dictionary`` → 预检「No parquet files found」，
        融合模型永远点不动（而每个成员各自都是就绪的）。

        日期回退口径：成员数据日不一致时，``latest_available_date`` 取成员最新
        可用日的**最小值**——融合要求所有成员在同一交易日都有数据。
        """
        import json as _json

        model_dir = Path(self.primary_model_dir)
        config_path = model_dir / "ensemble_config.json"
        if not config_path.is_file():
            return {
                "ready": False,
                "detail": f"ensemble_config.json 不存在: {config_path}",
            }
        try:
            config = _json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ready": False, "detail": f"ensemble_config.json 读取失败: {exc}"}

        members = config.get("models") or []
        if not members:
            return {"ready": False, "detail": "ensemble_config.json 没有成员模型"}

        stale: list[tuple[str, str]] = []  # (最新可用日, 成员 id)
        for member in members:
            mid = str(member.get("model_id") or "?")
            member_dir = Path(str(member.get("model_dir") or ""))
            if not member_dir.is_dir():
                return {
                    "ready": False,
                    "detail": f"成员 {mid} 模型目录不存在: {member_dir}",
                }
            try:
                member_meta = _json.loads(
                    (member_dir / "metadata.json").read_text(encoding="utf-8")
                )
            except (OSError, ValueError) as exc:
                return {
                    "ready": False,
                    "detail": f"成员 {mid} metadata 读取失败: {exc}",
                }
            # 嵌套融合模板不支持（load_source_model 不认 ensemble_config.json），
            # 检查层直接点名，不让它到运行期才炸。
            if (
                member_meta.get("is_ensemble")
                or str(member_meta.get("model_type") or "").lower() == "ensemble"
            ):
                return {
                    "ready": False,
                    "detail": f"成员 {mid} 本身是融合模型（暂不支持嵌套融合）",
                }
            sub_runner = InferenceScriptRunner(
                primary_model_dir=str(member_dir),
                primary_data_dir=_resolve_market_factor_data_dir(member_meta),
                primary_model_id=mid,
            )
            _, member_ready = sub_runner.query_readiness(trade_date=trade_date)
            if not member_ready.get("ready"):
                latest = member_ready.get("latest_available_date")
                if latest:
                    # 数据滞后：先收集各成员的最新可用日，取最小者供日期回退
                    stale.append((str(latest), mid))
                    continue
                return {
                    "ready": False,
                    "detail": f"成员 {mid}: {member_ready.get('detail') or '未就绪'}",
                }
        if stale:
            common = min(d for d, _ in stale)
            detail = "、".join(f"{mid}={d}" for d, mid in stale)
            return {
                "ready": False,
                "reason": "member_factor_stale",
                "detail": (
                    f"融合成员数据未覆盖请求日 {trade_date}：{detail}"
                    f"（取最早 {common}；融合需要全部成员同日有数据）"
                ),
                "latest_available_date": common,
            }
        return {"ready": True, "detail": "ok"}

    def _query_quantdb_readiness(self, trade_date: str) -> dict:
        meta = self._read_primary_metadata()
        try:
            from backend.services.engine.data_platform.quantdb_factor_reader import QuantDBFactorReader
            data_dir = Path(_resolve_market_factor_data_dir(meta))
            # market 必须与目录解析同源：CUSTOM 市场只扫描因子列、不强制 OHLCV，
            # 用默认 CN 口径校验自定义数据集会把合规模型误判为不可用。
            reader = QuantDBFactorReader(data_dir, market=_resolve_model_market(meta))
            source = str(meta.get("factor_source") or "l1_l2_factors")
            # describe() 会全量扫描 parquet 求 min/max，开销大；做 TTL 缓存避免每次预检 2.6s
            status = _cached_describe(reader, source)
            if not status.ready:
                return {
                    "ready": False,
                    "detail": (
                        f"QuantDB {source} 不可用: "
                        + (", ".join(status.missing_required) or status.reason or "未知原因")
                    ),
                }
            # 越界时返回最新可用日期，供 precheck/run 自动回退到数据覆盖范围
            if trade_date:
                if status.max_date and trade_date > status.max_date:
                    return {
                        "ready": False,
                        "reason": "factor_stale",
                        "detail": (
                            f"因子源 {source} 最新只到 {status.max_date}，请求 {trade_date} "
                            "超出范围；请先物化该因子库再推理（这不是模型坏了）"
                        ),
                        "latest_available_date": status.max_date,
                    }
                if status.min_date and trade_date < status.min_date:
                    return {
                        "ready": False,
                        "detail": f"QuantDB {source} 最早 {status.min_date}，请求 {trade_date} 早于数据起点",
                        "latest_available_date": status.min_date,
                    }
            # 可用性判据 = 「模型要用的列是否都能按名取到」，而不是「整库列集一字不差」。
            #
            # schema_hash 是 `sha256("\n".join(column_names))` —— 只覆盖**列名集合**，
            # 不含取值口径。它能抓到的两类问题里，「列被删/改名」已被下面的
            # missing 检查更准确地覆盖（且会指名道姓），而「列被新增」对按名取数的
            # 推理脚本无害。反过来拿它当硬闸门的代价很大：因子库每加一列（实测
            # quantcustom 从 273 涨到 282，多出的 9 列全是 OHLCV 基础列）就把全部
            # 存量模型锁死，表现为「注册表里 ready、点下去必然失败」。
            #
            # 所以：缺列 ⇒ 硬失败；仅仅哈希不同 ⇒ 放行但带上 drift 标记，
            # 由 precheck 渲染成 soft 项。漂移必须可见，但不必可阻断。
            #
            # 已知缺口（本检查覆盖不到）：列名不变而**取值口径**变了（量纲、复权、
            # 单位）——哈希只看列名，抓不到，推理会静默出错。这类只能靠数据侧
            # 单位契约与金样回归守，别指望这道门。
            schema_hash = str(meta.get("factor_schema_hash") or "")
            hash_drift = bool(schema_hash) and schema_hash != status.schema_hash
            # 跨库组合（库:列）须逐库对照列集：拿锚库列名判定会把副库特征整体误判
            # 为缺失。复用推理侧同一 describe 缓存，锚库不重复全量扫描。
            from backend.services.engine.data_platform.quantdb_factor_reader import (
                split_features_by_availability,
                split_qualified_source,
            )

            field_sources = {
                str(k): str(v) for k, v in (meta.get("factor_field_sources") or {}).items()
            }
            # 判据必须对齐**执行侧真正要读的列**：执行读 feature_columns（旧键
            # features），映射只是「逻辑名 → 物理列」的解析表。只遍历映射的话，
            # 映射为空的老模型（实测 87 个里 16 个：HK l1_factors，各 8 特征）
            # 整个检查被跳过 → 预检绿灯、跑起来缺列 exit 2，正是本检查要消灭的症状。
            features = list(meta.get("feature_columns") or meta.get("features") or [])
            if not features:
                features = list(field_sources)
            _, missing_features = split_features_by_availability(
                reader,
                features,
                field_sources,
                anchor=source,
                columns_of=lambda lib: _cached_describe(reader, lib).columns,
            )
            if missing_features:
                # 报「取不到的列」而非特征键：跨库条目的键与列名常常不同名，
                # 只说特征键（如 f1）无从定位到底缺哪一列。
                missing = [field_sources.get(name, name) for name in missing_features]
                return {
                    "ready": False,
                    "detail": f"missing mapped fields: {missing[:5]}",
                }
            # 列在 schema 里、但当日整列为空，同样是「没有原始因子数据」：
            # 推理端会拿 NaN→0 填充，产出的分数看着正常却没有依据（2026-11-28
            # fused189 11-27 有 27 列全空，正是这种形态）。只拦**整列全空**，
            # 不按个股缺失率拦——正常因子的稀疏覆盖不该被误杀。
            # 物化契约里登记过的空列（KNOWN_EMPTY / DATA_BLOCKED）放行：那是
            # 已知的上游断供，挡在这里只会让模型永久无法推理；事实带进结果面，
            # 由 precheck 渲染成 soft 项。
            known_empty: list[str] = []
            if features and trade_date:
                try:
                    day_frame = reader.read_day(
                        source,
                        features=features,
                        trade_date=trade_date,
                        feature_sources=field_sources or None,
                    )
                except Exception as exc:  # noqa: BLE001 - 读不到就当数据不可用
                    return {
                        "ready": False,
                        "reason": "factor_read_failed",
                        "detail": (
                            f"因子源 {source} 在 {trade_date} 读取失败（{exc}）；"
                            "请先物化该因子库再推理（这不是模型坏了）"
                        ),
                    }
                empty_cols = [
                    name
                    for name in features
                    if name in day_frame.columns and not day_frame[name].notna().any()
                ]
                if empty_cols:
                    unexpected: list[str] = []
                    for name in empty_cols:
                        lib, _column = split_qualified_source(
                            field_sources.get(name, name)
                        )
                        if name in _known_empty_columns(lib or source):
                            known_empty.append(name)
                        else:
                            unexpected.append(name)
                    if unexpected:
                        # 空列多来自**副库停更**（如 fused189 / tianfeng_daily
                        # 还停在 T-1）。给出这些库的最早最新日，precheck 的日期
                        # 回退才有落点——否则只显示「整列为空」，用户不知道该
                        # 退到哪一天（2026-12-03 实测：请求 12-02 时融合模型
                        # 因此无日期回退，只能报死）。
                        libs: set[str] = {source}
                        for name in unexpected:
                            lib, _column = split_qualified_source(
                                field_sources.get(name, name)
                            )
                            libs.add(lib or source)
                        lib_dates: list[str] = []
                        for lib in sorted(libs):
                            try:
                                latest = _cached_describe(reader, lib).max_date
                            except Exception:  # noqa: BLE001 - 探不到就不回退
                                continue
                            if latest:
                                lib_dates.append(str(latest))
                        payload: dict = {
                            "ready": False,
                            "reason": "factor_empty_columns",
                            "detail": (
                                f"因子源 {source} 在 {trade_date} 有 "
                                f"{len(unexpected)} 个所需列整列为空"
                                f"（{', '.join(unexpected[:5])}…）；"
                                "没有原始因子数据推理出来的结果不可用，请先物化"
                                "该因子库（这不是模型坏了）"
                            ),
                        }
                        fallback = min(lib_dates) if lib_dates else None
                        if fallback and trade_date and fallback < trade_date:
                            payload["latest_available_date"] = fallback
                        return payload
            result: dict = {"ready": True, "detail": "ok"}
            if known_empty:
                result["known_empty_columns"] = known_empty
            if hash_drift:
                result["schema_drift"] = {
                    "recorded": schema_hash[:16],
                    "current": str(status.schema_hash or "")[:16],
                    "columns": len(status.columns or []),
                }
            return result
        except Exception as exc:
            return {"ready": False, "detail": f"QuantDB unavailable: {exc}"}

    def _query_parquet_readiness(self, trade_date: str) -> dict:
        """
        Parquet 数据源就绪检查。
        当模型 metadata.json 中 data_source=parquet 时使用，
        检查对应年份的 parquet 文件是否存在且含有目标日期的数据。
        """
        meta = self._read_primary_metadata()
        # 解析 parquet 数据目录（metadata 的 data_dir 优先，支持相对路径/容器绝对路径重定位）
        parquet_dir = resolve_feature_snapshot_dir(meta.get("data_dir"))

        # Market-aware parquet file resolution
        market = ""
        ctx = meta.get("context")
        if isinstance(ctx, dict):
            market = str(ctx.get("market", "")).upper()

        _MARKET_PARQUET: dict[str, str] = {
            "HK": "model_features_hk.parquet",
            "US": "model_features_us.parquet",
            "CRYPTO": "model_features_crypto.parquet",
            "FUTURES": "model_features_futures.parquet",
        }

        parquet_path = None
        if market in _MARKET_PARQUET:
            p = parquet_dir / _MARKET_PARQUET[market]
            if p.exists():
                parquet_path = p

        if parquet_path is None:
            year = int(trade_date[:4])
            parquet_path = parquet_dir / f"model_features_{year}.parquet"

        if not parquet_path.exists():
            # Legacy fallback
            parquet_path = parquet_dir / "model_features.parquet"

        if not parquet_path.exists():
            return {
                "ready": False,
                "detail": f"parquet 文件不存在: {parquet_path}",
            }

        # 快速检查：读取 trade_date 列验证日期存在性（只读 trade_date 列，避免全量加载）
        try:
            import pandas as pd  # noqa: PLC0415

            df = pd.read_parquet(parquet_path, columns=["trade_date"], engine="pyarrow")
            df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
            rows = int((df["trade_date"] == trade_date).sum())
            ready = rows > 0
            result = {
                "ready": ready,
                "detail": (
                    f"parquet={parquet_path.name}, date={trade_date}, rows={rows}"
                    + ("" if ready else " (该日期无数据)")
                ),
            }
            if not ready:
                # 返回最新可用日期，供 precheck 自动回退
                latest = df["trade_date"].max()
                if latest:
                    result["latest_available_date"] = latest
                    result["detail"] += f", 最新可用={latest}"
            return result
        except Exception as exc:
            return {"ready": False, "detail": f"parquet 读取失败: {exc}"}

    def _query_qlib_readiness(self, trade_date: str) -> dict:
        """
        Qlib 二进制数据源就绪检查。
        检查 calendars/day.txt 是否包含目标日期。
        """
        provider_uri = self.primary_data_dir
        calendar_path = Path(provider_uri) / "calendars" / "day.txt"

        if not calendar_path.exists():
            return {
                "ready": False,
                "detail": f"qlib 日历文件不存在: {calendar_path}",
            }

        try:
            content = calendar_path.read_text(encoding="utf-8")
            if trade_date in content:
                return {
                    "ready": True,
                    "detail": f"qlib_data={provider_uri}, date={trade_date} (已在日历中找到)",
                }
            else:
                last_date = (
                    content.strip().splitlines()[-1] if content.strip() else "empty"
                )
                return {
                    "ready": False,
                    "detail": f"qlib_data={provider_uri}, date={trade_date} (未在日历中找到，最后日期={last_date})",
                }
        except Exception as exc:
            return {"ready": False, "detail": f"qlib 日历读取失败: {exc}"}

    @staticmethod
    def _resolve_ready_threshold(total_rows: int) -> int:
        if total_rows <= 0:
            return _MIN_READY_SYMBOLS
        ratio = min(max(_MIN_READY_RATIO, 0.0), 1.0)
        abs_target = min(_MIN_READY_SYMBOLS, total_rows)
        ratio_target = int(math.ceil(total_rows * ratio))
        required = min(abs_target, ratio_target)
        required = max(_MIN_READY_FLOOR, required)
        return min(required, total_rows)

    @staticmethod
    def _resolve_prediction_trade_date(data_trade_date: str, market: str = "A") -> str:
        """
        统一口径：
        - data_trade_date：用于读取特征的数据交易日 (T)
        - prediction_trade_date：信号生效交易日 (T+1)
        """
        from datetime import date as _date, timedelta

        market_upper = (market or "A").upper()

        # 加密货币 7×24，T+1 自然日
        if market_upper == "CRYPTO":
            try:
                d = _date.fromisoformat(str(data_trade_date)[:10])
                return (d + timedelta(days=1)).isoformat()
            except Exception:
                return str(data_trade_date)

        try:
            import exchange_calendars as xcals

            # FUTURES 走芝商所（与 model_training._MARKET_CALENDAR /
            # trading_calendar._MARKET_ALIASES 的 FUTURES→CME 同口径）；缺省仍 XSHG
            _MARKET_XCAL = {"A": "XSHG", "HK": "XHKG", "US": "XNYS", "FUTURES": "CME"}
            xcal_name = _MARKET_XCAL.get(market_upper, "XSHG")
            cal = xcals.get_calendar(xcal_name)
            # 将输入日期转换为下一个交易日
            nxt = cal.next_session(data_trade_date)
            return (
                nxt.date().isoformat()
                if hasattr(nxt, "date")
                else str(nxt).split(" ")[0]
            )
        except Exception as e:
            logger.warning(
                f"[InferenceScriptRunner] 计算预测日期失败，回退到 T+1 自然日: {e}"
            )
            # 兜底：如果日历解析失败，至少加 1 天（自然日）
            from datetime import datetime, timedelta

            dt = datetime.strptime(data_trade_date, "%Y-%m-%d")
            return (dt + timedelta(days=1)).strftime("%Y-%m-%d")

    def _query_dimension_readiness(self, trade_date: str, expected_dim: int) -> dict:
        # 使用同步驱动进行就绪度查询
        sync_db_url = os.getenv("DATABASE_URL", "")
        if "+asyncpg" in sync_db_url:
            sync_db_url = sync_db_url.replace("+asyncpg", "+psycopg2")
        if not sync_db_url.startswith("postgresql"):
            sync_db_url = (
                "postgresql+psycopg2://quantmind:quantmind2026@localhost:5432/quantmind"
            )
        sync_engine = create_engine(sync_db_url, pool_pre_ping=True, future=True)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=sync_engine)

        db = SessionLocal()
        try:
            # 切换为查询 stock_daily_latest，只要有基础行情数据即视为就绪
            row = (
                db.execute(
                    text(
                        """
                        SELECT
                            COUNT(*) FILTER (WHERE trade_date = :trade_date) AS total_rows,
                            COUNT(*) FILTER (WHERE trade_date = :trade_date AND close > 0) AS ready_rows
                        FROM stock_daily_latest
                        """
                    ),
                    {"trade_date": trade_date},
                )
                .mappings()
                .first()
            )

            total_rows = int((row or {}).get("total_rows") or 0)
            ready_rows = int((row or {}).get("ready_rows") or 0)
            required_ready = self._resolve_ready_threshold(total_rows)
            ready = total_rows > 0 and ready_rows >= required_ready
            detail = (
                f"trade_date={trade_date}, table=stock_daily_latest, "
                f"total_rows={total_rows}, ready_rows={ready_rows}, "
                f"required_ready={required_ready}"
            )
            return {"ready": ready, "detail": detail}
        except Exception as exc:
            return {"ready": False, "detail": f"dimension_readiness_query_error={exc}"}
        finally:
            db.close()

    # ------------------------------------------------------------------
    # 兜底执行
    # ------------------------------------------------------------------

    def _get_python_executable(self) -> str:
        """解析子进程使用的 Python 解释器路径。

        优先用当前解释器（sys.executable）：容器内它就是 /usr/local/bin/python3，
        与历史口径一致；便携包（免 Docker 本机直跑）和本地开发则是带齐依赖的
        运行时解释器。历史实现把 /usr/local/bin/python3、/usr/bin/python3 排在前
        面，便携包会挑到系统 python（无 lightgbm、pandas 版本不符），推理脚本
        报依赖错误或 QuantDB 读取失败，前端显示「脚本返回非零退出码」。
        """
        # 1. 优先检查环境变量
        env_py = os.getenv("PYTHON_EXECUTABLE")
        if env_py and Path(env_py).exists():
            return env_py
        # 2. 当前解释器（能跑起本进程，必然装齐了推理依赖）
        if sys.executable and Path(sys.executable).exists():
            return sys.executable
        # 3. 兜底：容器内常见路径
        for p in [
            "/usr/local/bin/python3",
            "/usr/bin/python3",
            "/usr/local/bin/python",
            "/usr/bin/python",
        ]:
            if Path(p).exists():
                return p
        # 4. 最后兜底使用 sys.executable
        return sys.executable

    def _get_subprocess_env(self) -> dict:
        """构造子进程运行环境，确保路径和库能被正确找到。

        必须与部署形态无关：容器内仓库根就是 /app，便携包（免 Docker 本机直跑）
        是解压目录。历史实现硬编码 "/app" 且用 ":" 拼 PYTHONPATH —— Windows 的
        PYTHONPATH 分隔符是 ";"，整串会被当作单个不存在的路径丢弃，子进程
        import backend.* 直接 ModuleNotFoundError，推理脚本 exit 1
        （前端显示「脚本返回非零退出码」）。与 local_process_orchestrator 口径一致。
        """
        env = os.environ.copy()
        # 确保 /usr/local/bin 在 PATH 中，许多 pip 包安装在这里（仅 POSIX）
        if os.name != "nt" and "/usr/local/bin" not in env.get("PATH", ""):
            env["PATH"] = "/usr/local/bin" + os.pathsep + env.get("PATH", "")

        # 保证子进程能从仓库根 import backend.*（容器内即 /app，便携包为解压目录）；
        # 保留既有条目并去重（便携包 start 脚本已注入包根）
        entries: list[str] = []
        for chunk in (str(repo_root_dir()), env.get("PYTHONPATH", "")):
            for part in chunk.split(os.pathsep):
                if part and part not in entries:
                    entries.append(part)
        env["PYTHONPATH"] = os.pathsep.join(entries)

        return env

    def _pool_filter_signals(
        self,
        signals: list[dict],
        *,
        pool_id: str | None,
        tenant_id: str,
        user_id: str,
        run_id: str,
    ) -> tuple[list[dict] | None, str | None]:
        """按全局股票池裁剪信号。返回 (kept, error_reason)：

        - 未指定池 → (signals, None)，不做任何过滤；
        - 池为空或零命中 → (None, 原因)，调用方须显式失败，
          **绝不静默退化为全市场**（与「单股补推」的宽松兜底刻意不同）。
        """
        if not pool_id:
            return signals, None

        from backend.shared.stock_pool.filters import filter_signals_by_pool
        from backend.shared.stock_pool.resolver import (
            ResolveContext,
            resolver as pool_resolver,
        )

        snapshot = pool_resolver.resolve_sync(
            pool_id,
            ResolveContext(tenant_id=tenant_id, user_id=user_id),
            strict=True,
        )
        outcome = filter_signals_by_pool(signals, snapshot)
        if outcome.empty_pool or outcome.empty_result:
            reason = "; ".join(outcome.warnings) or "池过滤后无信号"
            logger.error(
                "[InferenceScriptRunner] 池过滤失败 pool_id=%s run_id=%s: %s",
                pool_id,
                run_id,
                reason,
            )
            return None, reason
        logger.info(
            "[InferenceScriptRunner] 池过滤: kept=%d dropped=%d pool_id=%s "
            "checksum=%s run_id=%s",
            len(outcome.kept),
            outcome.dropped,
            outcome.pool_id,
            outcome.pool_checksum,
            run_id,
        )
        return outcome.kept, None

    def _execute_fallback(
        self,
        date: str,
        tenant_id: str,
        user_id: str,
        redis_client,
        run_id: str,
        v10_stderr: str,
        fallback_reason: str,
        prediction_trade_date: str,
        persist: bool = True,
        pool_id: str | None = None,
    ) -> ExecutionResult:
        """执行兜底模型推理脚本。persist=False 时只返回内存信号，不写库不发布。"""
        fallback_path = self.fallback_model_dir / self.fallback_script_name
        if not fallback_path.is_file():
            return ExecutionResult(
                success=False,
                exit_code=self._EXIT_DATA_QUALITY,
                stdout="",
                stderr=v10_stderr,
                error=f"v10 数据质量不足且兜底脚本不存在: {fallback_path}",
                run_id=run_id,
                fallback_used=False,
                fallback_reason=fallback_reason,
                failure_stage="fallback_script",
                active_model_id=self.fallback_model_id,
                active_data_source=self.fallback_data_dir,
                data_trade_date=date,
                prediction_trade_date=prediction_trade_date,
            )

        env = self._get_subprocess_env()
        env.update(
            {
                "MODEL_DIR": str(self.fallback_model_dir),
                "TRADE_DATE": date,
                "OUTPUT_FORMAT": "json",
                "QLIB_PROVIDER_URI": self.fallback_data_dir,
            }
        )

        out_file = self.fallback_model_dir / f"fallback_{run_id}.json"

        try:
            from backend.shared.notification_publisher import publish_notification

            publish_notification(
                user_id="system",
                tenant_id="default",
                title="触发兜底模型",
                content=f"由于 [{fallback_reason}] 触发了兜底机制，请尽快排查主模型和数据状态。",
                type="system",
                level="error",
            )
        except Exception as e:
            logger.warning("[InferenceScriptRunner] 发布兜底告警通知失败: %s", e)

        python_exec = self._get_python_executable()
        try:
            # 增加环境诊断
            diag_cmd = [
                python_exec,
                "-c",
                "import sys, os; print(f'SUB_PATH: {sys.path}'); import qlib; print(f'QLIB_OK: {qlib.__file__}')",
            ]
            diag_proc = subprocess.run(
                diag_cmd, capture_output=True, text=False, env=env, timeout=10
            )
            logger.info(
                f"[InferenceScriptRunner] 子进程环境诊断: stdout={diag_proc.stdout.decode('utf-8', errors='replace').strip()}, stderr={diag_proc.stderr.decode('utf-8', errors='replace').strip()}"
            )

            cmd = [
                python_exec,
                str(fallback_path),
                "--date",
                date,
                "--output",
                str(out_file),
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=False,
                cwd=str(self.fallback_model_dir),
                env=env,
                timeout=_SCRIPT_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired as exc:
            return ExecutionResult(
                success=False,
                exit_code=-1,
                stdout=(exc.stdout or b"").decode("utf-8", errors="replace"),
                stderr=(exc.stderr or b"").decode("utf-8", errors="replace"),
                error=f"兜底模型脚本超时 ({_SCRIPT_TIMEOUT_SEC}s)",
                run_id=run_id,
                fallback_used=True,
                fallback_reason=fallback_reason,
                failure_stage="fallback_script",
                active_model_id=self.fallback_model_id,
                active_data_source=self.fallback_data_dir,
                data_trade_date=date,
                prediction_trade_date=prediction_trade_date,
            )
        except Exception as exc:
            return ExecutionResult(
                success=False,
                exit_code=-1,
                stdout="",
                stderr="",
                error=f"兜底模型脚本启动失败: {exc}",
                run_id=run_id,
                fallback_used=True,
                fallback_reason=fallback_reason,
                failure_stage="fallback_script",
                active_model_id=self.fallback_model_id,
                active_data_source=self.fallback_data_dir,
                data_trade_date=date,
                prediction_trade_date=prediction_trade_date,
            )

        fb_stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
        fb_stderr = (
            v10_stderr + "\n--- fallback ---\n" + (proc.stderr or b"").decode("utf-8", errors="replace")
        ).strip()
        fb_exitcode = proc.returncode

        if fb_exitcode != 0:
            logger.error(
                f"[InferenceScriptRunner] 兜底模型脚本失败 exit={fb_exitcode}, run_id={run_id}"
            )
            return ExecutionResult(
                success=False,
                exit_code=fb_exitcode,
                stdout=fb_stdout,
                stderr=fb_stderr,
                error=f"兜底模型脚本返回非零退出码: {fb_exitcode}",
                run_id=run_id,
                fallback_used=True,
                fallback_reason=fallback_reason,
                failure_stage="fallback_script",
                active_model_id=self.fallback_model_id,
                active_data_source=self.fallback_data_dir,
                data_trade_date=date,
                prediction_trade_date=prediction_trade_date,
            )

        signals = self._parse_signals(str(out_file))
        if signals is None:
            return ExecutionResult(
                success=False,
                exit_code=0,
                stdout=fb_stdout,
                stderr=fb_stderr,
                error="兜底模型未能写入合法的 JSON 信号数组",
                run_id=run_id,
                fallback_used=True,
                fallback_reason=fallback_reason,
                failure_stage="fallback_script",
                active_model_id=self.fallback_model_id,
                active_data_source=self.fallback_data_dir,
                data_trade_date=date,
                prediction_trade_date=prediction_trade_date,
            )

        logger.info(
            f"[InferenceScriptRunner] 兜底模型成功，{len(signals)} 条信号, run_id={run_id}"
        )
        # 兜底路径同样必须过池（否则池过滤会被 exit=2 兜底静默绕过）
        kept, pool_error = self._pool_filter_signals(
            signals,
            pool_id=pool_id,
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
        )
        if kept is None:
            return ExecutionResult(
                success=False,
                exit_code=0,
                stdout=fb_stdout,
                stderr=fb_stderr,
                error=pool_error or "池过滤后无信号",
                run_id=run_id,
                fallback_used=True,
                fallback_reason=fallback_reason,
                failure_stage="pool_filter",
                active_model_id=self.fallback_model_id,
                active_data_source=self.fallback_data_dir,
                data_trade_date=date,
                prediction_trade_date=prediction_trade_date,
            )
        signals = kept
        if persist:
            persisted = self._persist_and_publish(
                run_id,
                prediction_trade_date,
                tenant_id,
                user_id,
                signals,
                active_model_id=self.fallback_model_id,
                data_trade_date=date,
                market="CN",  # alpha158 兜底仅 CN 链路
                # 兜底+池组合同样局部覆盖，避免池 run 清空同日全市场信号
                partial=bool(pool_id),
            )
            if not persisted:
                return ExecutionResult(
                    success=False,
                    exit_code=1,
                    stdout=fb_stdout,
                    stderr=fb_stderr,
                    signals_count=0,
                    run_id=run_id,
                    error="兜底推理明细写库失败（事务已回滚，engine_signal_scores 无本批次数据）",
                    failure_stage="persist",
                    fallback_used=True,
                    fallback_reason=fallback_reason,
                    active_model_id=self.fallback_model_id,
                    active_data_source=self.fallback_data_dir,
                    data_trade_date=date,
                    prediction_trade_date=prediction_trade_date,
                )

        if persist and redis_client is not None:
            try:
                redis_client.set(
                    f"{_COMPLETED_REDIS_KEY_PREFIX}:{prediction_trade_date}",
                    run_id,
                    ex=86400,
                )
                # T-P1-02：全量校验通过才置就绪标记（部分推/池裁剪不置位）
                from backend.shared.inference_lock import mark_signal_ready_if_full

                mark_signal_ready_if_full(
                    redis_client,
                    market="CN",
                    trade_date=prediction_trade_date,
                    run_id=run_id,
                    partial=bool(pool_id),
                    symbol_count=len(signals),
                )
            except Exception as exc:
                logger.warning(f"[InferenceScriptRunner] 写 Redis 完成标记失败: {exc}")

        return ExecutionResult(
            success=True,
            exit_code=0,
            stdout=fb_stdout,
            stderr=fb_stderr,
            signals_count=len(signals),
            run_id=run_id,
            signals=signals,
            fallback_used=True,
            fallback_reason=fallback_reason,
            active_model_id=self.fallback_model_id,
            active_data_source=self.fallback_data_dir,
            data_trade_date=date,
            prediction_trade_date=prediction_trade_date,
        )

    def execute(
        self,
        date: str,
        tenant_id: str = "default",
        user_id: str = "system",
        redis_client=None,
        symbols: list[str] | None = None,
        persist: bool = True,
        pool_id: str | None = None,
    ) -> ExecutionResult:
        """全市场持久化推理的单实例锁包装（T-P1-02）；实现见 ``_execute_impl``。

        - 锁范围：``persist=True 且 symbols is None``（全市场落库 run——历史竞态
          正是发生在该类 run）；单股补推/persist=False 的轻路线不加锁（快速交互
          不应被串行化）。
        - 获取失败（同日同模型已有 run 在执行）→ 返回 ``LOCK_HELD`` 失败结果，
          不重复执行；释放为 CAS（属主校验），异常时由 TTL 兜底。
        """
        lock_token = None
        lock_key = None
        if persist and symbols is None and redis_client is not None:
            from backend.shared.errfmt import locate
            from backend.shared.inference_lock import (
                acquire,
                inference_lock_key,
            )

            lock_key = inference_lock_key(
                tenant_id, user_id, self.primary_model_id, date
            )
            lock_token = acquire(redis_client, lock_key)
            if lock_token is None:
                logger.warning(
                    locate(
                        "RULE:INFERENCE-LOCK",
                        "同日同模型全市场推理已在执行，跳过重复运行",
                        ref=f"{tenant_id}:{user_id}:{date}",
                        where="script_runner.py:execute",
                    )
                )
                return ExecutionResult(
                    success=False,
                    exit_code=-1,
                    stdout="",
                    stderr="LOCK_HELD",
                    run_id="",
                    signals_count=0,
                    error="LOCK_HELD: 同日同模型全市场推理已在执行",
                    fallback_used=False,
                    fallback_reason="LOCK_HELD: 同日同模型全市场推理已在执行",
                )
        try:
            return self._execute_impl(
                date=date,
                tenant_id=tenant_id,
                user_id=user_id,
                redis_client=redis_client,
                symbols=symbols,
                persist=persist,
                pool_id=pool_id,
            )
        finally:
            if lock_token and lock_key:
                try:
                    from backend.shared.inference_lock import release

                    release(redis_client, lock_key, lock_token)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "[InferenceScriptRunner] 释放推理锁失败（将由 TTL 过期）: %s", exc
                    )

    def _execute_impl(
        self,
        date: str,
        tenant_id: str = "default",
        user_id: str = "system",
        redis_client=None,
        symbols: list[str] | None = None,
        persist: bool = True,
        pool_id: str | None = None,
    ) -> ExecutionResult:
        """
        执行 inference.py 脚本，解析信号输出，写库并发布 Redis Stream。

        Parameters
        ----------
        date        : 推理日期，格式 YYYY-MM-DD
        tenant_id   : 租户 ID（用于写库和信号流）
        user_id     : 用户 ID
        redis_client: 可选 Redis 客户端，用于写完成标记
        symbols     : 可选股票代码子集（前缀式，如 ["SH600036"]）。非空时仅对匹配
                      的股票落库与返回，用于「单股补推」；为 None 时全市场（原行为）。
        persist     : 为 False 时跳过 _persist_and_publish 与 Redis 标记，仅返回
                      内存信号（个股独立轻路线：结果只在前端缓存，不记入后端/DB）。
        pool_id     : 全局股票池引用（P3）。非空时把信号裁到池内，**严格语义**：
                      池解析为空或信号零命中都会显式失败，不会静默退化为全市场。
                      过滤发生在 symbols 之前，两者可叠加。
        """
        script_path = self.primary_model_dir / self.primary_script_name
        primary_meta = self._read_primary_metadata()
        model_market = str((primary_meta.get("context") or {}).get("market") or "A").upper()
        prediction_trade_date = self._resolve_prediction_trade_date(date, market=model_market)
        data_source = str(primary_meta.get("data_source") or "").lower()
        active_data_source = self._resolve_primary_active_data_source(primary_meta)
        if not script_path.is_file():
            # parquet 数据源模型：自动写入模板脚本，无需手动部署
            if data_source in ("parquet", "quantdb_factors") and self._try_deploy_parquet_template(
                script_path
            ):
                logger.info(
                    "[InferenceScriptRunner] parquet 模型自动注入推理脚本: %s",
                    script_path,
                )
            else:
                run_id = f"run_{date.replace('-', '')}_{uuid.uuid4().hex[:8]}"
                fallback_reason = f"主模型推理脚本不存在: {script_path}"
                if not self.enable_fallback or model_market not in ("CN", "A"):
                    # 用户模型走 independent_execution（enable_fallback=False）：
                    # 旧实现先打印「触发兜底」再在此早退，日志看起来像兜底跑了，
                    # 实际 5ms 即失败（2026-09-24 排查时被这条日志误导过一次）。
                    logger.error(
                        "[InferenceScriptRunner] 主模型脚本缺失且兜底已禁用"
                        "（enable_fallback=%s, market=%s），直接失败, run_id=%s, reason=%s",
                        self.enable_fallback,
                        model_market,
                        run_id,
                        fallback_reason,
                    )
                    return ExecutionResult(
                        success=False,
                        exit_code=1,
                        stdout="",
                        stderr="",
                        error=fallback_reason,
                        run_id=run_id,
                        failure_stage="main_script",
                        active_model_id=self.primary_model_id,
                    )
                logger.warning(
                    "[InferenceScriptRunner] 主模型脚本缺失，触发 兜底模型, run_id=%s, reason=%s",
                    run_id,
                    fallback_reason,
                )
                return self._execute_fallback(
                    date=date,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    redis_client=redis_client,
                    run_id=run_id,
                    v10_stderr=fallback_reason,
                    fallback_reason=fallback_reason,
                    prediction_trade_date=prediction_trade_date,
                    persist=persist,
                    pool_id=pool_id,
                )

        if data_source in ("parquet", "quantdb_factors"):
            # 模板选择以 metadata 为准（marker 嗅探会被覆写过的脚本骗过：
            # 融合脚本一旦被 parquet 模板覆写，头标记就变成了 parquet，
            # 永远无法自愈）。融合模型强制同步 ensemble_src 模板。
            primary_meta = self._read_primary_metadata()
            is_ensemble_model = bool(
                primary_meta.get("is_ensemble")
                or str(primary_meta.get("model_type") or "").lower() == "ensemble"
                or str(primary_meta.get("framework") or "").lower() == "ensemble"
            )
            if is_ensemble_model:
                if not self._try_deploy_ensemble_src_template(script_path):
                    logger.warning(
                        "[InferenceScriptRunner] 融合模型模板同步失败，继续使用现有脚本: %s",
                        script_path,
                    )
            elif not self._ensure_parquet_template_script(script_path):
                logger.warning(
                    "[InferenceScriptRunner] parquet 模型模板同步失败，继续使用现有脚本: %s",
                    script_path,
                )

        run_id = f"run_{date.replace('-', '')}_{uuid.uuid4().hex[:8]}"
        logger.info(
            f"[InferenceScriptRunner] 启动推理脚本, run_id={run_id}, date={date}"
        )

        # 判断数据源：针对不同存储引擎执行对应的就绪检查。
        # 走统一分派表（query_readiness）：融合模型按成员各自数据面检查，
        # 与 precheck 同一口径——两处各写一条 if/elif 链必然漂移。
        _, readiness = self.query_readiness(trade_date=date)

        logger.info(
            "[InferenceScriptRunner] 数据源就绪检查: source=%s, ready=%s, detail=%s",
            data_source or "default_db",
            readiness.get("ready"),
            readiness.get("detail"),
        )

        if not readiness.get("ready", False):
            fallback_reason = f"主模型维度门禁未通过: {readiness.get('detail', 'N/A')}"
            if not self.enable_fallback or model_market not in ("CN", "A"):
                logger.error(
                    "[InferenceScriptRunner] 主模型数据维度不足且兜底已禁用"
                    "（enable_fallback=%s, market=%s），直接失败, run_id=%s, reason=%s",
                    self.enable_fallback,
                    model_market,
                    run_id,
                    fallback_reason,
                )
                return ExecutionResult(
                    success=False,
                    exit_code=1,
                    stdout="",
                    stderr="",
                    error=fallback_reason,
                    run_id=run_id,
                    failure_stage="main_script",
                    active_model_id=self.primary_model_id,
                )
            logger.warning(
                "[InferenceScriptRunner] 主模型数据维度不足，触发 兜底模型, run_id=%s, reason=%s",
                run_id,
                fallback_reason,
            )
            return self._execute_fallback(
                date=date,
                tenant_id=tenant_id,
                user_id=user_id,
                redis_client=redis_client,
                run_id=run_id,
                v10_stderr=fallback_reason,
                fallback_reason=fallback_reason,
                prediction_trade_date=prediction_trade_date,
                persist=persist,
                pool_id=pool_id,
            )

        # 注入平台环境变量
        env = self._get_subprocess_env()
        # Resolve raw source directory.  Direct QuantDB models never fall back
        # to model_features_*.parquet.
        primary_meta = self._read_primary_metadata()
        parquet_data_dir = (
            _resolve_market_factor_data_dir(primary_meta)
            if data_source == "quantdb_factors"
            else str(resolve_feature_snapshot_dir(primary_meta.get("data_dir")))
        )
        env.update(
            {
                "MODEL_DIR": str(self.primary_model_dir),
                "TRADE_DATE": date,
                "OUTPUT_FORMAT": "json",
                "QLIB_PROVIDER_URI": self.primary_data_dir,
                "MODEL_TRAINING_DATA_DIR": parquet_data_dir,
            }
        )

        # 执行子进程
        out_file = self.primary_model_dir / f"main_{run_id}.json"
        python_exec = self._get_python_executable()
        model_dir = self.primary_model_dir
        try:
            cmd = [
                python_exec,
                str(script_path),
                "--date",
                date,
                "--output",
                str(out_file),
            ]
            # 把 legacy "A" 归一化为 "CN"，其余市场原样传给推理脚本
            cli_market = model_market if model_market != "A" else "CN"
            if cli_market in ("US", "HK", "CRYPTO", "FUTURES"):
                cmd += ["--market", cli_market]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=False,
                cwd=str(model_dir),
                env=env,
                timeout=_SCRIPT_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired as exc:
            logger.error(
                f"[InferenceScriptRunner] 脚本超时 ({_SCRIPT_TIMEOUT_SEC}s), run_id={run_id}"
            )
            return ExecutionResult(
                success=False,
                exit_code=-1,
                stdout=(exc.stdout or b"").decode("utf-8", errors="replace"),
                stderr=(exc.stderr or b"").decode("utf-8", errors="replace"),
                error=f"脚本执行超时（{_SCRIPT_TIMEOUT_SEC}s）",
                run_id=run_id,
                failure_stage="main_script",
                active_model_id=self.primary_model_id,
                active_data_source=self.primary_data_dir,
            )
        except Exception as exc:
            logger.error(f"[InferenceScriptRunner] 脚本启动失败: {exc}")
            return ExecutionResult(
                success=False,
                exit_code=-1,
                stdout="",
                stderr="",
                error=str(exc),
                run_id=run_id,
                failure_stage="main_script",
                active_model_id=self.primary_model_id,
                active_data_source=self.primary_data_dir,
            )

        stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
        exit_code = proc.returncode

        if exit_code != 0:
            # exit code 2 = 数据质量不足 → 尝试 兜底模型
            if exit_code == self._EXIT_DATA_QUALITY:
                fallback_reason = (
                    stderr.strip().splitlines()[-1]
                    if stderr.strip()
                    else "v10 数据质量不足"
                )
                if not self.enable_fallback or model_market not in ("CN", "A"):
                    # 2026-09-24：这条路径曾是「先打印触发兜底、再 5ms 早退」的
                    # 骗人日志。顺序颠倒过来——禁用了就明说直接失败。
                    logger.error(
                        "[InferenceScriptRunner] v10 数据质量不足 (exit=2) 且兜底已禁用"
                        "（enable_fallback=%s, market=%s），直接失败, run_id=%s, reason=%s",
                        self.enable_fallback,
                        model_market,
                        run_id,
                        fallback_reason,
                    )
                    return ExecutionResult(
                        success=False,
                        exit_code=exit_code,
                        stdout=stdout,
                        stderr=stderr,
                        error=fallback_reason,
                        run_id=run_id,
                        failure_stage="main_script",
                        active_model_id=self.primary_model_id,
                    )
                logger.warning(
                    f"[InferenceScriptRunner] v10 数据质量不足 (exit=2)，启动 兜底模型, run_id={run_id}"
                )
                return self._execute_fallback(
                    date=date,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    redis_client=redis_client,
                    run_id=run_id,
                    v10_stderr=stderr,
                    fallback_reason=fallback_reason,
                    prediction_trade_date=prediction_trade_date,
                    persist=persist,
                    pool_id=pool_id,
                )

            logger.error(
                f"[InferenceScriptRunner] 脚本异常退出 exit_code={exit_code}, run_id={run_id}\nstderr: {stderr[:500]}"
            )
            return ExecutionResult(
                success=False,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                error=f"脚本返回非零退出码: {exit_code}",
                run_id=run_id,
                failure_stage="main_script",
                active_model_id=self.primary_model_id,
                active_data_source=self.primary_data_dir,
                data_trade_date=date,
                prediction_trade_date=prediction_trade_date,
            )

        # 解析信号（传市场：非 CN 跳过 A 股专用剔除规则，避免静默丢美股标的）
        signals = self._parse_signals(str(out_file), model_market)
        if signals is None:
            return ExecutionResult(
                success=False,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                error='输出文件不存在或不是合法的 JSON 信号数组，期望格式：[{"symbol":"...","score":0.0},...]',
                run_id=run_id,
                failure_stage="output_parse",
                active_model_id=self.primary_model_id,
                active_data_source=self.primary_data_dir,
            )

        # --- 全局股票池过滤（P3）[START] ---
        # 严格语义：池为空或零命中都视为失败，绝不静默退化为全市场。
        # 放在「单股补推」之前，因此两者可叠加（先按池裁，再按指定股票裁）。
        kept, pool_error = self._pool_filter_signals(
            signals,
            pool_id=pool_id,
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
        )
        if kept is None:
            return ExecutionResult(
                success=False,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                error=pool_error or "池过滤后无信号",
                run_id=run_id,
                failure_stage="pool_filter",
                active_model_id=self.primary_model_id,
                active_data_source=self.primary_data_dir,
                data_trade_date=date,
                prediction_trade_date=prediction_trade_date,
            )
        signals = kept
        # --- 全局股票池过滤（P3）[END] ---

        # 单股补推：非空 symbols 时仅保留目标股票，后续落库/返回只针对这些股票。
        # 推理脚本仍对全池出分（不改子进程与模板），只裁剪写库与返回，
        # 从而 predict-stock 能立即读到该股的真实分数，又不破坏全市场批量路径。
        # partial_applied=True 时落库走按 symbol 缩小删除范围的局部覆盖，
        # 避免单股补推把当日全市场信号桶整桶删成 1 条。
        partial_applied = False
        if symbols:
            target_norm = set()
            for s in symbols:
                try:
                    target_norm.add(StockCodeUtil.to_prefix(s))
                except Exception:
                    target_norm.add(str(s).strip())
            kept = []
            dropped = 0
            for sig in signals:
                try:
                    sig_sym = StockCodeUtil.to_prefix(str(sig.get("symbol") or ""))
                except Exception:
                    sig_sym = str(sig.get("symbol") or "")
                if sig_sym in target_norm:
                    kept.append(sig)
                else:
                    dropped += 1
            if kept:
                signals = kept
                partial_applied = True
                logger.info(
                    "[InferenceScriptRunner] 单股补推过滤: %d/%d 条入选 (target=%s), run_id=%s",
                    len(kept), len(kept) + dropped, sorted(target_norm), run_id,
                )
            else:
                logger.warning(
                    "[InferenceScriptRunner] 单股补推未命中任何目标股票 (target=%s)，保留全量信号避免空库, run_id=%s",
                    sorted(target_norm), run_id,
                )

        logger.info(
            f"[InferenceScriptRunner] 解析到 {len(signals)} 条信号, run_id={run_id}"
        )

        # 写库 + 发布 Redis Stream（partial=单股补推时局部覆盖，不整桶删除）。
        # universe_tag 标注市场（HK 推理 → 'HK'），老行 NULL=CN；A 股路径值 'CN' 与历史等价。
        # persist=False（个股独立路线）时跳过，只返回内存信号。
        persist_market = _resolve_persist_market(model_market, primary_meta)
        # 写库 + 发布 Redis Stream（partial=单股补推/股票池时局部覆盖，不整桶删除）。
        # persist=False（个股独立路线）时跳过，只返回内存信号。
        # 股票池推理必须局部覆盖：整桶删除会把同日全市场 run 的信号清空，
        # 导致推理历史的分布统计查不到明细（09-11 全市场 5189 行被池 run 清空事故）。
        pool_scoped = bool(pool_id)
        if persist:
            persisted = self._persist_and_publish(
                run_id,
                prediction_trade_date,
                tenant_id,
                user_id,
                signals,
                active_model_id=self.primary_model_id,
                data_trade_date=date,
                partial=(partial_applied or pool_scoped),
                market=persist_market,
            )
            if not persisted:
                # 明细没写进 engine_signal_scores 就不能报成功：否则批次显示 completed、
                # signals_count 有值，而推理历史与排名榜查不到任何明细行
                return ExecutionResult(
                    success=False,
                    exit_code=1,
                    stdout=stdout,
                    stderr=stderr,
                    signals_count=0,
                    run_id=run_id,
                    error="推理明细写库失败（事务已回滚，engine_signal_scores 无本批次数据）",
                    failure_stage="persist",
                    data_trade_date=date,
                    prediction_trade_date=prediction_trade_date,
                )

        # 写 Redis 完成标记
        if persist and redis_client is not None:
            try:
                redis_client.set(
                    f"{_COMPLETED_REDIS_KEY_PREFIX}:{prediction_trade_date}",
                    run_id,
                    ex=86400,
                )
                # T-P1-02：全量校验通过才置就绪标记（部分推/池裁剪不置位）。
                # symbol_count 必须走 ready_symbol_count：全市场 run 的 symbols
                # 是 None，裸 len() 抛 TypeError 会被外层 except 吞掉，就绪键
                # 静默永不落（2026-09-24 实测全库 0 个 ready 键）。
                from backend.shared.inference_lock import (
                    mark_signal_ready_if_full,
                    ready_symbol_count,
                )

                mark_signal_ready_if_full(
                    redis_client,
                    market=persist_market,
                    trade_date=prediction_trade_date,
                    run_id=run_id,
                    partial=(partial_applied or pool_scoped),
                    symbol_count=ready_symbol_count(symbols, signals),
                )
            except Exception as exc:
                logger.warning(
                    f"[InferenceScriptRunner] 写 Redis 完成标记失败（不影响主流程）: {exc}"
                )

        # 中性化影子层（Neutralization Layer）：只写独立影子表，不改原始分数。
        # 失败只告警，不影响推理 run 的成功状态（设计见 docs/推理中性化处理前端_生产级设计_20261030.md）。
        if persist and not (partial_applied or pool_scoped):
            try:
                from backend.services.engine.inference.neutralization_service import (
                    compute_for_run,
                )

                compute_for_run(
                    run_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                )
            except Exception as exc:  # noqa: BLE001 - 影子层失败不得回滚推理
                logger.warning(
                    f"[InferenceScriptRunner] 中性化影子计算失败（不影响推理）: {exc}"
                )

        return ExecutionResult(
            success=True,
            exit_code=0,
            stdout=stdout,
            stderr=stderr,
            signals_count=len(signals),
            run_id=run_id,
            signals=signals,
            active_model_id=self.primary_model_id,
            active_data_source=active_data_source,
            data_trade_date=date,
            prediction_trade_date=prediction_trade_date,
        )

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    @staticmethod
    def _robust_normalize(arr: Any, lo_pct: float = 5.0, hi_pct: float = 95.0) -> Any:
        """把当日截面分数稳健归一化到 [-1, 1]（5%/95% 分位裁剪后 min-max）。

        模型原生分数量纲差异可达百倍：融合模板输出 rank 百分位 [-1, 1]，
        单模型模板输出原始收益预测（T+1 约 ±0.05）。绝对阈值只有建立在
        与量纲无关的尺度上才有意义。

        退化情形（空/单元素/常量截面/含非有限值）原样返回，保持旧的绝对
        阈值行为——research_service 的单股调用就依赖这一点。
        """
        import numpy as np

        arr = np.asarray(arr, dtype=float)
        if arr.size == 0 or not np.all(np.isfinite(arr)):
            return arr
        lo = float(np.percentile(arr, lo_pct))
        hi = float(np.percentile(arr, hi_pct))
        if not np.isfinite(lo) or not np.isfinite(hi) or hi - lo <= 0:
            return arr
        return np.clip(2.0 * (arr - lo) / (hi - lo) - 1.0, -1.0, 1.0)

    @staticmethod
    def _resolve_signal_sides(
        scores: list[float],
        consensus_list: list[int] | None = None,
        confidence_list: list[float] | None = None,
        buy_pct: float = 0.20,
        sell_pct: float = 0.20,
        min_buy_score: float = 0.2,
        max_sell_score: float = -0.2,
        min_consensus: int = 4,
        min_confidence: float = 0.3,
    ) -> list[str]:
        """双指标信号逻辑：百分比排名 + 共识度 + 量纲无关的强弱闸门 + 置信度。

        逻辑：
        - Top buy_pct 百分位 AND 归一化分数 > min_buy_score AND consensus >= min_consensus → BUY
        - Bottom sell_pct 百分位 AND 归一化分数 < max_sell_score AND consensus >= min_consensus → SELL
        - 分歧太大 (consensus < min_consensus) 或低置信 (confidence < min_confidence) → HOLD
        - 其余 → HOLD

        缺省即跳过：consensus/confidence 整体缺失（单模型脚本不输出）时不启用该闸门；
        共识阈值当日不可达（max(consensus) < min_consensus）时同样跳过并告警。
        2026-08-11 起「全 HOLD」一个月，正是这三道闸门静默失效叠加造成的。
        """
        import numpy as np

        if not scores:
            return []

        arr = np.array(scores)
        n = len(arr)

        # 计算百分位阈值
        buy_threshold = np.percentile(arr, (1 - buy_pct) * 100)
        sell_threshold = np.percentile(arr, sell_pct * 100)
        # 强弱闸门建立在量纲无关的归一化分数上（5%/95% 裁剪 → [-1, 1]）
        norm = InferenceScriptRunner._robust_normalize(arr)

        # 生成信号（百分位 + 方向 + 共识度 + 置信度 四重约束）
        has_consensus = (
            consensus_list is not None
            and len(consensus_list) == n
            and all(c is not None for c in consensus_list)
        )
        if has_consensus and max(consensus_list) < min_consensus:
            logger.warning(
                "[SignalLogic] 共识闸门不可达，已跳过: 当日最大共识 %d < min_consensus %d"
                "（单模型不输出 consensus、小融合成员数不足都会如此）",
                max(consensus_list),
                min_consensus,
            )
            has_consensus = False
        has_confidence = (
            confidence_list is not None
            and len(confidence_list) == n
            and all(c is not None for c in confidence_list)
        )
        sides = []
        for i, s in enumerate(scores):
            low_conf = has_confidence and confidence_list[i] < min_confidence
            is_buy = s >= buy_threshold and norm[i] > min_buy_score
            is_sell = s <= sell_threshold and norm[i] < max_sell_score
            if (has_consensus and consensus_list[i] < min_consensus) or low_conf:
                sides.append("HOLD")  # 分歧太大或低置信
            elif is_buy:
                sides.append("BUY")
            elif is_sell:
                sides.append("SELL")
            else:
                sides.append("HOLD")

        # 统计日志
        buy_count = sides.count("BUY")
        sell_count = sides.count("SELL")
        hold_count = sides.count("HOLD")
        logger.info(
            f"SignalLogic] 双指标+方向信号: BUY={buy_count}({buy_count/n*100:.1f}%), "
            f"SELL={sell_count}({sell_count/n*100:.1f}%), HOLD={hold_count}({hold_count/n*100:.1f}%), "
            f"buy_threshold={buy_threshold:.4f} (min_buy={min_buy_score}), "
            f"sell_threshold={sell_threshold:.4f} (max_sell={max_sell_score}), "
            f"score_range=[{arr.min():.4f}, {arr.max():.4f}], mean={arr.mean():.4f}, "
            f"共识闸门={'启用' if has_consensus else '跳过'}, "
            f"置信度闸门={'启用' if has_confidence else '跳过'}"
        )
        if buy_count + sell_count == 0:
            from backend.shared.errfmt import locate

            logger.warning(
                locate(
                    "RULE:SIGNAL-GATE",
                    f"无 BUY/SELL 输出: {n} 只标的全部 HOLD"
                    f"（共识闸门={'启用' if has_consensus else '跳过'}, "
                    f"置信度闸门={'启用' if has_confidence else '跳过'}, "
                    f"分数区间=[{float(arr.min()):.4f}, {float(arr.max()):.4f}]）"
                    "——请检查闸门阈值是否与模型分数量纲匹配",
                    where="script_runner.py:_resolve_signal_sides",
                )
            )

        return sides

    @staticmethod
    def _get_st_symbols() -> set[str]:
        """从数据库获取当前 ST/*ST 股票代码集合。"""
        try:
            import os
            from sqlalchemy import create_engine, text as sql_text

            db_url = os.getenv("DATABASE_URL", "")
            if "+asyncpg" in db_url:
                db_url = db_url.replace("+asyncpg", "+psycopg2")
            if not db_url.startswith("postgresql"):
                return set()
            engine = create_engine(db_url, pool_pre_ping=True)
            with engine.begin() as conn:
                rows = conn.execute(sql_text(
                    "SELECT DISTINCT symbol FROM stock_daily_latest "
                    "WHERE is_st = 1 AND trade_date >= CURRENT_DATE - INTERVAL '30 days'"
                )).fetchall()
            engine.dispose()
            return {r[0] for r in rows}
        except Exception:
            return set()

    @staticmethod
    def _normalize_code(code: str, market: str | None = None) -> str:
        """按市场归一 symbol。

        - **CN/A（默认）**：去 SH/SZ/BJ 前缀与 .SH/.SZ/.BJ 后缀，得纯 6 位数字
          （engine_signal_scores.symbol 的历史约定）。
        - **HK**：去 .HK/.HJ 后缀，保留 4 位数字。
        - **US/CRYPTO/FUTURES**：**原样返回**（仅去空白/大写）。

        ⚠️ 非 A 股绝不能沿用「剥前缀 + 切点」的写法：美股 ticker 与交易所前缀
        同形（SHOP→OP、SHW→W、BJ→空串、SHAK→AK），含点的 ticker 也会被切坏
        （BRK.B→BRK）。这类损坏**不抛错、只写脏 symbol**，落库后行情查价键
        还会拼成 stock:OP.SH，极难排查 —— 实测 484 只美股池里 SHOP/SHW 就在其中。
        """
        c = (code or "").strip().upper()
        if not c:
            return c
        mkt = str(market or "CN").upper()
        if mkt in ("CN", "A", ""):
            for prefix in ("SH", "SZ", "BJ"):
                if c.startswith(prefix):
                    c = c[len(prefix):]
                    break
            return c.split(".")[0]
        if mkt == "HK":
            # 港股主键为 4 位数字（0700.HK → 0700）
            return c.split(".")[0]
        # 美股/加密/期货：ticker 本身即主键，不做任何裁剪
        return c

    @staticmethod
    def _normalize_signal_symbols(
        signals_sorted: list[dict],
        market: str | None = None,
    ) -> tuple[list[str], list[str]]:
        """返回 (raw_symbols, plain_symbols)。

        engine_signal_scores.symbol 约定为纯数字（600519，历史全库一致）。
        QuantDB 直读模型的 symbol 是前缀（SH600097）或后缀（600097.SH），
        落库/信号流/position_score 一律用归一后的纯数字；原始格式仅保留
        给行情 Redis 查价（需要市场前缀定位 stock:{code}.SH）。

        **非 A 股市场由 `_normalize_code(market=...)` 原样保留 ticker**，
        不做前缀/后缀裁剪（见该函数注释：美股 SHOP/SHW 会被剥成 OP/W）。
        """
        raw = [str(s["symbol"]) for s in signals_sorted]
        return raw, [
            InferenceScriptRunner._normalize_code(x, market) for x in raw
        ]

    @staticmethod
    def _is_st_symbol(symbol: str, st_symbols: set[str], st_normalized: set[str] | None = None) -> bool:
        """判断股票代码是否为 ST。"""
        if symbol in st_symbols:
            return True
        if st_normalized is None:
            st_normalized = {InferenceScriptRunner._normalize_code(s) for s in st_symbols}
        sym_code = InferenceScriptRunner._normalize_code(symbol)
        return sym_code in st_normalized if sym_code else False

    @staticmethod
    def _parse_signals(file_path: str, market: str | None = None) -> list[dict] | None:
        """从指定的 json 文件读取信号数组，解析成功后自动删除文件。返回 None 表示失败。

        `market` 决定是否施加 **A 股专用的剔除规则**（B 股/北交所/指数/ST）。
        非 A 股市场必须跳过这些规则：美股 ticker 与 A 股代码形态重叠，
        按 A 股规则过滤会**静默丢标的** —— 例如 BJ's Wholesale 的 `BJ` 被
        北交所规则丢弃、名称以 ST 开头的美股（STARBUCKS 之类）被 ST 规则丢弃。
        """
        p = Path(file_path)
        if not p.is_file():
            return None
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError:
            return None
        finally:
            try:
                p.unlink()
            except Exception:
                pass

        if not isinstance(data, list):
            return None

        # 获取 ST 股票列表（预计算标准化代码集合）
        st_symbols = InferenceScriptRunner._get_st_symbols()
        st_normalized = {InferenceScriptRunner._normalize_code(s) for s in st_symbols}
        # A 股专用剔除规则只对 CN 生效（见 docstring）
        is_cn = str(market or "CN").upper() in ("CN", "A", "")

        valid = []
        for item in data:
            if isinstance(item, dict) and "symbol" in item and "score" in item:
                try:
                    symbol = str(item["symbol"]).strip().upper()
                    # 1. 排除 B 股: 上海 B (900xxx), 深圳 B (200xxx)
                    if is_cn and symbol.startswith("SH900"):
                        continue
                    if is_cn and symbol.startswith("SZ200"):
                        continue
                    if is_cn and ".SH" in symbol and symbol.startswith("900"):
                        continue
                    if is_cn and ".SZ" in symbol and symbol.startswith("200"):
                        continue
                    # 处理无前缀的纯数字
                    if is_cn and symbol.isdigit() and len(symbol) == 6:
                        if symbol.startswith("900") or symbol.startswith("200"):
                            continue

                    # 2. 排除北交所: BJ 前缀或 .BJ 后缀，或数字开头 (43, 83, 87, 88)
                    if is_cn and symbol.startswith("BJ"):
                        continue
                    if is_cn and ".BJ" in symbol:
                        continue
                    if is_cn and symbol.startswith(("43", "83", "87", "88", "92")):
                        continue

                    # 3. 排除指数代码: SH000xxx, SZ399xxx 等
                    if is_cn and symbol.startswith("SH000"):
                        continue
                    if is_cn and symbol.startswith("SZ399"):
                        continue
                    if is_cn and symbol.startswith("000") and symbol.endswith(".SH"):
                        continue
                    if is_cn and symbol.startswith("399") and symbol.endswith(".SZ"):
                        continue

                    # 4. 排除 ST/*ST 股票（代码匹配 + 名称匹配）
                    if is_cn:
                        sym_code = InferenceScriptRunner._normalize_code(symbol, market)
                        if sym_code and sym_code in st_normalized:
                            continue
                        # 名称包含 ST 的也要排除（兜底）
                        name = str(item.get("name", "")).upper()
                        if "ST" in name and ("*" in name or name.startswith("ST")):
                            continue

                    # 置信度：缺失/非数值一律视为 None（不因单个字段异常丢整只标的）
                    conf_raw = item.get("confidence")
                    try:
                        conf_val = None if conf_raw is None else float(conf_raw)
                    except (TypeError, ValueError):
                        conf_val = None

                    valid.append(
                        {
                            "symbol": str(item["symbol"]),
                            "score": float(item["score"]),
                            "consensus": int(item.get("consensus", 0)),
                            "zfusion": float(item.get("zfusion", 0.0)),
                            "confidence": conf_val,
                            "detail": item.get("detail", {}),
                        }
                    )
                except (ValueError, TypeError):
                    pass
        return valid if valid else None

    @staticmethod
    def _normalize_model_bucket(model_id: str | None) -> str:
        # 口径已上收 backend/shared/signal_buckets（P2-0：读写两侧唯一实现）
        from backend.shared.signal_buckets import normalize_model_bucket

        return normalize_model_bucket(model_id)

    @classmethod
    def _resolve_feature_version(cls, model_id: str | None) -> str:
        from backend.shared.signal_buckets import resolve_feature_version

        return resolve_feature_version(model_id)

    @staticmethod
    def _dispatch_push(coro: Any, *, label: str) -> None:
        """把推送协程派发到当前/新事件循环，并保证临时循环的 DB 池随循环释放。

        事故（2026-10-18 11:47）：同步线程里每调一次 ``asyncio.run`` 就新建一个
        循环，而 ``database_manager_v2`` 当时只有一个全局 ``AsyncEngine``；
        asyncpg 连接绑定创建它的循环，第二个 ``asyncio.run`` 复用上一个循环的
        池连接必然抛 ``got Future attached to a different loop``——滚动买卖
        推送整条失效，还会污染主循环的普通请求。现在引擎按循环隔离
        （见 ``database_manager_v2._LoopPools``），这里再在**临时循环关闭前**
        释放本循环的池，避免连接在循环关闭后才被 GC。
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # 同步上下文（celery / to_thread 线程）

            async def _isolated() -> None:
                try:
                    await coro
                finally:
                    from backend.shared.database_manager_v2 import (
                        dispose_current_loop_pools,
                    )

                    try:
                        await dispose_current_loop_pools()
                    except Exception as exc:  # noqa: BLE001 释放失败不改推送结果
                        logger.warning(
                            "[InferenceScriptRunner] %s 临时循环连接池释放失败: %s",
                            label,
                            exc,
                        )

            asyncio.run(_isolated())
        else:  # 已在事件循环里：交给主循环，绝不 dispose 主循环的池
            task = asyncio.create_task(coro)
            _BACKGROUND_PUSH_TASKS.add(task)
            task.add_done_callback(_BACKGROUND_PUSH_TASKS.discard)
            task.add_done_callback(
                lambda t: (
                    logger.warning(
                        "[InferenceScriptRunner] %s 后台推送失败: %s", label, t.exception()
                    )
                    if not t.cancelled() and t.exception() is not None
                    else None
                )
            )

    def _persist_and_publish(
        self,
        run_id: str,
        prediction_trade_date: str,
        tenant_id: str,
        user_id: str,
        signals: list[dict],
        *,
        active_model_id: str | None = None,
        data_trade_date: str | None = None,
        partial: bool = False,
        market: str | None = None,
    ) -> bool:
        """
        将推理结果写入 engine_signal_scores 并发布到 Redis Stream。

        存储策略：按模型桶覆盖（同 tenant/user/date/model），保证同日不同模型可并存。
        partial=True（单股补推/股票池）时只覆盖目标 symbol 的行，不整桶删除当日全市场信号。

        Returns:
            True = 明细已提交；False = 写库事务回滚（调用方必须据此把该批次记为失败，
            历史上这里只记日志不返回，于是「completed + signals_count 有值 + 0 条明细」
            的批次在推理历史里静默存在，排名榜永远空）。
        """
        persist_ok = True
        # 按分数降序排列，排名越靠前分数越高
        signals_sorted = sorted(signals, key=lambda x: x["score"], reverse=True)
        # symbol 统一归一为纯数字（落库/信号流/position_score 约定），
        # raw 保留原始格式给行情 Redis 查价
        raw_symbols, symbols = InferenceScriptRunner._normalize_signal_symbols(
            signals_sorted, market
        )
        scores = [s["score"] for s in signals_sorted]
        consensus_list = [s.get("consensus", 0) for s in signals_sorted]
        zfusion_list = [s.get("zfusion", 0.0) for s in signals_sorted]
        detail_list = [s.get("detail", {}) for s in signals_sorted]
        confidence_list = [s.get("confidence") for s in signals_sorted]
        signal_sides = self._resolve_signal_sides(
            scores, consensus_list, confidence_list
        )
        feature_dim = max(1, self._resolve_expected_feature_dim())
        model_name = str(active_model_id or self.primary_model_id or "inference_script")
        feature_version = self._resolve_feature_version(model_name)
        # 推理日期默认等于预测日期（兼容旧调用）
        inference_date = data_trade_date or prediction_trade_date

        # shared.database 的 SessionLocal 在 asyncpg URL 下会触发 greenlet 错误，
        # 这里显式构造一个同步驱动会话，仅用于脚本写库链路。
        sync_db_url = os.getenv("DATABASE_URL", "")
        if "+asyncpg" in sync_db_url:
            sync_db_url = sync_db_url.replace("+asyncpg", "+psycopg2")
        if not sync_db_url.startswith("postgresql"):
            sync_db_url = (
                "postgresql+psycopg2://postgres:password@localhost:5432/quantmind"
            )
        sync_engine = create_engine(sync_db_url, pool_pre_ping=True, future=True)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=sync_engine)

        db = SessionLocal()
        try:
            self._persist_locked(
                db=db,
                run_id=run_id,
                prediction_trade_date=prediction_trade_date,
                tenant_id=tenant_id,
                user_id=user_id,
                signals=signals,
                symbols=symbols,
                scores=scores,
                consensus_list=consensus_list,
                zfusion_list=zfusion_list,
                detail_list=detail_list,
                confidence_list=confidence_list,
                feature_dim=feature_dim,
                model_name=model_name,
                feature_version=feature_version,
                inference_date=inference_date,
                signal_sides=signal_sides,
                raw_symbols=raw_symbols,
                partial=partial,
                market=market,
            )
            # 信号落库后：按当日截面算 position_score（凯利仓位建议）写回 quality JSONB。
            # 失败不影响主流程（信号已落库），仅告警。
            try:
                from backend.services.engine.inference.position_signal import (
                    compute_position_scores,
                    batch_update_quality,
                )
                preds = compute_position_scores(symbols, scores, signal_sides)
                batch_update_quality(db, run_id, tenant_id, user_id, preds)
            except Exception as exc:
                logger.warning("[InferenceScriptRunner] position_score 计算失败（信号已落库，忽略）: %s", exc)
        except Exception as exc:
            # exc_info：写库失败必须留完整栈，只打一句 message 会让这类事故查不出来
            logger.error(f"[InferenceScriptRunner] 写库失败: {exc}", exc_info=True)
            db.rollback()
            persist_ok = False
        finally:
            db.close()
            try:
                sync_engine.dispose()
            except Exception:
                pass

        if not persist_ok:
            # 明细没落库就不能往下走（Redis 完成标记 / 就绪标记都会让下游以为有信号），
            # 直接把成功与否如实返回给调用方
            return False

        # 发布信号到 Redis Stream（失败不影响主流程）
        try:
            signal_events = [
                {
                    "signal_id": f"{run_id}-{idx:04d}",
                    "client_order_id": f"coid-{run_id}-{idx:04d}",
                    "symbol": sym,
                    "score": score,
                    "quantity": 100,
                    "price": 0.0,
                }
                for idx, (sym, score) in enumerate(zip(symbols, scores, strict=True))
            ]
            publisher = EngineSignalStreamPublisher()
            publisher.mark_latest_run(
                tenant_id=tenant_id,
                user_id=str(user_id),
                run_id=run_id,
            )
            published = publisher.publish_signals(
                tenant_id=tenant_id,
                user_id=str(user_id),
                run_id=run_id,
                trace_id=run_id,
                signal_source="inference_script",
                signals=signal_events,
            )
            logger.info(
                f"[InferenceScriptRunner] 已发布 {published} 条信号, run_id={run_id}"
            )

            # === 推送到通达信 (Top N 选股: 板块 + 预警 + 消息) ===
            if os.getenv("ENABLE_TDX_PUSH", "").strip().lower() == "true":
                try:
                    # A 股专属推送：HK/US 等市场信号不推通达信（读取侧已有 CN 门，源头再挡一次）
                    if market and str(market).upper() not in ("A", "CN", ""):
                        logger.info(
                            "[InferenceScriptRunner] 非 A 股市场跳过 TDX 选股推送 market=%s run=%s",
                            market,
                            run_id,
                        )
                        return True

                    from backend.services.live_trading.services.tdx_signal_push_service import (
                        tdx_signal_pusher,
                    )

                    async def _push_to_tdx():
                        result = await tdx_signal_pusher.build_push_payload(
                            tenant_id=tenant_id,
                            user_id=str(user_id),
                            run_id=run_id,
                        )
                        if result.get("success"):
                            logger.info(
                                "[InferenceScriptRunner] 已推送 %d 只选股到通达信 (run=%s)",
                                result.get("pushed", 0),
                                run_id,
                            )
                        else:
                            logger.warning(
                                "[InferenceScriptRunner] 通达信选股推送未成功: %s",
                                result.get("error") or "未知原因",
                            )

                    # 两段推送各自兜底：选股推送失败不能连带跳过滚动买卖
                    try:
                        self._dispatch_push(
                            _push_to_tdx(), label="tdx_signal_push"
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "[InferenceScriptRunner] 通达信选股推送失败"
                            "（不影响滚动买卖）: %s",
                            exc,
                        )

                    # === 滚动买卖检查 (分数>2.2买/掉下2.2卖/大盘MA20过滤) ===
                    # A 股专属链路：HK/US 等市场信号不推通达信（market 参数即 universe_tag 市场）
                    if market and str(market).upper() not in ("A", "CN", ""):
                        logger.info(
                            "[InferenceScriptRunner] 非 A 股市场跳过 TDX 滚动推送 "
                            "market=%s run=%s",
                            market,
                            run_id,
                        )
                        # 写库已成功：这里必须回 True，裸 return（None）会被调用方
                        # 当成「明细没落库→批次失败」，港美股推理每次都被误判失败。
                        return True
                    from backend.services.live_trading.services.tdx_rolling_trade_service import (
                        tdx_rolling_trader,
                    )

                    async def _run_rolling_push():
                        result = await tdx_rolling_trader.run_rolling_push(
                            tenant_id=tenant_id,
                            user_id=str(user_id),
                            run_id=run_id,
                        )
                        if result.get("success"):
                            logger.info(
                                "[InferenceScriptRunner] 滚动买卖推送完成 run=%s buys=%d sells=%d",
                                run_id,
                                len(result.get("buys") or []),
                                len(result.get("sells") or []),
                            )
                        else:
                            logger.warning(
                                "[InferenceScriptRunner] 滚动买卖推送未成功: %s",
                                result.get("error") or "未知原因",
                            )

                    try:
                        self._dispatch_push(
                            _run_rolling_push(), label="tdx_rolling_push"
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "[InferenceScriptRunner] 滚动买卖推送失败: %s", exc
                        )
                except Exception as exc:
                    logger.warning(
                        f"[InferenceScriptRunner] 推送通达信失败（不影响结果）: {exc}"
                    )
        except Exception as exc:
            logger.warning(
                f"[InferenceScriptRunner] 信号发布失败（不影响 DB 结果）: {exc}"
            )

        return True

    #: 行情取价 pipeline 分片大小（与 realtime_service._default_snapshots 同口径）
    _QUOTE_CHUNK = 200

    @classmethod
    def _fetch_expected_prices(
        cls,
        quote_redis,
        symbols: list[str],
        raw_symbols: list[str] | None = None,
    ) -> dict[str, float | None]:
        """一次批量取现价 → ``{归一 symbol: 现价}``（取不到的不入表）。

        键形与字段名统一走 ``decision_context_source`` 的标准取价面：

        - :func:`read_snapshots` 同时发**后缀式**（``market:snapshot:600036.SH``，
          远端行情服实测写侧）与**前缀式**（``market:snapshot:sh600036``，本仓
          ``tdx_aidata`` 写侧）两套键，且走 ``transaction=False`` 管道（该服禁
          ``MULTI``）。
        - :func:`snapshot_price` 同时认 ``Now``/``now``。

        2026-11-10 推理只查前缀键 + 只读 ``Now``，远端 3272 只命中 0，
        ``engine_signal_scores.expected_price`` 全 NULL —— 不得再手拼单套键。

        分片沿用 ``_QUOTE_CHUNK``：每片 ``2×N`` 条命令（双键），200 只 → 400
        条/批（远端实测该量级 OK）。连接不可用 / 取数异常一律 WARNING 留痕并
        返回已取到的部分（诚实缺失，不是 0）；调用方据此把 ``expected_price``
        写成 NULL。
        """
        if not quote_redis or not symbols:
            return {}
        from backend.shared.decision_context_source import (
            read_snapshots,
            snapshot_price,
        )
        from backend.shared.stock_utils import StockCodeUtil

        # 归一 symbol → 行情层 suffix（read_snapshots 的出口键）；raw 保留原始
        # 市场信息（模型产物可能是 SH600036 / 600036.SH / sh600036），raw 缺失
        # 或不可解析时回落到归一 symbol。
        suffix_for: dict[str, str] = {}
        for idx, sym in enumerate(symbols):
            raw = raw_symbols[idx] if raw_symbols and idx < len(raw_symbols) else sym
            suffix = StockCodeUtil.to_suffix(
                str(raw or "").strip()
            ) or StockCodeUtil.to_suffix(str(sym or "").strip())
            if suffix:
                suffix_for[sym] = suffix
        if not suffix_for:
            return {}

        items = list(suffix_for.items())
        out: dict[str, float | None] = {}
        try:
            for start in range(0, len(items), cls._QUOTE_CHUNK):
                chunk = items[start : start + cls._QUOTE_CHUNK]
                snaps = read_snapshots(
                    quote_redis, [suffix for _sym, suffix in chunk]
                )
                for sym, suffix in chunk:
                    price = snapshot_price(snaps.get(suffix))
                    if price is not None:
                        out[sym] = price
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[InferenceScriptRunner] 批量取价失败（expected_price 写 NULL）: %s", exc
            )
            return out
        logger.info(
            "[InferenceScriptRunner] 批量取价：请求 %d 只，命中 %d 只",
            len(items),
            len(out),
        )
        return out

    #: ``expected_price_source`` 取值（写入 ``engine_signal_scores``）。
    PRICE_SOURCE_LIVE = "live"
    PRICE_SOURCE_PREV_CLOSE = "prev_close"

    @classmethod
    def _resolve_expected_prices(
        cls,
        live: dict[str, float],
        prev_close: dict[str, float],
    ) -> tuple[dict[str, float], dict[str, str]]:
        """合并两套取价来源 → ``(价格表, 来源表)``。

        实时快照优先；只有实时缺失的标的才用昨收兜底。两套都没有的标的不进表
        （调用方写 NULL）——**绝不补 0**，缺失就是缺失。
        """
        prices: dict[str, float] = {}
        sources: dict[str, str] = {}
        for sym, price in (live or {}).items():
            prices[sym] = price
            sources[sym] = cls.PRICE_SOURCE_LIVE
        for sym, price in (prev_close or {}).items():
            if sym in prices:
                continue
            prices[sym] = price
            sources[sym] = cls.PRICE_SOURCE_PREV_CLOSE
        return prices, sources

    @classmethod
    def _fetch_prev_close_prices(
        cls,
        symbols: list[str],
        prediction_trade_date,
        market_data=None,
        raw_symbols: list[str] | None = None,
    ) -> dict[str, float]:
        """QuantDB 上一交易日收盘价（盘前推理的兜底取价）。

        自动推理固定在交易日 08:00，而热集行情快照 09:26 才开始写、TTL 仅 300s
        ——盘前批次**结构上**取不到实时价。此处在实时缺失时回落到上一交易日收盘。

        纪律：
        - **只认严格早于预测日的交易日**——盘后补跑时库里最新日可能就是预测日
          本身，拿当日收盘冒充「昨收」是前视；
        - 0 价 / 负价 / 查不到一律不进表（调用方写 NULL，不伪造 0）；
        - 任何异常只告警并返回已取到的部分，不阻断写库事务。
        """
        if not symbols:
            return {}

        as_of = _coerce_trade_date(prediction_trade_date)
        if as_of is None:
            return {}
        try:
            upper = as_of - timedelta(days=1)
        except (TypeError, OverflowError):
            return {}

        from backend.shared.stock_utils import StockCodeUtil

        out: dict[str, float] = {}
        trade_date = None
        try:
            if market_data is None:
                from backend.services.simulation.services.local_market_data import (
                    get_local_market_data,
                )

                market_data = get_local_market_data()
            trade_date = market_data.latest_trade_date(on_or_before=upper)
            if trade_date is None or trade_date > upper:
                return {}
            for idx, sym in enumerate(symbols):
                raw = (
                    raw_symbols[idx]
                    if raw_symbols and idx < len(raw_symbols)
                    else sym
                )
                suffix = StockCodeUtil.to_suffix(
                    str(raw or "").strip()
                ) or StockCodeUtil.to_suffix(str(sym or "").strip())
                if not suffix:
                    continue
                bar = market_data.get_bar(suffix, trade_date)
                close = float(getattr(bar, "close", 0) or 0) if bar is not None else 0.0
                if close > 0:
                    out[sym] = close
        except Exception as exc:  # noqa: BLE001 — 兜底失败不阻断写库
            logger.warning(
                "[InferenceScriptRunner] 昨收兜底取价失败（该批 expected_price 写 NULL）: %s",
                exc,
            )
        logger.info(
            "[InferenceScriptRunner] 昨收兜底：请求 %d 只，命中 %d 只（交易日=%s）",
            len(symbols),
            len(out),
            trade_date,
        )
        return out

    @staticmethod
    def _retention_rows_exist(db, probe_sql: str, params: dict) -> bool:
        """保留期 DELETE 的存在性探针。

        探头 SQL 必须形如 ``SELECT 1 ... LIMIT 1`` 且与随后的 DELETE 谓词一致：
        走唯一索引取一行（实测 ~0.3 ms），未命中即短路，避免为一次注定空转的
        删除执行全表顺序扫。探针本身失败时**保守返回 True**（宁可白跑一次
        DELETE，也不能因探针故障跳过本该执行的清理）。
        """
        try:
            return db.execute(text(probe_sql), params).fetchone() is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[InferenceScriptRunner] 保留期探针失败，退化为直接 DELETE: %s", exc
            )
            return True

    def _persist_locked(
        self,
        *,
        db,
        run_id: str,
        prediction_trade_date: str,
        tenant_id: str,
        user_id: str,
        signals: list[dict],
        symbols: list[str],
        scores: list[float],
        feature_dim: int,
        model_name: str,
        feature_version: str,
        inference_date: str,
        signal_sides: list[str],
        consensus_list: list[int] | None = None,
        zfusion_list: list[float] | None = None,
        detail_list: list[dict] | None = None,
        confidence_list: list[float] | None = None,
        raw_symbols: list[str] | None = None,
        partial: bool = False,
        market: str | None = None,
    ) -> None:
        """单次推理的写库事务（DELETE 旧 run + INSERT 分数 + 候选池快照）。

        并发控制：同日同模型的全市场推理由 Redis 锁（``inference_lock``）在
        ``execute()`` 层互斥，跨进程有效；调用方不再持进程内锁（见文件头说明）。
        """
        prediction_day = date.fromisoformat(prediction_trade_date)
        retention_floor = (
            prediction_day - timedelta(days=max(1, _PREDICTION_RETENTION_DAYS))
        ).isoformat()

        # ── Step 0.1: 清理超出保留期的历史数据 ────────────────────────────
        #
        # 保留期天数见 `_PREDICTION_RETENTION_DAYS`（env `INFERENCE_PREDICTION_RETENTION_DAYS`）。
        #
        # 实测（2026-10-13）：这份 DELETE 在默认 730 天下**恒不命中**
        # （最老数据 2024-08 距今不足 730 天），却每次付一次全表 Parallel Seq Scan
        # ——`Rows Removed by Filter: 4,805,733`，`shared read=1,159,372`，约 1.15 s/次。
        # 现有 6 个索引无一覆盖 (tenant_id, user_id, model_version, feature_version,
        # trade_date) 五元组，规划器只能顺序扫。
        #
        # 因此先跑一次索引友好的存在性探针（唯一索引 + LIMIT 1，实测 ~0.3 ms，
        # Heap Fetches=0），未命中即整体短路——语义与逐条 DELETE 完全一致
        # （不删任何行），只是不再为一次注定空转的删除付全表扫描。
        if self._retention_rows_exist(
            db,
            """
            SELECT 1 FROM engine_signal_scores
            WHERE tenant_id = :tenant_id AND user_id = :user_id
              AND model_version = 'inference_script'
              AND feature_version = :feature_version
              AND trade_date < :retention_floor
            LIMIT 1
            """,
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "feature_version": feature_version,
                "retention_floor": retention_floor,
            },
        ):
            db.execute(
                text("""
                    DELETE FROM engine_signal_scores
                    WHERE tenant_id = :tenant_id
                      AND user_id = :user_id
                      AND model_version = 'inference_script'
                      AND feature_version = :feature_version
                      AND trade_date < :retention_floor
                """),
                {
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "feature_version": feature_version,
                    "retention_floor": retention_floor,
                },
            )
        if self._retention_rows_exist(
            db,
            """
            SELECT 1 FROM engine_feature_runs
            WHERE tenant_id = :tenant_id AND user_id = :user_id
              AND source = 'inference_script'
              AND feature_version = :feature_version
              AND trade_date < :retention_floor
            LIMIT 1
            """,
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "feature_version": feature_version,
                "retention_floor": retention_floor,
            },
        ):
            db.execute(
                text("""
                    DELETE FROM engine_feature_runs
                    WHERE tenant_id = :tenant_id
                      AND user_id = :user_id
                      AND source = 'inference_script'
                      AND feature_version = :feature_version
                      AND trade_date < :retention_floor
                """),
                {
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "feature_version": feature_version,
                    "retention_floor": retention_floor,
                },
            )

        # ── Step 0.15: 登记运行记录（run → model 可追溯）───────────────
        #
        # 推理脚本自己生成 run_id（run_YYYYMMDD_xxxxxxxx），但只有 UI/批量入口会在
        # 事后调 model_inference_persistence.create_run 落记录；定时批次、实时链路
        # 直接写库的路径**没有 run 行**。读侧（个股预测的归因/共识）靠
        # `LEFT JOIN qm_model_inference_runs ON run_id` 反查 model_id，join 不上就
        # `chosen_model_id = run_id` → 模型目录 glob 找不到 → SHAP 归因 100% 静默空、
        # 共识行模型名退化成 run_xxxx。实测 engine_signal_scores 1432 万行里仅
        # 298 万行 join 得上（21%），近期新行（如 run_20260917_9689b276，5192 行）
        # 全部落空。
        #
        # 在写分数**之前**登记：同一事务内要么两者都有、要么都没有，不会出现
        # 「有分数没 run 行」的半截状态。ON CONFLICT 保证 UI 路径事后 create_run 幂等。
        db.execute(
            text("""
                INSERT INTO qm_model_inference_runs (
                  run_id, tenant_id, user_id, model_id, data_trade_date, prediction_trade_date,
                  status, signals_count, created_at, updated_at
                ) VALUES (
                  :run_id, :tenant_id, :user_id, :model_id, :data_trade_date, :prediction_trade_date,
                  'completed', :signals_count, NOW(), NOW()
                )
                ON CONFLICT (run_id) DO UPDATE SET
                  model_id = EXCLUDED.model_id,
                  signals_count = EXCLUDED.signals_count,
                  updated_at = EXCLUDED.updated_at
            """),
            {
                "run_id": run_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "model_id": model_name,
                "data_trade_date": date.fromisoformat(inference_date),
                "prediction_trade_date": prediction_day,
                "signals_count": len(symbols),
            },
        )

        # ── Step 0.2: 删除当日旧推理结果（覆盖策略）───────────────────
        # partial（单股补推/股票池）时只删目标 symbol 的旧行，保留当日全市场信号。
        # 注意：unique 键含 run_id，新 run 会另插一行，同 symbol 当日可能并存多行，
        # 读侧按最新 created_at 取最新（与个股分数曲线口径一致）。
        _sym_filter = " AND symbol = ANY(:partial_symbols)" if partial else ""
        db.execute(
            text(f"""
                DELETE FROM engine_signal_scores
                WHERE trade_date    = :trade_date
                  AND tenant_id    = :tenant_id
                  AND user_id      = :user_id
                  AND model_version = 'inference_script'
                  AND feature_version = :feature_version
                  {_sym_filter}
            """),
            {
                "trade_date": prediction_trade_date,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "feature_version": feature_version,
                "partial_symbols": symbols if partial else None,
            },
        )
        if partial:
            logger.info(
                f"[InferenceScriptRunner] 局部覆盖: 仅替换 {len(symbols)} 只标的的旧信号(单股补推/股票池), run_id={run_id}"
            )
        else:
            # 同步清除旧 feature_runs 记录（保留最新 run_id）
            db.execute(
                text("""
                    DELETE FROM engine_feature_runs
                    WHERE trade_date = :trade_date
                      AND tenant_id  = :tenant_id
                      AND user_id    = :user_id
                      AND source     = 'inference_script'
                      AND feature_version = :feature_version
                """),
                {
                    "trade_date": prediction_trade_date,
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "feature_version": feature_version,
                },
            )
        logger.info(
            f"[InferenceScriptRunner] 已清除 {prediction_trade_date} 旧推理数据(模型桶={feature_version}, partial={partial}), run_id={run_id}"
        )

        # ── Step 1: 写入本次 feature run 记录（单股补推不覆盖全市场 feature_runs）─
        if not partial:
            db.execute(
            text("""
                INSERT INTO engine_feature_runs (
                    run_id, tenant_id, user_id, trade_date, model_name, model_version,
                    feature_version, feature_dim, status, expected_symbols, ready_symbols,
                    source, created_at, updated_at
                ) VALUES (
                    :run_id, :tenant_id, :user_id, :trade_date,
                    :model_name, 'inference_script',
                    :feature_version, :feature_dim, 'signal_ready',
                    :n, :n, 'inference_script', NOW(), NOW()
                )
                ON CONFLICT (run_id) DO UPDATE SET
                    model_name = EXCLUDED.model_name,
                    feature_version = EXCLUDED.feature_version,
                    status = 'signal_ready', updated_at = NOW()
            """),
            {
                "run_id": run_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "trade_date": prediction_trade_date,
                "n": len(signals),
                "model_name": model_name,
                "feature_version": feature_version,
                "feature_dim": feature_dim,
            },
        )

        # ── Step 2: 批量写入信号评分（含 signal_side 和 expected_price）──────────
        # T-P1-01：Signal 契约列自愈（market/rank_pct/source/signal_ts）+ 截面分位
        from backend.shared.signal_contract import (
            SOURCE_BATCH,
            compute_rank_pct,
            ensure_signal_contract_columns,
            normalize_market,
        )

        ensure_signal_contract_columns(db)
        contract_market = normalize_market(market)
        rank_pcts = compute_rank_pct(scores)

        # §6.4（P3）：regime 列填**当日生效值**（qm_regime_daily——前一日 16:30 已落库，
        # 盘前推理可用，无前视）。此前硬编码 'normal' 是撒谎（已核 0 消费方，2026-10-09）。
        # 表外市场（CRYPTO/FUTURES 无 regime 指数口径）与缺行一律 NULL（诚实缺省）。
        regime_value = None
        try:
            from backend.shared.market_regime import REGIME_INDEX_BY_MARKET
            from backend.shared.regime_daily_store import load_day_state

            if contract_market in REGIME_INDEX_BY_MARKET:
                regime_value = load_day_state(db, contract_market, prediction_day)
        except Exception as regime_err:  # noqa: BLE001 — 读失败写 NULL，不阻断信号落库
            logger.warning(
                f"[InferenceScriptRunner] regime 生效值读取失败（regime 写 NULL）: {regime_err}"
            )

        import redis as redis_lib

        # 行情 Redis 地址走共享配置（compose 以空串表示「用默认/公共行情服」）。
        # 直读 env 会踩空串陷阱：os.getenv 的默认值只在变量「未设置」时生效，
        # 拿到 "" 再 int() 会抛 ValueError，把整个写库事务连同 DELETE 一起回滚，
        # 而批次记录已写成 completed —— 表现为「推理成功但排名永远是空的」。
        from backend.shared.remote_quote_config import resolve_remote_quote_redis

        # ⚠️ `db` 必须从解析结果取（`resolve_remote_quote_redis()` 第 4 元 =
        # FREE_FEED_DB = 3）。此前解包成 `_db` 就丢弃、构造 client 时不传 `db=`，
        # 于是 **连到错误的库**（默认 db0，实测空集）。写侧（tdx_aidata collector /
        # worker / 席位 / 桥）全部落 db3，读 db0 恒查空 —— 表现为「键名 100% 正确，
        # 命中数恒为 0，expected_price 全 NULL」的静默失败。
        # 同族消费方（remote_redis_source / manual_execution_service /
        # real_trading_utils / simulation.redis_series_quote）均已正确透传 db。
        resolved = resolve_remote_quote_redis()
        redis_host = os.getenv("REMOTE_QUOTE_REDIS_HOST", "redis")
        redis_port = 6379
        redis_password = None
        redis_db = int(os.getenv("REDIS_DB_MARKET") or "3")
        if resolved is not None:
            redis_host, redis_port, redis_password, redis_db = resolved
        try:
            quote_redis = redis_lib.Redis(
                host=redis_host,
                port=redis_port,
                password=redis_password,
                db=redis_db,
                decode_responses=True,
                socket_timeout=2,
            )
            quote_redis.ping()
            logger.info(
                f"[InferenceScriptRunner] 已连接行情 Redis: {redis_host}:{redis_port} db={redis_db}"
            )
        except Exception as redis_err:
            logger.warning(
                f"[InferenceScriptRunner] 无法连接行情 Redis: {redis_err}, 价格将缺失"
            )
            quote_redis = None

        # 一次性批量取价（Step 2 与 Step 3 共用）。
        #
        # 原实现是**两处逐行** `hget`：每只股票一次跨公网往返（实测 46 ms），
        # 3206 只 × 2 遍 ≈ 296 s —— 单任务 5 分 09 秒的 96% 耗在这里。
        # 更糟的是键名 `stock:{code}.SH` 属**已退役命名空间**（写侧契约是
        # `market:snapshot:{prefix.lower()}`），加上连接未透传 db（连到 db0，
        # 写侧全落 db3）——两条错叠加，这两遍查询**历史上从未取到过任何值**
        # （expected_price 全库 100% NULL）。
        #
        # 现在：键构造统一走 `snapshot_key()`（唯一契约实现）+ 连接透传解析出的
        # db=3，分片 pipeline 一次往返（实测 3206 键 ≈ 1.6 s，本地 ≈ 0.17 s），
        # 结果在 Step 2/Step 3 之间复用，不再重查。
        live_prices = self._fetch_expected_prices(
            quote_redis,
            symbols,
            raw_symbols,
        )
        if quote_redis:
            try:
                quote_redis.close()
            except Exception:
                pass

        # 盘前兜底取价（2026-11-11）：自动推理固定在交易日 08:00 CST，而热集行情
        # 快照 09:26 才开始写入、`SNAPSHOT_TTL=300s` —— 盘前批次**结构上**取不到
        # 实时价（实测 2026-11-06 盘中 10:14–10:18 五次推理 100% 命中，盘前全 NULL）。
        # 实时缺失的标的回落到 QuantDB 上一交易日收盘价，并在
        # `expected_price_source` 标 `prev_close`，展示面据此标注，绝不冒充实时价。
        missing_idx = [i for i, s in enumerate(symbols) if s not in live_prices]
        if missing_idx:
            missing_syms = [symbols[i] for i in missing_idx]
            missing_raws = (
                [
                    raw_symbols[i] if i < len(raw_symbols) else missing_syms[k]
                    for k, i in enumerate(missing_idx)
                ]
                if raw_symbols
                else None
            )
            prev_close_prices = self._fetch_prev_close_prices(
                missing_syms,
                prediction_trade_date,
                raw_symbols=missing_raws,
            )
        else:
            prev_close_prices = {}
        price_map, price_source_map = self._resolve_expected_prices(
            live_prices, prev_close_prices
        )

        # 写入语义同 realtime_contract.mark_signal_ready（审计 M1 / T4-3）：
        # created_at 只在 INSERT 落 = 首次落库；DO UPDATE 只刷 signal_ts（真实最后
        # 写入）。判写侧活跃用 signal_ts，勿用 created_at（见 docs/
        # engine-signal-scores-runbook.md）。
        score_sql = text("""
            INSERT INTO engine_signal_scores (
                run_id, tenant_id, user_id, trade_date, symbol,
                model_version, feature_version, universe_tag,
                light_score, tft_score, fusion_score, risk_weight, regime,
                signal_side, expected_price, quality, created_at,
                market, rank_pct, source, signal_ts, expected_price_source
            ) VALUES (
                :run_id, :tenant_id, :user_id, :trade_date, :symbol,
                'inference_script', :feature_version, :universe_tag,
                NULL, NULL, :score, 1.0, :regime,
                :signal_side, :expected_price, CAST(:quality AS jsonb), NOW(),
                :market, :rank_pct, :source, NOW(), :expected_price_source
            )
            ON CONFLICT (tenant_id, user_id, trade_date, symbol, model_version, feature_version, run_id)
            DO UPDATE SET
                fusion_score = EXCLUDED.fusion_score,
                regime = EXCLUDED.regime,
                signal_side = EXCLUDED.signal_side,
                expected_price = EXCLUDED.expected_price,
                expected_price_source = EXCLUDED.expected_price_source,
                quality = EXCLUDED.quality,
                market = EXCLUDED.market,
                rank_pct = EXCLUDED.rank_pct,
                source = EXCLUDED.source,
                signal_ts = EXCLUDED.signal_ts
        """)
        # universe_tag 市场标注：HK/US 等非 CN 写入市场大写；A 股路径 'CN'（老行 NULL 视为 CN）
        universe_tag = "CN" if market in (None, "", "A") else str(market).upper()
        has_consensus = consensus_list is not None and len(consensus_list) == len(symbols)
        has_zfusion = zfusion_list is not None and len(zfusion_list) == len(symbols)
        has_detail = detail_list is not None and len(detail_list) == len(symbols)
        for idx, (sym, score) in enumerate(zip(symbols, scores, strict=True)):
            expected_price = price_map.get(sym)
            signal_side = signal_sides[idx]
            # 构建 quality JSONB
            quality_parts = {"consensus": consensus_list[idx]} if has_consensus else {}
            if has_zfusion:
                quality_parts["zfusion"] = round(zfusion_list[idx], 6)
            if has_detail:
                quality_parts["detail"] = detail_list[idx]
            if confidence_list is not None and idx < len(confidence_list) and confidence_list[idx] is not None:
                quality_parts["confidence"] = round(float(confidence_list[idx]), 4)
            quality = json.dumps(quality_parts) if quality_parts else None
            db.execute(
                score_sql,
                {
                    "run_id": run_id,
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "trade_date": prediction_trade_date,
                    "symbol": sym,
                    "feature_version": feature_version,
                    "universe_tag": universe_tag,
                    "score": score,
                    "regime": regime_value,
                    "signal_side": signal_side,
                    "expected_price": expected_price,
                    "expected_price_source": price_source_map.get(sym),
                    "quality": quality,
                    "market": contract_market,
                    "rank_pct": rank_pcts[idx],
                    "source": SOURCE_BATCH,
                },
            )

        # ── Step 3: 写入投研平台候选池快照 ────────────────────────────────
        db.execute(
            text("""
                DELETE FROM qm_research_candidate_snapshot
                WHERE run_id = :run_id
                  AND tenant_id = :tenant_id
                  AND user_id = :user_id
            """),
            {
                "run_id": run_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
            },
        )

        # 计算分数排名（分数越高排名越靠前）
        scored_signals = sorted(
            [(sym, score) for sym, score in zip(symbols, scores, strict=True)],
            key=lambda x: x[1],
            reverse=True,
        )
        rank_map = {sym: idx + 1 for idx, (sym, score) in enumerate(scored_signals)}

        candidate_sql = text("""
            INSERT INTO qm_research_candidate_snapshot (
                tenant_id, user_id, run_id, model_id,
                data_trade_date, prediction_trade_date,
                symbol, fusion_score, score_rank,
                signal_side, expected_price, universe_tag,
                confidence_level, created_at, updated_at
            ) VALUES (
                :tenant_id, :user_id, :run_id, :model_id,
                :data_trade_date, :prediction_trade_date,
                :symbol, :fusion_score, :score_rank,
                :signal_side, :expected_price, :universe_tag,
                :confidence_level, NOW(), NOW()
            )
            ON CONFLICT (tenant_id, user_id, run_id, symbol)
            DO UPDATE SET
                model_id = EXCLUDED.model_id,
                data_trade_date = EXCLUDED.data_trade_date,
                prediction_trade_date = EXCLUDED.prediction_trade_date,
                fusion_score = EXCLUDED.fusion_score,
                score_rank = EXCLUDED.score_rank,
                signal_side = EXCLUDED.signal_side,
                expected_price = EXCLUDED.expected_price,
                universe_tag = EXCLUDED.universe_tag,
                confidence_level = EXCLUDED.confidence_level,
                updated_at = NOW()
        """)
        for idx, (sym, score) in enumerate(zip(symbols, scores, strict=True)):
            signal_side = signal_sides[idx]
            if signal_side == "BUY":
                confidence_level = "high"
            elif signal_side == "SELL":
                confidence_level = "watch"
            else:
                confidence_level = "medium"
            # expected_price 复用 Step 2 的批量取价结果（同一份 price_map，不再重查）
            expected_price_val = price_map.get(sym)
            db.execute(
                candidate_sql,
                {
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "run_id": run_id,
                    "model_id": model_name,
                    "data_trade_date": inference_date,  # 推理日期（数据截止日期）
                    "prediction_trade_date": prediction_trade_date,
                    "symbol": sym,
                    "fusion_score": score,
                    "score_rank": rank_map.get(sym, 999999),
                    "signal_side": signal_side,
                    "expected_price": expected_price_val,
                    "universe_tag": "默认候选池",
                    "confidence_level": confidence_level,
                },
            )
        logger.info(
            f"[InferenceScriptRunner] 写入 {len(signals)} 条投研候选池快照, run_id={run_id}"
        )

        db.commit()
        logger.info(
            f"[InferenceScriptRunner] 写入 {len(signals)} 条信号, run_id={run_id}"
        )
