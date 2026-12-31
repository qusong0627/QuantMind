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
    2  = 数据质量不足（直接失败，不再触发兜底）
    其他非零 = 失败
"""

from __future__ import annotations

# 并发推理时，多个 worker 会同时执行 _persist_and_publish 写 engine_signal_scores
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

from backend.shared.model_paths import (
    models_fallback_production_dir,
    models_production_dir,
)

# QuantDB factor describe 结果缓存（TTL 300s）
# describe() 会全量扫描 parquet 求 min/max/schema，单次 ~2.6s；
# 预检/就绪检查高频调用时缓存以避免阻塞单 worker 事件循环。
_DESCRIBE_TTL = 300.0
_describe_cache: dict[str, tuple[float, Any]] = {}
_describe_lock = threading.Lock()


def _cached_describe(reader, source: str) -> Any:
    now = time.monotonic()
    with _describe_lock:
        hit = _describe_cache.get(source)
        if hit and now - hit[0] < _DESCRIBE_TTL:
            return hit[1]
    status = reader.describe(source)
    with _describe_lock:
        _describe_cache[source] = (time.monotonic(), status)
    return status
from sqlalchemy.orm import sessionmaker

from backend.services.engine.services.event_stream import EngineSignalStreamPublisher
from backend.shared.stock_utils import StockCodeUtil

logger = logging.getLogger(__name__)

# 并发推理时，多个 worker 会同时执行 _persist_and_publish 写 engine_signal_scores
# （DELETE 历史 + DELETE 当日 + INSERT 大量行）。并发写同一张表会触发 PostgreSQL
# 锁竞争，导致 worker 卡死。用模块级锁把写库串行化：推理子进程仍并发执行，
# 只有最终写库串行，既保留加速又避免锁冲突。
_INFER_PERSIST_LOCK = __import__("threading").Lock()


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


def _resolve_market_factor_data_dir(meta: dict) -> str:
    """按模型 metadata.context.market 解析因子数据根目录（HK→quanthk 等）。

    始终返回目标市场路径，目录不存在时不回退到 A 股 QuantDB，
    以便预检/推理对非 CN 模型给出正确失败路径。
    """
    try:
        from backend.services.engine.data_platform.quantdb_factor_reader import (
            market_data_dir, normalize_market,
        )
        market = normalize_market(
            str((meta.get("context") or {}).get("market") or "CN")
        )
        return str(market_data_dir(market))
    except Exception:  # noqa: BLE001
        return _resolve_quantdb_data_dir()


def _load_close_price_map(trade_date: str) -> dict[str, float]:
    """从 QuantDB 日线 parquet 一次加载当日收盘价。

    返回 {纯数字代码: close}，与 engine_signal_scores.symbol 口径一致。
    历史补全 / 批量推理均应走本地 parquet，禁止逐股打远程行情 Redis。
    失败返回空 dict（expected_price 置空，不拖垮写库）。
    """
    try:
        import pandas as pd

        day = date.fromisoformat(str(trade_date)[:10])
        dt = day.strftime("%Y%m%d")
        base = Path(_resolve_quantdb_data_dir())
        frame = None
        # 交易参考价优先不复权；分区缺失时退回前复权
        for sub in ("daily_unadjusted", "daily_forward"):
            part = base / "1_kline_data" / sub / f"dt={dt}"
            if not part.is_dir():
                continue
            files = sorted(part.glob("*.parquet"))
            if not files:
                continue
            chunks: list[Any] = []
            for pf in files:
                try:
                    chunks.append(pd.read_parquet(pf, columns=["symbol", "close"]))
                except Exception:
                    try:
                        chunk = pd.read_parquet(pf)
                        if {"symbol", "close"}.issubset(chunk.columns):
                            chunks.append(chunk[["symbol", "close"]])
                    except Exception:
                        continue
            if chunks:
                frame = pd.concat(chunks, ignore_index=True)
                break
        if frame is None or frame.empty:
            return {}
        out: dict[str, float] = {}
        for raw_sym, close in zip(
            frame["symbol"].astype(str), frame["close"], strict=False
        ):
            try:
                px = float(close)
            except (TypeError, ValueError):
                continue
            if not (px > 0) or px != px:  # NaN
                continue
            try:
                norm = StockCodeUtil.normalize(raw_sym)
            except Exception:
                norm = str(raw_sym).strip().upper()
            digits = re.sub(r"\D", "", norm)
            if digits:
                out[digits] = px
        logger.info(
            "[InferenceScriptRunner] QuantDB 收盘价已加载: date=%s, n=%d",
            str(trade_date)[:10],
            len(out),
        )
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[InferenceScriptRunner] QuantDB 收盘价加载失败"
            "（expected_price 将为空）: %s",
            exc,
        )
        return {}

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
# 信号明细落库保留窗口（自然日）。历史默认值 730 与注释/README 声称的「30 天」
# 不一致，且清理语句被 model_version+feature_version 绑死（见 _persist_locked
# Step 0.1），换过一次模型后旧 feature_version 的整块历史就再也没有删除路径。
# 现在取 365 天：保留一整年信号（与批量回测最大窗口同源），清理条件改为按
# tenant+user+日期，与 model_version/feature_version 无关；再叠加单日并存
# run 数上限，膨胀倍数从「无上限」收敛到固定值。更长窗口显式抬高该值。
_PREDICTION_RETENTION_DAYS = int(os.getenv("INFERENCE_PREDICTION_RETENTION_DAYS", "365"))
# 同一 (tenant, user, feature_version, 预测日) 最多并存多少个 run。
# engine_signal_scores 唯一键含 run_id，且 run_id 每次执行都是新 UUID，
# 自动补全/托管交易/技能脚本/手动点击在同一天上只会「追加」而不会覆盖
# （跨 run 删除因会误伤同日其它 run 已被移除，见 Step 0.2 注释）。
# 没有上限时，一轮失控的重推循环就能把单日截面复制几十份
# （每份 ~5000 行 × 两张表 + 索引）。超限时删除最旧的超额 run：
# 读侧一律取「最新 run」，正常运维（每日 2-3 个 run）不受影响。
_MAX_RUNS_PER_PREDICTION_DAY = int(os.getenv("INFERENCE_MAX_RUNS_PER_PREDICTION_DAY", "6"))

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
       - exit 2 → 数据质量不足，直接失败（脚本级兜底已彻底移除）

    系统内置 model_qlib / production 兜底模型已废弃，不再切换第二套脚本。
    """

    # exit code 2: 数据质量不足（历史约定；现直接失败，不再触发兜底）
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
        enable_fallback: bool = False,  # 兜底已彻底移除
    ):
        self.enable_fallback = False  # 强制禁用，忽略传入值
        # `models_production` 为历史兼容参数，等价于 primary_model_dir。
        # 系统内置 model_qlib/alpha158 已废弃，不再有隐式默认模型。
        resolved_primary = (
            primary_model_dir
            or models_production
            or models_production_dir()
        )
        self.primary_model_dir = Path(resolved_primary)
        # 兜底目录未配置时回落生产目录——这是本文件原有语义，与
        # model_registry / router_service 的「未配置 = 无兜底」不同，故显式声明。
        self.fallback_model_dir = Path(
            fallback_model_dir
            or models_fallback_production_dir(default_to_production=True)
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
        2) 相对路径默认转换为 /app/<path>。
        """
        raw = str(provider_uri or "").strip()
        if not raw:
            from backend.shared.qlib_paths import resolve_qlib_provider_uri
            raw = resolve_qlib_provider_uri()

        candidates: list[Path] = []
        p = Path(raw)
        if p.is_absolute():
            candidates.append(p)
        else:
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
        return str(Path("/app") / p)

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
            return str(
                primary_meta.get("data_dir")
                or os.getenv("MODEL_TRAINING_DATA_DIR", "/app/db/feature_snapshots")
            )
        if data_source == "quantdb_factors":
            return _resolve_market_factor_data_dir(primary_meta)
        try:
            from backend.shared.qlib_paths import resolve_qlib_provider_uri
            return resolve_qlib_provider_uri("CN")
        except Exception:
            return str(os.getenv("QLIB_PRIMARY_DATA_PATH", "db/qlib_data"))

    def _query_quantdb_readiness(self, trade_date: str) -> dict:
        meta = self._read_primary_metadata()
        try:
            from backend.services.engine.data_platform.quantdb_factor_reader import QuantDBFactorReader
            data_dir = Path(_resolve_market_factor_data_dir(meta))
            reader = QuantDBFactorReader(data_dir)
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
                        "detail": f"QuantDB {source} 最新可用 {status.max_date}，请求 {trade_date} 超出数据范围",
                        "latest_available_date": status.max_date,
                    }
                if status.min_date and trade_date < status.min_date:
                    return {
                        "ready": False,
                        "detail": f"QuantDB {source} 最早 {status.min_date}，请求 {trade_date} 早于数据起点",
                        "latest_available_date": status.min_date,
                    }
            schema_hash = str(meta.get("factor_schema_hash") or "")
            missing = [
                source for source in (meta.get("factor_field_sources") or {}).values()
                if source not in status.columns
            ]
            if missing:
                return {"ready": False, "detail": f"missing mapped fields: {missing[:5]}"}
            if schema_hash and schema_hash != status.schema_hash:
                # 兼容层：已有大量老模型（hash e405...）在目录统一为纯 dt=* 分区后
                # 因列集合新增 time/dt 等导致 hash 漂移（现 f7e9...），但训练所需
                # 43 个映射字段仍在当前 schema 中时放行，仅告警，避免全量老模型被硬阻断。
                try:
                    import logging as _lg

                    _lg.getLogger(__name__).warning(
                        "QuantDB schema hash compat pass: model %s vs current %s (mapped fields ok)",
                        schema_hash[:12],
                        status.schema_hash[:12],
                    )
                except Exception:
                    pass
                return {
                    "ready": True,
                    "detail": f"ok (compat hash {schema_hash[:8]}->{status.schema_hash[:8]})",
                    "latest_available_date": status.max_date,
                }
            return {
                "ready": True,
                "detail": "ok",
                "latest_available_date": status.max_date,
            }
        except Exception as exc:
            return {"ready": False, "detail": f"QuantDB unavailable: {exc}"}

    def _query_parquet_readiness(self, trade_date: str) -> dict:
        """
        Parquet 数据源就绪检查。
        当模型 metadata.json 中 data_source=parquet 时使用，
        检查对应年份的 parquet 文件是否存在且含有目标日期的数据。
        """
        meta = self._read_primary_metadata()
        # 解析 parquet 数据目录（优先 metadata 中的 data_dir，否则用默认路径）
        parquet_dir = Path(
            meta.get("data_dir")
            or os.getenv("MODEL_TRAINING_DATA_DIR", "/app/db/feature_snapshots")
        )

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
            latest = df["trade_date"].max()
            result = {
                "ready": ready,
                "detail": (
                    f"parquet={parquet_path.name}, date={trade_date}, rows={rows}"
                    + ("" if ready else " (该日期无数据)")
                ),
            }
            if latest:
                # 始终回传最新可用日，供前端日期选择器以检测到的数据为准
                result["latest_available_date"] = latest
                if not ready:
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
            last_date = (
                content.strip().splitlines()[-1] if content.strip() else "empty"
            )
            if trade_date in content:
                result = {
                    "ready": True,
                    "detail": f"qlib_data={provider_uri}, date={trade_date} (已在日历中找到)",
                }
            else:
                result = {
                    "ready": False,
                    "detail": f"qlib_data={provider_uri}, date={trade_date} (未在日历中找到，最后日期={last_date})",
                }
            if last_date != "empty":
                result["latest_available_date"] = last_date[:10]
            return result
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
            d = _date.fromisoformat(str(data_trade_date)[:10])
            return (d + timedelta(days=1)).isoformat()

        try:
            from backend.shared.trading_calendar import next_exchange_trading_day

            _MARKET_XCAL = {"A": "XSHG", "CN": "XSHG", "HK": "XHKG", "US": "XNYS"}
            xcal_name = _MARKET_XCAL[market_upper]
            base_date = _date.fromisoformat(str(data_trade_date)[:10])
            # 优先走项目统一交易所日历（已包含 2027 年官方公告休市），
            # 避免 exchange_calendars 截止 2026-12-31 时跨年越界抛错。
            return next_exchange_trading_day(xcal_name, base_date).isoformat()
        except Exception as e:
            raise RuntimeError(
                f"无法确定 {market_upper} 市场 {data_trade_date} 的下一交易日，停止推理；请检查交易日历"
            ) from e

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
                            COUNT(*) FILTER (WHERE trade_date = :trade_date AND close > 0) AS ready_rows,
                            MAX(trade_date) AS latest_available_date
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
            latest = (row or {}).get("latest_available_date")
            result = {"ready": ready, "detail": detail}
            if latest:
                result["latest_available_date"] = str(latest)[:10]
            return result
        except Exception as exc:
            return {"ready": False, "detail": f"dimension_readiness_query_error={exc}"}
        finally:
            db.close()

    # ------------------------------------------------------------------
    # 兜底执行
    # ------------------------------------------------------------------

    def _get_python_executable(self) -> str:
        """解析容器内正确的 Python 解释器路径。"""
        # 1. 优先检查环境变量
        env_py = os.getenv("PYTHON_EXECUTABLE")
        if env_py and Path(env_py).exists():
            return env_py
        # 2. 检查常用的容器内路径
        for p in [
            "/usr/local/bin/python3",
            "/usr/bin/python3",
            "/usr/local/bin/python",
            "/usr/bin/python",
        ]:
            if Path(p).exists():
                return p
        # 3. 兜底使用 sys.executable
        return sys.executable

    def _get_subprocess_env(self) -> dict:
        """构造子进程运行环境，确保路径和库能被正确找到。"""
        env = os.environ.copy()
        # 确保 /usr/local/bin 在 PATH 中，许多 pip 包安装在这里
        if "/usr/local/bin" not in env.get("PATH", ""):
            env["PATH"] = "/usr/local/bin:" + env.get("PATH", "")

        # 强制设置 PYTHONPATH
        curr_python_path = env.get("PYTHONPATH", "")
        if "/app" not in curr_python_path:
            env["PYTHONPATH"] = f"/app:{curr_python_path}".strip(":")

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
        """已彻底移除：不再执行任何兜底脚本，直接返回失败。"""
        _ = (tenant_id, user_id, redis_client, persist, pool_id)  # 保留签名兼容调用方
        return ExecutionResult(
            success=False,
            exit_code=self._EXIT_DATA_QUALITY,
            stdout="",
            stderr=v10_stderr,
            error=f"兜底已移除，原始失败: {fallback_reason}",
            run_id=run_id,
            fallback_used=False,
            fallback_reason=fallback_reason,
            failure_stage="fallback_removed",
            active_model_id=self.primary_model_id,
            active_data_source=self.primary_data_dir,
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
        try:
            prediction_trade_date = self._resolve_prediction_trade_date(
                date, market=model_market
            )
        except (RuntimeError, ValueError) as exc:
            return ExecutionResult(
                success=False,
                exit_code=1,
                stdout="",
                stderr="",
                error=str(exc),
                failure_stage="trading_calendar",
                data_trade_date=date,
                active_model_id=self.primary_model_id,
            )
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
                logger.error(
                    "[InferenceScriptRunner] 主模型脚本缺失，兜底已移除，直接失败 run_id=%s, reason=%s",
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

        expected_dim = self._resolve_expected_feature_dim()

        # 判断数据源：针对不同存储引擎执行对应的就绪检查
        if data_source == "parquet":
            readiness = self._query_parquet_readiness(trade_date=date)
        elif data_source == "quantdb_factors":
            readiness = self._query_quantdb_readiness(trade_date=date)
        elif data_source in ("qlib", "qlib_bin", "bin"):
            readiness = self._query_qlib_readiness(trade_date=date)
        else:
            # 默认回退到数据库维度检查（兼容旧模型）
            readiness = self._query_dimension_readiness(
                trade_date=date, expected_dim=expected_dim
            )

        logger.info(
            "[InferenceScriptRunner] 数据源就绪检查: source=%s, ready=%s, detail=%s",
            data_source or "default_db",
            readiness.get("ready"),
            readiness.get("detail"),
        )

        if not readiness.get("ready", False):
            fallback_reason = f"主模型维度门禁未通过: {readiness.get('detail', 'N/A')}"
            logger.error(
                "[InferenceScriptRunner] 主模型数据维度不足，兜底已移除，直接失败 run_id=%s, reason=%s",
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

        # 注入平台环境变量
        env = self._get_subprocess_env()
        # Resolve raw source directory.  Direct QuantDB models never fall back
        # to model_features_*.parquet.
        primary_meta = self._read_primary_metadata()
        parquet_data_dir = (
            _resolve_market_factor_data_dir(primary_meta)
            if data_source == "quantdb_factors" else str(
                primary_meta.get("data_dir")
                or os.getenv("MODEL_TRAINING_DATA_DIR", "/app/db/feature_snapshots")
            )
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
            # exit code 2 = 数据质量不足 → 兜底已移除，直接失败
            if exit_code == self._EXIT_DATA_QUALITY:
                fallback_reason = (
                    stderr.strip().splitlines()[-1]
                    if stderr.strip()
                    else "v10 数据质量不足"
                )
                logger.error(
                    f"[InferenceScriptRunner] v10 数据质量不足 (exit=2)，兜底已移除，直接失败 run_id={run_id}, reason={fallback_reason}"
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

        # 解析信号
        signals = self._parse_signals(str(out_file))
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
        # partial_applied=True 时跳过 feature_runs 写入（各 run 独立并存，互不删除）。
        partial_applied = False
        if symbols:
            target_norm = set()
            for s in symbols:
                try:
                    target_norm.add(StockCodeUtil.normalize(s))
                except Exception:
                    target_norm.add(str(s).strip())
            kept = []
            dropped = 0
            for sig in signals:
                try:
                    sig_sym = StockCodeUtil.normalize(str(sig.get("symbol") or ""))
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

        # 写库 + 发布 Redis Stream（partial 仅决定 feature_runs 是否写入；
        # 各 run 互不删除，读侧按 run_id 取数）。
        # persist=False（个股独立路线）时跳过，只返回内存信号。
        pool_scoped = bool(pool_id)
        if persist:
            self._persist_and_publish(
                run_id,
                prediction_trade_date,
                tenant_id,
                user_id,
                signals,
                active_model_id=self.primary_model_id,
                data_trade_date=date,
                partial=(partial_applied or pool_scoped),
            )

        # 写 Redis 完成标记
        if persist and redis_client is not None:
            try:
                redis_client.set(
                    f"{_COMPLETED_REDIS_KEY_PREFIX}:{prediction_trade_date}",
                    run_id,
                    ex=86400,
                )
            except Exception as exc:
                logger.warning(
                    f"[InferenceScriptRunner] 写 Redis 完成标记失败（不影响主流程）: {exc}"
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
        """双指标信号逻辑：百分比排名 + 共识度 + 绝对方向闸门 + 置信度。

        逻辑：
        - Top buy_pct 百分位 AND score > min_buy_score AND consensus >= min_consensus → BUY
        - Bottom sell_pct 百分位 AND score < max_sell_score AND consensus >= min_consensus → SELL
        - 分歧太大 (consensus < min_consensus) 或低置信 (confidence < min_confidence) → HOLD
        - 其余 → HOLD

        confidence_list 为 None 时跳过置信度门槛（兼容旧版）。
        """
        import numpy as np

        if not scores:
            return []

        arr = np.array(scores)
        n = len(arr)

        # 计算百分位阈值
        buy_threshold = np.percentile(arr, (1 - buy_pct) * 100)
        sell_threshold = np.percentile(arr, sell_pct * 100)

        # 生成信号（百分位 + 方向 + 共识度 + 置信度 四重约束）
        has_consensus = consensus_list is not None and len(consensus_list) == n
        has_confidence = confidence_list is not None and len(confidence_list) == n
        sides = []
        for i, s in enumerate(scores):
            # 置信度门槛（None 视为低置信 → HOLD，避免 NoneType 比较异常）
            conf = confidence_list[i] if has_confidence else None
            low_conf = conf is not None and conf < min_confidence
            if has_confidence and conf is None:
                low_conf = True
            is_buy = s >= buy_threshold and s > min_buy_score
            is_sell = s <= sell_threshold and s < max_sell_score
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
            f"score_range=[{arr.min():.4f}, {arr.max():.4f}], mean={arr.mean():.4f}"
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
    def _normalize_code(code: str) -> str:
        """提取纯 6 位数字代码，去掉 SH/SZ/BJ 前缀和 .SH/.SZ/.BJ 后缀。"""
        c = code.strip().upper()
        for prefix in ("SH", "SZ", "BJ"):
            if c.startswith(prefix):
                c = c[len(prefix):]
                break
        c = c.split(".")[0]
        return c

    @staticmethod
    def _normalize_signal_symbols(
        signals_sorted: list[dict],
    ) -> tuple[list[str], list[str]]:
        """返回 (raw_symbols, plain_symbols)。

        engine_signal_scores.symbol 约定为纯数字（600519，历史全库一致）。
        QuantDB 直读模型的 symbol 是前缀（SH600097）或后缀（600097.SH），
        落库/信号流/position_score 一律用归一后的纯数字；原始格式仅保留
        给行情 Redis 查价（需要市场前缀定位 stock:{code}.SH）。
        """
        raw = [str(s["symbol"]) for s in signals_sorted]
        return raw, [InferenceScriptRunner._normalize_code(x) for x in raw]

    @staticmethod
    def _exclude_st_enabled() -> bool:
        """是否在推理信号中剔除 ST/*ST。默认 False = 放开（保留 ST）。

        历史行为是硬编码强制剔除（全市场约 5200 只里约 200 只 ST 被丢弃）。
        现改为可配置：设置 INFERENCE_EXCLUDE_ST=true 可恢复剔除。
        """
        return os.getenv("INFERENCE_EXCLUDE_ST", "false").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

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
    def _parse_signals(file_path: str) -> list[dict] | None:
        """从指定的 json 文件读取信号数组，解析成功后自动删除文件。返回 None 表示失败。"""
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

        # 获取 ST 股票列表（预计算标准化代码集合）。
        # 默认放开 ST（不再剔除）；仅 INFERENCE_EXCLUDE_ST=true 时恢复剔除。
        exclude_st = InferenceScriptRunner._exclude_st_enabled()
        st_normalized: set[str] = set()
        if exclude_st:
            st_symbols = InferenceScriptRunner._get_st_symbols()
            st_normalized = {
                InferenceScriptRunner._normalize_code(s) for s in st_symbols
            }

        valid = []
        for item in data:
            if isinstance(item, dict) and "symbol" in item and "score" in item:
                try:
                    symbol = str(item["symbol"]).strip().upper()
                    # 1. 排除 B 股: 上海 B (900xxx), 深圳 B (200xxx)
                    if symbol.startswith("SH900") or symbol.startswith("SZ200"):
                        continue
                    if ".SH" in symbol and symbol.startswith("900"):
                        continue
                    if ".SZ" in symbol and symbol.startswith("200"):
                        continue
                    # 处理无前缀的纯数字
                    if symbol.isdigit() and len(symbol) == 6:
                        if symbol.startswith("900") or symbol.startswith("200"):
                            continue

                    # 2. 排除北交所: BJ 前缀或 .BJ 后缀，或数字开头 (43, 83, 87, 88)
                    if symbol.startswith("BJ") or ".BJ" in symbol:
                        continue
                    if symbol.startswith(("43", "83", "87", "88", "92")):
                        continue

                    # 3. 排除指数代码: SH000xxx, SZ399xxx 等
                    if symbol.startswith("SH000") or symbol.startswith("SZ399"):
                        continue
                    if symbol.startswith("000") and symbol.endswith(".SH"):
                        continue
                    if symbol.startswith("399") and symbol.endswith(".SZ"):
                        continue

                    # 4. 排除 ST/*ST 股票（代码匹配 + 名称匹配）。
                    #    默认放开；仅 INFERENCE_EXCLUDE_ST=true 时启用。
                    if exclude_st:
                        sym_code = InferenceScriptRunner._normalize_code(symbol)
                        if sym_code and sym_code in st_normalized:
                            continue
                        # 名称包含 ST 的也要排除（兜底）
                        name = str(item.get("name", "")).upper()
                        if "ST" in name and ("*" in name or name.startswith("ST")):
                            continue

                    valid.append(
                        {
                            "symbol": str(item["symbol"]),
                            "score": float(item["score"]),
                            "consensus": int(item.get("consensus", 0)),
                            "zfusion": float(item.get("zfusion", 0.0)),
                            "detail": item.get("detail", {}),
                        }
                    )
                except (ValueError, TypeError):
                    pass
        return valid if valid else None

    @staticmethod
    def _normalize_model_bucket(model_id: str | None) -> str:
        raw = str(model_id or "").strip().lower()
        if not raw:
            return "inference_script"
        slug = re.sub(r"[^a-z0-9_]+", "_", raw).strip("_")
        return slug[:48] if slug else "inference_script"

    @classmethod
    def _resolve_feature_version(cls, model_id: str | None) -> str:
        return f"script_v1_{cls._normalize_model_bucket(model_id)}"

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
    ) -> None:
        """
        将推理结果写入 engine_signal_scores 并发布到 Redis Stream。

        存储策略：各 run 独立并存（unique 键含 run_id），同日同桶多 run 互不删除。
        partial=True（单股补推/股票池）时跳过 feature_runs 写入（不污染全市场就绪标记）。

        Args:
            data_trade_date: 推理日期（数据截止日期），若不传则默认等于 prediction_trade_date
        """
        # 按分数降序排列，排名越靠前分数越高
        signals_sorted = sorted(signals, key=lambda x: x["score"], reverse=True)
        # symbol 统一归一为纯数字（落库/信号流/position_score 约定），
        # raw 保留原始格式给行情 Redis 查价
        raw_symbols, symbols = InferenceScriptRunner._normalize_signal_symbols(
            signals_sorted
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
            with _INFER_PERSIST_LOCK:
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
            logger.error(f"[InferenceScriptRunner] 写库失败: {exc}")
            db.rollback()
        finally:
            db.close()
            try:
                sync_engine.dispose()
            except Exception:
                pass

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
                    import asyncio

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

                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        # celery 同步上下文: 没有运行中的事件循环
                        asyncio.run(_push_to_tdx())
                    else:
                        asyncio.create_task(_push_to_tdx())

                    # === 滚动买卖检查 (分数>2.2买/掉下2.2卖/大盘MA20过滤) ===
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
                        asyncio.get_running_loop()
                    except RuntimeError:
                        asyncio.run(_run_rolling_push())
                    else:
                        asyncio.create_task(_run_rolling_push())
                except Exception as exc:
                    logger.warning(
                        f"[InferenceScriptRunner] 推送通达信失败（不影响结果）: {exc}"
                    )
        except Exception as exc:
            logger.warning(
                f"[InferenceScriptRunner] 信号发布失败（不影响 DB 结果）: {exc}"
            )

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
    ) -> None:
        """写库逻辑（在 _INFER_PERSIST_LOCK 保护下执行）。

        并发推理时多个 worker 会同时写 engine_signal_scores / engine_feature_runs /
        qm_research_candidate_snapshot。PostgreSQL 对并发 DELETE+INSERT 大量行会
        发生锁竞争甚至卡死，因此把整个写库串行化。推理子进程仍并发执行，仅写库串行。
        """
        prediction_day = date.fromisoformat(prediction_trade_date)
        retention_floor = (
            prediction_day - timedelta(days=max(1, _PREDICTION_RETENTION_DAYS))
        ).isoformat()

        # ── Step 0.1: 清理超出保留期的历史数据 ────────────────────────────
        # 窗口取 INFERENCE_PREDICTION_RETENTION_DAYS（默认 365 天）。
        # 旧写法把删除条件绑死在 model_version='inference_script' + 本次的
        # feature_version 上，两个后果：
        #   1) 精调/换模型会生成新 model_id → 新 feature_version
        #      （_resolve_feature_version = script_v1_{model_id slug}），
        #      旧模型的整块历史从此没有任何删除路径，只会随重训练永久堆积；
        #   2) /engine/runs/{run_id}/signal-ready 用调用方传入的 model_version/
        #      feature_version 落库（realtime_contract.py），同样永远命中不了。
        # 保留策略按「谁写的」分区没有业务意义（表按 tenant/user 隔离），因此这里
        # 只按 tenant_id + user_id + trade_date 清，覆盖全部来源。
        # 额外条件 created_at < now()-1day：批量回测会在一次任务里连写几十上百个
        # 历史日，聚合阶段还要回读它们；没有这个保护，写最新一天时就会把本轮刚写好
        # 的早期日期顺手删掉，聚合结果静默缺日。
        db.execute(
            text("""
                DELETE FROM engine_signal_scores
                WHERE tenant_id = :tenant_id
                  AND user_id = :user_id
                  AND trade_date < :retention_floor
                  AND created_at < NOW() - INTERVAL '1 day'
            """),
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "retention_floor": retention_floor,
            },
        )
        db.execute(
            text("""
                DELETE FROM engine_feature_runs
                WHERE tenant_id = :tenant_id
                  AND user_id = :user_id
                  AND trade_date < :retention_floor
                  AND created_at < NOW() - INTERVAL '1 day'
            """),
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "retention_floor": retention_floor,
            },
        )
        # 候选池快照此前只在 Step 3 按 run_id 删（重试幂等），没有任何时间维度
        # 清理 → 每次重推理都是净新增，是全库增长最快的一张表（线上 84 万行中
        # 约 25 万行来自 2026-09-25 一轮 OOM 重推循环）。口径与上面一致，
        # 按信号生效日（prediction_trade_date）保留同一窗口。
        db.execute(
            text("""
                DELETE FROM qm_research_candidate_snapshot
                WHERE tenant_id = :tenant_id
                  AND user_id = :user_id
                  AND prediction_trade_date < :retention_floor
                  AND created_at < NOW() - INTERVAL '1 day'
            """),
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "retention_floor": retention_floor,
            },
        )

        # ── Step 0.1b: 单日并存 run 数硬上限（防失控循环净新增）────────────
        # 唯一键含 run_id + 每次执行都是新 UUID，意味着「重推同一天」是追加而非
        # 覆盖。自动补全每 30 分钟一轮，一旦 pred.parquet 缺口不闭合就会反复追加
        # 整天截面（~5000 行 × 两张表 + 索引）。这里把同一 (fv, 预测日) 并存的
        # 全市场量级 run 数限制在 INFERENCE_MAX_RUNS_PER_PREDICTION_DAY 内，
        # 超出部分从最旧开始淘汰明细：读侧一律取最新 run，淘汰更早的副本
        # 不影响在途链路（单股补推/股票池的小 run 不参与，避免误伤 predict-stock）。
        _cap = max(1, _MAX_RUNS_PER_PREDICTION_DAY)
        _same_day_runs = db.execute(
            text("""
                SELECT run_id, max(created_at) AS last_created
                FROM engine_signal_scores
                WHERE tenant_id = :tenant_id
                  AND user_id = :user_id
                  AND feature_version = :feature_version
                  AND trade_date = :trade_date
                  AND run_id <> :run_id
                GROUP BY run_id
                HAVING count(*) >= :min_symbols
                ORDER BY max(created_at) ASC
            """),
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "feature_version": feature_version,
                "trade_date": prediction_trade_date,
                "run_id": run_id,
                # 只淘汰「全市场量级」的旧 run：阈值与守卫口径一致（1000 只），
                # 股票池/单股补推的小 run 留给各自的读侧，不参与淘汰。
                "min_symbols": max(1000, _MIN_READY_FLOOR),
            },
        ).fetchall()
        # 升序排列，末尾是最新；本次还要再写入 1 个 run，故只保留最后 cap-1 个
        surplus_run_ids = [
            str(r[0]) for r in _same_day_runs[: max(0, len(_same_day_runs) - (_cap - 1))]
        ]
        if surplus_run_ids:
            db.execute(
                text("""
                    DELETE FROM engine_signal_scores
                    WHERE run_id = ANY(:run_ids)
                      AND tenant_id = :tenant_id
                      AND user_id = :user_id
                """),
                {"run_ids": surplus_run_ids, "tenant_id": tenant_id, "user_id": user_id},
            )
            db.execute(
                text("""
                    DELETE FROM qm_research_candidate_snapshot
                    WHERE run_id = ANY(:run_ids)
                      AND tenant_id = :tenant_id
                      AND user_id = :user_id
                """),
                {"run_ids": surplus_run_ids, "tenant_id": tenant_id, "user_id": user_id},
            )
            db.execute(
                text("""
                    DELETE FROM engine_feature_runs
                    WHERE run_id = ANY(:run_ids)
                      AND tenant_id = :tenant_id
                      AND user_id = :user_id
                """),
                {"run_ids": surplus_run_ids, "tenant_id": tenant_id, "user_id": user_id},
            )
            # 推理历史记录不删（策略/托管/订单会以 run_id 回链，删了会断审计），
            # 只把它标成 archived：读侧按 status='completed' 过滤，自然看不到，
            # 也不会出现「点进详情是空」的误导。
            db.execute(
                text("""
                    UPDATE qm_model_inference_runs
                    SET status = 'archived',
                        failure_stage = 'storage_recycled',
                        error_message = '单日并存 run 超过 INFERENCE_MAX_RUNS_PER_PREDICTION_DAY，明细已回收',
                        updated_at = NOW()
                    WHERE run_id = ANY(:run_ids)
                      AND tenant_id = :tenant_id
                      AND user_id = :user_id
                """),
                {"run_ids": surplus_run_ids, "tenant_id": tenant_id, "user_id": user_id},
            )
            # 设置表里的 last_run_id 不能指向已被回收的 run
            db.execute(
                text("""
                    UPDATE qm_model_inference_settings
                    SET last_run_id = NULL, last_run_json = NULL, updated_at = NOW()
                    WHERE tenant_id = :tenant_id
                      AND user_id = :user_id
                      AND last_run_id = ANY(:run_ids)
                """),
                {"run_ids": surplus_run_ids, "tenant_id": tenant_id, "user_id": user_id},
            )
            logger.warning(
                "[InferenceScriptRunner] 单日并存 run 超过上限 %d，已淘汰最旧 %d 个: %s "
                "(fv=%s, trade_date=%s)",
                _cap,
                len(surplus_run_ids),
                ",".join(surplus_run_ids[:5]),
                feature_version,
                prediction_trade_date,
            )

        # ── Step 0.2: 幂等清理（仅本 run_id，不碰其它 run）───────────────
        # 历史逻辑按 (date, bucket[, symbols]) 跨 run 删除，导致池/单股 partial
        # run 把同日全市场旧 run 的同 symbol 行删掉（旧 run 的 signals_count
        # 仍是 5000 快照，明细却只剩 4000），全量重跑也会清空同日其它 run。
        # 读侧一律按 run_id 取数（详情/批量/选股均已是 run_id 口径），无需破坏式
        # “最新截面”覆盖。这里只清本 run_id 的残留（重试幂等），其它 run 原样保留。
        _sym_filter = " AND symbol = ANY(:partial_symbols)" if partial else ""
        db.execute(
            text(f"""
                DELETE FROM engine_signal_scores
                WHERE run_id      = :run_id
                  AND trade_date    = :trade_date
                  AND tenant_id    = :tenant_id
                  AND user_id      = :user_id
                  AND model_version = 'inference_script'
                  AND feature_version = :feature_version
                  {_sym_filter}
            """),
            {
                "run_id": run_id,
                "trade_date": prediction_trade_date,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "feature_version": feature_version,
                "partial_symbols": symbols if partial else None,
            },
        )
        if partial:
            logger.info(
                f"[InferenceScriptRunner] 幂等清理: 本 run {len(symbols)} 只标的残留(单股补推/股票池), run_id={run_id}"
            )
        else:
            # 同步清理本 run 的旧 feature_runs 记录（其它 run 保留）
            db.execute(
                text("""
                    DELETE FROM engine_feature_runs
                    WHERE run_id = :run_id
                      AND trade_date = :trade_date
                      AND tenant_id  = :tenant_id
                      AND user_id    = :user_id
                      AND source     = 'inference_script'
                      AND feature_version = :feature_version
                """),
                {
                    "run_id": run_id,
                    "trade_date": prediction_trade_date,
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "feature_version": feature_version,
                },
            )
        logger.info(
            f"[InferenceScriptRunner] 幂等清理完成(仅本run, partial={partial}), run_id={run_id}"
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
        # expected_price 一律从 QuantDB 日线 parquet 按推理数据日取收盘价：
        # 历史补全与当日推理同源、一次加载；禁止对 ~5000 股逐个打远程行情 Redis
        # （此前单日写库因此卡在 5–7 分钟）。
        _ = raw_symbols  # 保留签名兼容；价格已不再依赖 Redis 前缀键
        price_map = _load_close_price_map(inference_date)

        score_sql = text("""
            INSERT INTO engine_signal_scores (
                run_id, tenant_id, user_id, trade_date, symbol,
                model_version, feature_version,
                light_score, tft_score, fusion_score, risk_weight, regime,
                signal_side, expected_price, quality, created_at
            ) VALUES (
                :run_id, :tenant_id, :user_id, :trade_date, :symbol,
                'inference_script', :feature_version,
                NULL, NULL, :score, 1.0, 'normal',
                :signal_side, :expected_price, CAST(:quality AS jsonb), NOW()
            )
            ON CONFLICT (tenant_id, user_id, trade_date, symbol, model_version, feature_version, run_id)
            DO UPDATE SET
                fusion_score = EXCLUDED.fusion_score,
                signal_side = EXCLUDED.signal_side,
                expected_price = EXCLUDED.expected_price,
                quality = EXCLUDED.quality
        """)
        has_consensus = consensus_list is not None and len(consensus_list) == len(symbols)
        has_zfusion = zfusion_list is not None and len(zfusion_list) == len(symbols)
        has_detail = detail_list is not None and len(detail_list) == len(symbols)
        score_rows: list[dict[str, Any]] = []
        price_by_sym: dict[str, float | None] = {}
        for idx, (sym, score) in enumerate(zip(symbols, scores, strict=True)):
            signal_side = signal_sides[idx]
            quality_parts = {"consensus": consensus_list[idx]} if has_consensus else {}
            if has_zfusion:
                quality_parts["zfusion"] = round(zfusion_list[idx], 6)
            if has_detail:
                quality_parts["detail"] = detail_list[idx]
            if (
                confidence_list is not None
                and idx < len(confidence_list)
                and confidence_list[idx] is not None
            ):
                quality_parts["confidence"] = round(float(confidence_list[idx]), 4)
            quality = json.dumps(quality_parts) if quality_parts else None
            digits = re.sub(r"\D", "", str(sym))
            expected_price = price_map.get(digits) if digits else None
            price_by_sym[str(sym)] = expected_price
            score_rows.append(
                {
                    "run_id": run_id,
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "trade_date": prediction_trade_date,
                    "symbol": sym,
                    "feature_version": feature_version,
                    "score": score,
                    "signal_side": signal_side,
                    "expected_price": expected_price,
                    "quality": quality,
                }
            )
        if score_rows:
            db.execute(score_sql, score_rows)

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
        candidate_rows: list[dict[str, Any]] = []
        for idx, (sym, score) in enumerate(zip(symbols, scores, strict=True)):
            signal_side = signal_sides[idx]
            if signal_side == "BUY":
                confidence_level = "high"
            elif signal_side == "SELL":
                confidence_level = "watch"
            else:
                confidence_level = "medium"
            candidate_rows.append(
                {
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "run_id": run_id,
                    "model_id": model_name,
                    "data_trade_date": inference_date,
                    "prediction_trade_date": prediction_trade_date,
                    "symbol": sym,
                    "fusion_score": score,
                    "score_rank": rank_map.get(sym, 999999),
                    "signal_side": signal_side,
                    "expected_price": price_by_sym.get(str(sym)),
                    "universe_tag": "默认候选池",
                    "confidence_level": confidence_level,
                }
            )
        if candidate_rows:
            db.execute(candidate_sql, candidate_rows)
        logger.info(
            f"[InferenceScriptRunner] 写入 {len(signals)} 条投研候选池快照, run_id={run_id}"
        )

        db.commit()
        logger.info(
            f"[InferenceScriptRunner] 写入 {len(signals)} 条信号, run_id={run_id}"
        )
