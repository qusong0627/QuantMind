"""管理员 - QuantDB SDK 控制台

GET  /api/v1/admin/data-platform/quantdb/info            SDK 安装/连接状态、账户与流量配额
GET  /api/v1/admin/data-platform/quantdb/config          API Key 配置状态（脱敏）
POST /api/v1/admin/data-platform/quantdb/config          写入 API Key（落盘 config/runtime.env）
GET  /api/v1/admin/data-platform/quantdb/catalog         数据集目录（6 大类 / 31 数据集）+ 本地落盘统计
GET  /api/v1/admin/data-platform/quantdb/preview         数据集预览（本地 parquet 优先，零流量）
GET  /api/v1/admin/data-platform/quantdb/remote-meta     远端各数据集日期范围/行数
GET  /api/v1/admin/data-platform/quantdb/diff            远端 vs 本地差异（哪些数据集有更新）
POST /api/v1/admin/data-platform/quantdb/sync-datasets   按数据集同步（后台任务，可选写 PG / 重建 Qlib）
GET  /api/v1/admin/data-platform/quantdb/sync-jobs       同步任务列表
GET  /api/v1/admin/data-platform/quantdb/sync-jobs/{id}  单个任务进度
POST /api/v1/admin/data-platform/quantdb/sync-jobs/{id}/cancel  取消同步任务
GET  /api/v1/admin/data-platform/quantdb/modelscope/preflight  魔搭远端预检（文件数/字节/磁盘余量）
POST /api/v1/admin/data-platform/quantdb/modelscope/init       从魔搭拉取并覆盖本地数据目录
GET  /api/v1/admin/data-platform/quantdb/modelscope/jobs       初始化任务列表
GET  /api/v1/admin/data-platform/quantdb/modelscope/jobs/{id}  初始化任务进度
POST /api/v1/admin/data-platform/quantdb/modelscope/jobs/{id}/cancel  取消初始化任务
POST /api/v1/admin/data-platform/quantdb/query-kline     远端 K 线查询（消耗流量）
GET  /api/v1/admin/data-platform/quantdb/stock-list      远端股票列表
GET  /api/v1/admin/data-platform/quantdb/calendar        远端交易日历
GET  /api/v1/admin/data-platform/quantdb/quality         同步语义质量报告（覆盖/行数/列集）
GET  /api/v1/admin/data-platform/quantdb/usage-stats     按数据集下载量/失败/耗时
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.services.api.user_app.middleware.auth import require_admin
from backend.shared.runtime_secrets import mask_secret, set_secret

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_admin)])  # 路由器级认证兜底

MAX_PREVIEW_ROWS = 200
MAX_MANIFEST_FILES = 500
MAX_SYMBOL_CHOICES = 500
# 云端增量同步清单（quantdb_daily_sync.V2_DATASETS/V1_DATASETS）未收录的数据集，
# 同步任务里标 skipped 而不是 up_to_date，避免前端显示成绿色「最新」。
UNSUPPORTED_SYNC_REASON = "云端增量同步暂不支持该数据集，请用「本地扫描」导入"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 数据集目录
# ---------------------------------------------------------------------------
# 规格定义在 backend/shared/quantdb_datasets.py（供管理台与本地扫描脚本共用）
from backend.shared.quantdb_datasets import DATASETS, DatasetSpec, GROUPS  # noqa: E402

_BY_NAME = {ds.dataset: ds for ds in DATASETS}


def _spec(dataset: str) -> DatasetSpec:
    spec = _BY_NAME.get(dataset)
    if spec is None:
        raise HTTPException(status_code=400, detail=f"未知数据集: {dataset}")
    return spec


def _data_dir() -> Path:
    from backend.services.engine.data_platform.quantdb_hub import _resolve_data_dir
    return _resolve_data_dir()


# ---------------------------------------------------------------------------
# 本地落盘统计
# ---------------------------------------------------------------------------
def _partition_dates(root: Path) -> list[str]:
    """分区目录可用日期/季度。支持 dt=YYYYMMDD（按日）与 quarter=YYYYQN（按季）。"""
    out = []
    for p in root.iterdir():
        if p.is_dir() and p.name.startswith("dt="):
            out.append(p.name[3:])
        elif p.is_dir() and p.name.startswith("quarter="):
            out.append(p.name[8:])  # 2026Q2
    out.sort()
    return out


_DATE_IN_NAME = re.compile(r"(20\d{6})")


def _dataset_dates(spec: DatasetSpec, d: Path) -> list[str]:
    """按日数据集的可用日期。

    l1_factors 等为混合布局：既有 dt=YYYYMMDD/ 分区目录，也有平铺的
    {dataset}_YYYYMMDD.parquet；两者都要计入，否则区间会严重低估。
    """
    dates = set(_partition_dates(d))
    for f in d.glob("*.parquet"):
        m = _DATE_IN_NAME.search(f.stem)
        if m:
            dates.add(m.group(1))
    return sorted(dates)


def _dataset_stats(spec: DatasetSpec, root: Path) -> dict[str, Any]:
    """统计单个数据集的本地落盘情况。"""
    d = root / spec.rel_dir
    if not d.is_dir():
        return {"synced": False, "files": 0, "size_mb": 0.0}

    files = [f for f in d.rglob("*.parquet") if f.is_file()]
    size_mb = round(sum(f.stat().st_size for f in files) / 1024 / 1024, 1)
    stats: dict[str, Any] = {"synced": bool(files), "files": len(files), "size_mb": size_mb}

    if spec.layout == "partition":
        dates = _dataset_dates(spec, d)
        if dates:
            stats["start_date"] = dates[0]
            stats["end_date"] = dates[-1]
            stats["partitions"] = len(dates)
    if files:
        latest = max(f.stat().st_mtime for f in files)
        stats["updated_at"] = datetime.fromtimestamp(latest, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return stats


def _build_catalog_payload(root: Path) -> dict[str, Any]:
    """同步组装目录载荷（含全量磁盘扫盘）。

    调用方必须经 asyncio.to_thread 执行，禁止在事件循环线程直接调用，
    否则单 worker 下 /health 会被长时间饿死并触发 watchdog 重启。
    """
    items = []
    for spec in DATASETS:
        items.append({
            "dataset": spec.dataset,
            "name": spec.name,
            "group": spec.group,
            "category_id": spec.category_id,
            "layout": spec.layout,
            "rel_dir": spec.rel_dir,
            "note": spec.note,
            **_dataset_stats(spec, root),
        })

    groups = []
    for g in GROUPS:
        members = [it for it in items if it["group"] == g["id"]]
        groups.append({
            **g,
            "dataset_count": len(members),
            "synced_count": sum(1 for it in members if it["synced"]),
            "files": sum(it["files"] for it in members),
            "size_mb": round(sum(it["size_mb"] for it in members), 1),
        })

    return {
        "data_dir": str(root),
        "groups": groups,
        "datasets": items,
        "timestamp": _now_iso(),
    }


@router.get("/catalog")
async def get_catalog(current_user: dict = Depends(require_admin)):
    """返回数据集目录（按大类分组）+ 本地落盘统计。"""
    try:
        root = _data_dir()
        payload = await asyncio.to_thread(_build_catalog_payload, root)

        return {
            "success": True,
            "data": payload,
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb catalog failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}")


# ---------------------------------------------------------------------------
# 数据源勾选配置
# ---------------------------------------------------------------------------
@router.get("/data-sources")
async def get_data_sources(current_user: dict = Depends(require_admin)):
    from backend.shared.data_source_config import list_sources

    return {
        "success": True,
        "data": {
            "market": "A",
            "sources": list_sources("A"),
            "timestamp": _now_iso(),
        },
    }


class DataSourcesRequest(BaseModel):
    """数据源勾选状态 {source: enabled}。

    注意: 必须定义在本文件任何引用它的路由之前——from __future__ import annotations
    下 FastAPI 在装饰器执行时即解析类型,类若定义在文件后部会抛
    PydanticUndefinedAnnotation 导致整个 api 服务启动崩溃。
    """

    sources: dict[str, bool] = Field(..., description="数据源勾选状态 {source: enabled}")


@router.post("/data-sources")
async def save_data_sources(payload: DataSourcesRequest, current_user: dict = Depends(require_admin)):
    from backend.shared.data_source_config import save_sources

    saved = save_sources("A", payload.sources)
    return {
        "success": True,
        "data": {
            "market": "A",
            "sources": saved,
            "timestamp": _now_iso(),
        },
    }


# ---------------------------------------------------------------------------
# 数据预览
# ---------------------------------------------------------------------------
def _pick_local_file(spec: DatasetSpec, root: Path, symbol: str | None) -> Path | None:
    """选定要预览的单个 parquet：分区取最新交易日，标的层取指定/首个标的。"""
    d = root / spec.rel_dir
    if not d.is_dir():
        return None

    if spec.layout == "partition":
        dates = _partition_dates(d)
        for dt in reversed(dates):
            files = sorted((d / f"dt={dt}").glob("*.parquet"))
            if files:
                return files[0]
        # l1_factors 等混合布局：分区目录缺失时回退平铺文件
        flat = sorted(d.glob("*.parquet"))
        return flat[-1] if flat else None

    files = sorted(f for f in d.glob("*.parquet") if f.is_file())
    if not files:
        return None
    if symbol:
        target = symbol.strip().upper()
        for f in files:
            if f.stem.upper() == target:
                return f
        raise HTTPException(status_code=404, detail=f"{spec.dataset} 无 {symbol} 的本地文件")
    # instrument_detail 数据集：SDK 新版落盘 instrument_list.parquet，优先新版
    if spec.dataset == "instrument_detail":
        for f in files:
            if f.stem == "instrument_list":
                return f
    return files[0]


def _symbol_choices(spec: DatasetSpec, root: Path) -> dict[str, Any]:
    if spec.layout != "symbol":
        return {}
    d = root / spec.rel_dir
    if not d.is_dir():
        return {}
    stems = sorted(f.stem for f in d.glob("*.parquet") if f.is_file())
    return {
        "symbol_total": len(stems),
        "symbol_choices": stems[:MAX_SYMBOL_CHOICES],
    }


def _json_safe(value: Any) -> Any:
    """把 parquet 单元格转成可 JSON 序列化的值。

    instrument_detail 等数据集含 ndarray/list 单元格，且浮点列可能有 NaN/Inf，
    两者都无法直接进 JSON，需要逐值处理而不能用 DataFrame.replace。
    """
    import numpy as np
    import pandas as pd

    if value is None:
        return None
    if isinstance(value, (np.ndarray, list, tuple, set)):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (np.integer, int)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, (np.floating, float)):
        f = float(value)
        return None if (f != f or f in (float("inf"), float("-inf"))) else f
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    if value is pd.NaT:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, (str, bytes)):
        return value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    return str(value)


def _json_safe_records(df: Any) -> list[dict[str, Any]]:
    return [
        {str(k): _json_safe(v) for k, v in row.items()}
        for row in df.to_dict(orient="records")
    ]


@router.get("/preview")
async def preview_dataset(
    dataset: str = Query(..., description="数据集名，如 daily_forward"),
    symbol: str | None = Query(None, description="标的层数据集指定标的，如 600519.SH"),
    limit: int = Query(50, ge=1, le=MAX_PREVIEW_ROWS),
    remote: bool = Query(False, description="强制走远端 SDK 预览"),
    current_user: dict = Depends(require_admin),
):
    """预览数据集样本。本地 parquet 优先（零流量），缺失时回退 SDK 远端预览。"""
    import pandas as pd

    spec = _spec(dataset)
    root = _data_dir()

    file_path = None if remote else _pick_local_file(spec, root, symbol)

    try:
        if file_path is not None:
            df = pd.read_parquet(file_path)
            source = "local"
            file_label = str(file_path.relative_to(root))
        else:
            from backend.services.engine.data_platform.adapters.quantdb_adapter import (
                _get_client,
                _to_qdb_symbol,
            )
            client = _get_client()
            df = client.preview_as_df(
                category_id=spec.category_id,
                sub_category=spec.dataset,
                symbol=_to_qdb_symbol(symbol) if symbol else None,
                limit=limit,
            )
            source = "remote"
            file_label = None
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb preview failed (%s): %s", dataset, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"预览失败: {exc}")

    if df is None or df.empty:
        return {
            "success": True,
            "data": {
                "dataset": dataset,
                "source": source,
                "rows_total": 0,
                "columns": [],
                "data": [],
                **_symbol_choices(spec, root),
                "timestamp": _now_iso(),
            },
        }

    columns = [{"name": str(c), "dtype": str(df[c].dtype)} for c in df.columns]
    records = _json_safe_records(df.head(limit))

    return {
        "success": True,
        "data": {
            "dataset": dataset,
            "name": spec.name,
            "source": source,
            "file": file_label,
            "rows_total": int(len(df)),
            "column_count": len(columns),
            "columns": columns,
            "data": records,
            **_symbol_choices(spec, root),
            "timestamp": _now_iso(),
        },
    }


@router.get("/remote-meta")
async def get_remote_meta(current_user: dict = Depends(require_admin)):
    """查询远端各数据集的日期范围与行数（网关 JSON，不消耗流量）。"""
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import _get_client
        df = _get_client().query_meta()
        if df is None or df.empty:
            return {"success": True, "data": {"rows": 0, "columns": [], "data": []}}
        return {
            "success": True,
            "data": {
                "rows": int(len(df)),
                "columns": [str(c) for c in df.columns],
                "data": _json_safe_records(df),
                "timestamp": _now_iso(),
            },
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb remote meta failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}")


# ---------------------------------------------------------------------------
# 按数据集同步
# ---------------------------------------------------------------------------
class SyncDatasetsRequest(BaseModel):
    datasets: list[str] = Field(..., min_length=1, description="数据集名列表")
    with_pg: bool = Field(False, description="同步后从 parquet 填充 PG stock_daily_latest")
    with_qlib: bool = Field(False, description="同步后增量重建 Qlib 缓存")
    pg_full: bool = Field(False, description="PG 全量重灌（默认增量）")
    force_budget: bool = Field(
        False, description="预算不足时显式放行（需管理台二次确认）"
    )


_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()
_job_counter = itertools.count(1)
MAX_JOB_HISTORY = 20


def _job_update(job_id: str, **fields: Any) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.update(fields)


def _sync_with_fallback(client: Any, dataset: str, save_dir: str, job_id: str | None = None) -> dict[str, Any]:
    """同步数据集，SHA-256/SSL 错误时自动回退到 manifest 逐文件下载。"""
    try:
        return client.sync_dataset(dataset=dataset, save_dir=save_dir)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).lower()
        if any(kw in msg for kw in ("sha-256", "sha256", "校验", "ssl", "eof", "connection")):
            logger.info("quantdb sync %s: sync_dataset failed (%s), falling back to manifest", dataset, type(exc).__name__)
            return _sync_manifest_fallback(client, dataset, save_dir, job_id=job_id)
        raise


SYNC_FALLBACK_WORKERS = 2
SYNC_FALLBACK_RETRIES = 3
# 同一数据集的 fallback 串行化：避免两个任务写同一批文件与 sqlite 抢锁
_fallback_locks: dict[str, threading.Lock] = {}
_fallback_locks_guard = threading.Lock()


def _fallback_lock(dataset: str) -> threading.Lock:
    with _fallback_locks_guard:
        return _fallback_locks.setdefault(dataset, threading.Lock())


def _normalise_object_key(key: str) -> str:
    """与 SDK 的 _normalise_release_key 保持一致地去掉历史 v2/ 前缀。

    自行实现而非调用 SDK 私有方法：若前缀规则变化，落盘路径不会被
    SDK 升级悄悄改掉，且 sqlite key 与 SDK 写入的保持同一形态。
    """
    return key.strip().lstrip("/").removeprefix("v2/")


def _is_valid_parquet(path: str) -> bool:
    """校验 parquet 首尾 magic bytes。

    由于服务端 size/SHA-256 元数据不可信而被跳过，尾部 PAR1 是唯一能
    发现 CDN 中断导致的截断的信号。
    """
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"PAR1":
                return False
            if f.seek(0, os.SEEK_END) < 8:
                return False
            f.seek(-4, os.SEEK_END)
            return f.read(4) == b"PAR1"
    except OSError:
        return False


def _sync_manifest_fallback(client: Any, dataset: str, save_dir: str, job_id: str | None = None) -> dict[str, Any]:
    """用 V2 manifest 逐文件下载，跳过不可信的 SHA-256/size 校验，多线程并行。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from contextlib import closing, suppress
    from quantdb_sdk.client import SYNC_DATASET_CATEGORIES, safe_join
    import sqlite3 as _sqlite3

    category_id = SYNC_DATASET_CATEGORIES[dataset]
    # V2 manifest 包含所有文件元数据
    manifest = client.query_manifest(category_id, dataset, layout="v2")
    if not manifest:
        return {"dataset": dataset, "layout": "v2_manifest", "downloaded": [], "fallback": True}

    root = os.path.abspath(save_dir)
    with _fallback_lock(dataset), closing(
        _sqlite3.connect(os.path.join(root, "quantdb_sync.sqlite"), timeout=30.0)
    ) as state:
        return _run_manifest_fallback(
            client, dataset, category_id, manifest, root, state, safe_join,
            ThreadPoolExecutor, as_completed, suppress, job_id=job_id,
        )


def _run_manifest_fallback(
    client: Any,
    dataset: str,
    category_id: str,
    manifest: list[dict[str, Any]],
    root: str,
    state: Any,
    safe_join: Any,
    ThreadPoolExecutor: Any,
    as_completed: Any,
    suppress: Any,
    job_id: str | None = None,
) -> dict[str, Any]:
    state.execute(
        "CREATE TABLE IF NOT EXISTS objects "
        "(key TEXT PRIMARY KEY, etag TEXT, sha256 TEXT, size INTEGER, "
        "path TEXT, layout TEXT, dataset TEXT)"
    )
    cols = {row[1] for row in state.execute("PRAGMA table_info(objects)")}
    if "dataset" not in cols:
        state.execute("ALTER TABLE objects ADD COLUMN dataset TEXT")
    if "size" not in cols:
        state.execute("ALTER TABLE objects ADD COLUMN size INTEGER")

    # 筛出需要下载的文件：仅当 etag 未变且本地文件仍是有效 parquet 时跳过。
    # 不能只看"本地存在有效 parquet"，否则 single-layout（每日重写的
    # instrument_detail / trading_calendar）和被供应商回溯修正的分区永远不会刷新。
    to_download: list[dict[str, Any]] = []
    adopted = 0
    for obj in manifest:
        key = _normalise_object_key(obj["key"])
        etag = obj.get("etag")
        relative_path = obj.get("relative_path") or key
        target = safe_join(root, relative_path)
        old = state.execute(
            "SELECT etag, path FROM objects WHERE key=?", (key,)
        ).fetchone()
        if (
            old
            and old[0]
            and old[0] == etag
            and os.path.exists(old[1])
            and _is_valid_parquet(old[1])
        ):
            continue
        # 补记账：历史上经由其它途径落盘、sqlite 无记录的完好文件，
        # 登记当前 etag 而不重下。否则每次同步都要全量重拉（数千文件），
        # 且后续 etag 变化仍能被正常检出。
        if not old and os.path.exists(target) and _is_valid_parquet(target):
            state.execute(
                "INSERT OR REPLACE INTO objects(key,etag,sha256,size,path,layout,dataset) "
                "VALUES(?,?,?,?,?,?,?)",
                (key, etag, "", os.path.getsize(target), target, "v2_manifest", dataset),
            )
            adopted += 1
            continue
        to_download.append(obj)
    if adopted:
        state.commit()
        logger.info("quantdb sync %s: adopted %d existing valid files into sync state", dataset, adopted)

    logger.info("quantdb sync %s: manifest fallback — %d/%d files to download", dataset, len(to_download), len(manifest))

    def _download_one(obj: dict[str, Any]) -> tuple[str, bool]:
        # 请求用服务端原始 key；落盘路径与 sqlite 记账用归一化 key
        raw_key = obj["key"]
        key = _normalise_object_key(raw_key)
        relative_path = obj.get("relative_path") or key
        target = safe_join(root, relative_path)
        expected_size = obj.get("size")
        # 唯一临时名：同一 target 若被并发任务命中，不会互相覆写半成品
        tmp = f"{target}.{os.getpid()}.{threading.get_ident()}.part"
        for attempt in range(1, SYNC_FALLBACK_RETRIES + 1):
            try:
                resp = client._download_stream({
                    "category_id": category_id,
                    "sub_category": dataset,
                    "layout": "v2",
                    "object_key": raw_key,
                })
                try:
                    if resp.status_code != 200:
                        logger.warning(
                            "quantdb sync %s: download %s returned %s",
                            dataset, key, resp.status_code,
                        )
                    else:
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        with open(tmp, "wb") as fh:
                            for chunk in resp.iter_content(1024 * 1024):
                                if chunk:
                                    fh.write(chunk)
                        # 服务端 size/SHA-256 不可信，只校验 parquet 首尾 magic
                        if _is_valid_parquet(tmp):
                            os.replace(tmp, target)
                            return key, True
                        logger.warning(
                            "quantdb sync %s: invalid/truncated parquet %s (expected %s, got %s)",
                            dataset, key, expected_size, os.path.getsize(tmp),
                        )
                finally:
                    resp.close()
            except Exception as exc:  # noqa: BLE001
                if attempt >= SYNC_FALLBACK_RETRIES:
                    logger.warning(
                        "quantdb sync %s: download %s failed after %d attempts: %s",
                        dataset, key, attempt, exc,
                    )
            # 所有失败路径共用：清理半成品 + 退避后重试
            if os.path.exists(tmp):
                os.remove(tmp)
            if attempt < SYNC_FALLBACK_RETRIES:
                time.sleep(1.0 * attempt)
        return key, False

    downloaded: list[str] = []
    try:
        with ThreadPoolExecutor(max_workers=SYNC_FALLBACK_WORKERS) as pool:
            futures = {pool.submit(_download_one, obj): obj for obj in to_download}
            for future in as_completed(futures):
                # 协作式取消：每完成一个文件检查一次
                if job_id:
                    with _jobs_lock:
                        if _jobs.get(job_id, {}).get("cancel_requested"):
                            pool.shutdown(wait=False, cancel_futures=True)
                            state.commit()
                            logger.info("quantdb sync %s: cancelled during download (%d/%d done)", dataset, len(downloaded), len(to_download))
                            return {
                                "dataset": dataset,
                                "layout": "v2_manifest",
                                "downloaded": downloaded,
                                "fallback": True,
                                "cancelled": True,
                            }
                key, ok = future.result()
                if ok:
                    obj = futures[future]
                    relative_path = obj.get("relative_path") or key
                    target = safe_join(root, relative_path)
                    written_size = os.path.getsize(target) if os.path.exists(target) else 0
                    state.execute(
                        "INSERT OR REPLACE INTO objects(key,etag,sha256,size,path,layout,dataset) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (key, obj.get("etag"), "", written_size, target, "v2_manifest", dataset),
                    )
                    downloaded.append(key)
        state.commit()
        return {
            "dataset": dataset,
            "layout": "v2_manifest",
            "downloaded": downloaded,
            "fallback": True,
        }
    except Exception:
        with suppress(Exception):
            state.rollback()
        raise


def _map_dataset_results(
    datasets: list[str],
    sync_result: dict[str, Any],
    cancelled: bool,
) -> list[dict[str, Any]]:
    """把 run_daily_sync 的结果映射成管理台任务的数据集级结果。

    优先级：额外数据源结果 > 用户取消 > 云端清单未收录 > 下载错误 > 有下载 > 已最新。
    """
    sources_info = sync_result.get("sources") or {}
    parquet_info = sync_result.get("parquet") or {}
    synced_count = parquet_info.get("synced", 0)
    errors = parquet_info.get("errors", [])
    uncovered = set(sync_result.get("uncovered_datasets") or [])

    results: list[dict[str, Any]] = []
    for name in datasets:
        src = sources_info.get(name)
        if src is not None:
            if src.get("status") == "error":
                results.append({"dataset": name, "status": "failed", "downloaded": 0,
                                "error": str(src.get("error", "unknown"))})
            elif src.get("synced", 0) > 0 or src.get("status") in ("ok", "completed"):
                results.append({"dataset": name, "status": "synced", "downloaded": src.get("synced", 1)})
            else:
                results.append({"dataset": name, "status": "up_to_date", "downloaded": 0})
        elif cancelled:
            results.append({"dataset": name, "status": "skipped", "downloaded": 0,
                            "reason": "用户取消"})
        elif name in uncovered:
            results.append({"dataset": name, "status": "skipped", "downloaded": 0,
                            "reason": UNSUPPORTED_SYNC_REASON})
        elif any(name in str(e) for e in errors):
            results.append({"dataset": name, "status": "failed", "downloaded": 0,
                            "error": next((e for e in errors if name in str(e)), "unknown")})
        elif synced_count > 0:
            results.append({"dataset": name, "status": "synced", "downloaded": 1})
        else:
            results.append({"dataset": name, "status": "up_to_date", "downloaded": 0})
    return results


def _run_sync_job(job_id: str, req: SyncDatasetsRequest) -> None:
    # 取消检查辅助
    def _cancelled() -> bool:
        with _jobs_lock:
            return bool(_jobs.get(job_id, {}).get("cancel_requested"))

    # 进度回调：把数据集级 / 文件级进度实时写回 job 记录
    # 注意：current 保持字符串（前端直接渲染），结构化数据放 current_detail
    def _on_progress(event: str, **kw: Any) -> None:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job is None:
                return
            ds = kw.get("dataset")
            if event == "dataset_start":
                job["current"] = f"{ds} 开始同步"
                job["current_detail"] = {
                    "dataset": ds,
                    "done": 0,
                    "total": kw.get("total"),
                    "phase": "dataset_start",
                }
            elif event == "file":
                job["current"] = f"{ds} 下载 {kw.get('done')}/{kw.get('total')}"
                job["current_detail"] = {
                    "dataset": ds,
                    "done": kw.get("done"),
                    "total": kw.get("total"),
                    "phase": "downloading",
                }
            elif event == "dataset_done":
                job["done"] = job.get("done", 0) + 1
                job["current"] = f"{ds} 完成 (同步 {kw.get('synced', 0)})"
                job["current_detail"] = {
                    "dataset": ds,
                    "done": kw.get("synced", 0),
                    "total": kw.get("total"),
                    "phase": "dataset_done",
                }

    # Phase 1: parquet 同步（使用 quantdb_daily_sync 的统一逻辑）
    _job_update(job_id, stage="sync_parquet")
    try:
        # import 放在 try 内：模块级导入失败（缺依赖/语法错误）会让线程直接退出，
        # 任务永远停在 running，前端据此禁用同步按钮（点击无反应、无报错）。
        from backend.scripts.quantdb_daily_sync import run_daily_sync

        sync_result = run_daily_sync(
            datasets=req.datasets,
            skip_pg=True,       # PG 单独处理
            skip_qlib=True,      # Qlib 单独处理
            skip_snapshot=True,  # snapshot 单独处理
            progress_cb=_on_progress,
            should_cancel=_cancelled,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb sync job %s: parquet sync failed: %s", job_id, exc, exc_info=True)
        _job_update(job_id, status="failed", error=str(exc), finished_at=_now_iso())
        return

    # 将 parquet 同步结果映射到 job results
    cancelled = _cancelled()
    results = _map_dataset_results(req.datasets, sync_result, cancelled)

    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            job["results"] = results
            # 进度口径：已终态的数据集。用户取消跳过的不计入（否则取消也显示 100%）；
            # 云端清单未收录而跳过的计入（否则进度条永远差几个到不了头）。
            counted = ("synced", "up_to_date") if cancelled else ("synced", "up_to_date", "skipped")
            job["done"] = sum(1 for r in results if r.get("status") in counted)

    if cancelled:
        _job_update(job_id, status="cancelled", current=None, finished_at=_now_iso())
        return

    # Phase 2: PG 填充（滚动刷新最近 N 天 + 名称/行业/缺口列富化）
    if req.with_pg:
        _job_update(job_id, stage="pg_fill")
        try:
            from backend.scripts.quantdb_daily_sync import (
                QUANTDB_EPOCH,
                fill_pg_from_parquet,
            )

            if req.pg_full:
                _job_update(
                    job_id, pg_fill=fill_pg_from_parquet(start_date=QUANTDB_EPOCH)
                )
            else:
                from backend.scripts.stock_daily_latest_refresh import (
                    refresh_stock_daily_latest,
                )

                _job_update(
                    job_id,
                    pg_fill=refresh_stock_daily_latest(days=30, force=True),
                )
        except Exception as exc:  # noqa: BLE001
            logger.error("quantdb sync job %s: pg fill failed: %s", job_id, exc, exc_info=True)
            _job_update(job_id, pg_fill={"status": "error", "reason": str(exc)})

    if _cancelled():
        _job_update(job_id, status="cancelled", finished_at=_now_iso())
        return

    # Phase 3: Qlib 缓存
    if req.with_qlib:
        _job_update(job_id, stage="qlib_cache")
        try:
            from backend.scripts.quantdb_daily_sync import update_qlib_cache
            _job_update(job_id, qlib_cache=update_qlib_cache())
        except Exception as exc:  # noqa: BLE001
            logger.error("quantdb sync job %s: qlib cache failed: %s", job_id, exc, exc_info=True)
            _job_update(job_id, qlib_cache={"status": "error", "reason": str(exc)})

    _job_update(job_id, status="completed", stage="done", finished_at=_now_iso())


@router.post("/sync-datasets")
async def sync_datasets(
    payload: SyncDatasetsRequest,
    current_user: dict = Depends(require_admin),
):
    """按数据集触发增量同步（后台线程执行，返回 job_id 供轮询）。"""
    for name in payload.datasets:
        _spec(name)

    # C2 预算闸：manifest 预估（零下载流量）vs 账户剩余/日预算；不足则 422。
    budget: dict[str, Any] | None = None
    try:
        from backend.services.engine.data_platform.quantdb_budget import evaluate_budget

        diff_resp = await get_remote_diff(
            datasets=",".join(payload.datasets), current_user=current_user
        )
        new_bytes = int(
            (((diff_resp.get("data") or {}).get("summary") or {}).get("new_bytes")) or 0
        )
        remaining_gb: float | None = None
        try:
            from backend.services.engine.data_platform.adapters.quantdb_adapter import (
                _get_client,
            )

            usage = await asyncio.to_thread(lambda: _get_client().get_usage())
            raw_remaining = usage.get("remaining_gb")
            remaining_gb = (
                float(raw_remaining) if raw_remaining is not None else None
            )
        except Exception:  # noqa: BLE001 - 配额查询失败不阻断（只按日预算判）
            remaining_gb = None
        budget = evaluate_budget(
            new_bytes=new_bytes,
            remaining_gb=remaining_gb,
            budget_gb=float(os.getenv("QUANTDB_DAILY_BUDGET_GB", "0") or 0),
            force=payload.force_budget,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 预检失败不阻断同步
        logger.warning("budget preflight failed, skip gate: %s", exc)
        budget = {"ok": True, "error": str(exc)}

    if budget and not budget.get("ok"):
        raise HTTPException(
            status_code=422,
            detail={
                "message": "下载预算不足，本次同步未启动",
                "budget": budget,
                "hint": "确认要下载请带 force_budget=true，或提高 QUANTDB_DAILY_BUDGET_GB/账户配额",
            },
        )

    job_id = f"qdb-{next(_job_counter)}"
    job = {
        "job_id": job_id,
        "status": "running",
        "stage": "sync_parquet",
        "datasets": list(payload.datasets),
        "total": len(payload.datasets),
        "done": 0,
        "current": None,
        "current_detail": None,
        "results": [],
        "with_pg": payload.with_pg,
        "with_qlib": payload.with_qlib,
        "cancel_requested": False,
        "started_at": _now_iso(),
        "started_by": current_user.get("username") or current_user.get("user_id"),
        "budget": budget,
    }
    with _jobs_lock:
        _jobs[job_id] = job
        for stale in sorted(_jobs)[:-MAX_JOB_HISTORY]:
            if _jobs[stale]["status"] != "running":
                _jobs.pop(stale, None)

    threading.Thread(target=_run_sync_job, args=(job_id, payload), daemon=True).start()
    return {"success": True, "data": {"job": job}}


@router.get("/sync-jobs")
async def list_sync_jobs(current_user: dict = Depends(require_admin)):
    """列出同步任务（最近优先，含 Redis 中的 Celery 定时任务）。"""
    with _jobs_lock:
        jobs = [dict(j) for j in _jobs.values()]
    try:
        from backend.shared.quantdb_sync_jobs import list_jobs as _redis_list_jobs
        jobs.extend(_redis_list_jobs())
    except Exception:
        pass
    jobs.sort(key=lambda j: j.get("started_at", ""), reverse=True)
    return {"success": True, "data": {"jobs": jobs, "timestamp": _now_iso()}}


@router.get("/sync-jobs/{job_id}")
async def get_sync_job(job_id: str, current_user: dict = Depends(require_admin)):
    """查询单个同步任务进度（含 Redis 中的 Celery 定时任务）。"""
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None:
        try:
            from backend.shared.quantdb_sync_jobs import get_job as _redis_get_job
            job = _redis_get_job(job_id)
        except Exception:
            job = None
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    return {"success": True, "data": {"job": dict(job)}}


@router.post("/sync-jobs/{job_id}/cancel")
async def cancel_sync_job(job_id: str, current_user: dict = Depends(require_admin)):
    """取消正在运行的同步任务（协作式，当前数据集完成后停止）。"""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
        if job["status"] != "running":
            raise HTTPException(status_code=400, detail=f"任务状态为 {job['status']}，无法取消")
        job["cancel_requested"] = True
    return {
        "success": True,
        "data": {
            "job_id": job_id,
            "status": "cancelling",
            "message": "取消信号已发送，当前数据集完成后将停止",
        },
    }


# ---------------------------------------------------------------------------
# 本地扫描（离线数据 → SQLite 同步状态库）
# ---------------------------------------------------------------------------
class LocalScanRequest(BaseModel):
    root: str | None = Field(None, description="扫描根目录，默认当前 QuantDB 数据目录")
    datasets: list[str] | None = Field(None, description="数据集名列表，留空扫描全部")
    force: bool = Field(False, description="忽略已有登记，强制重算哈希")


# 独立于 _jobs：sync-jobs 列表被目录/预览组件轮询并取 jobs[0] 当最新同步任务，
# 混入扫描任务会被误渲染。
_scan_jobs: dict[str, dict[str, Any]] = {}
MAX_SCAN_JOB_HISTORY = 10


@router.get("/local-scan/preflight")
async def local_scan_preflight(
    root: str | None = Query(None, description="扫描根目录，留空用当前数据目录"),
    current_user: dict = Depends(require_admin),
):
    """本地扫描预检：数据目录、各数据集文件统计与状态库现状（不做哈希）。"""
    from backend.scripts.quantdb_daily_sync import _state_path
    from backend.scripts.quantdb_local_scan import _default_root, iter_dataset_files

    try:
        # 默认 root 与扫描/同步同源（QM_QUANTDB_DATA_DIR 环境变量语义）。
        # 不用 hub 的 _data_dir()：数据目录不存在时 hub 会兜底到项目目录，
        # 与 sync 实际读写的目录分叉，扫描的登记会落错状态库。
        root_path = (
            Path(os.path.abspath(os.path.expanduser(root)))
            if root
            else Path(os.path.abspath(_default_root()))
        )
        exists = root_path.is_dir()
        items = []
        for spec in DATASETS:
            files = iter_dataset_files(root_path, spec.rel_dir, spec.layout) if exists else []
            size = sum((f.stat().st_size for f in files if f.exists()), 0)
            items.append({
                "dataset": spec.dataset,
                "name": spec.name,
                "group": spec.group,
                "layout": spec.layout,
                "rel_dir": spec.rel_dir,
                "files": len(files),
                "bytes": size,
            })

        qm_db = _state_path(root_path)
        sdk_db = root_path / "quantdb_sync.sqlite"
        warnings: list[str] = []
        same_root = os.path.normcase(str(root_path)) == os.path.normcase(
            str(Path(os.path.abspath(_default_root())))
        )
        if not same_root:
            warnings.append(
                "扫描目录与当前数据目录不一致：请把数据移动/链接到数据目录，"
                "或将 QM_QUANTDB_DATA_DIR 指向扫描目录后重启，否则业务读不到这些数据。"
            )

        return {
            "success": True,
            "data": {
                "root": str(root_path),
                "exists": exists,
                "same_root": same_root,
                "datasets": items,
                "total_files": sum(it["files"] for it in items),
                "total_bytes": sum(it["bytes"] for it in items),
                "state": {
                    "quantmind_path": str(qm_db),
                    "quantmind_objects": _count_state_objects(qm_db),
                    "sdk_path": str(sdk_db),
                    "sdk_objects": _count_state_objects(sdk_db),
                },
                "warnings": warnings,
                "timestamp": _now_iso(),
            },
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb local-scan preflight failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}") from exc


def _count_state_objects(db_path: Path) -> int:
    """统计状态库 objects 行数；库不存在或损坏返回 0。"""
    import sqlite3

    if not db_path.exists():
        return 0
    try:
        conn = sqlite3.connect(str(db_path), timeout=10)
    except sqlite3.Error:
        return 0
    try:
        return int(conn.execute("SELECT COUNT(*) FROM objects").fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def _run_local_scan_job(job_id: str, root: str | None, datasets: list[str] | None, force: bool) -> None:
    from backend.scripts.quantdb_local_scan import scan_local_data

    def _cancelled() -> bool:
        with _jobs_lock:
            return bool(_scan_jobs.get(job_id, {}).get("cancel_requested"))

    # 进度回调：数据集级进度实时写回 job 记录
    def _on_progress(event: str, **kw: Any) -> None:
        with _jobs_lock:
            job = _scan_jobs.get(job_id)
            if job is None:
                return
            ds = kw.get("dataset")
            if event == "dataset_start":
                job["total"] = kw.get("total") or job.get("total") or 0
                job["current"] = f"{ds} 扫描中（{kw.get('files', 0)} 个文件）"
                job["current_detail"] = {"dataset": ds, "phase": "dataset_start", "files": kw.get("files")}
            elif event == "file":
                job["current_detail"] = {
                    "dataset": ds, "phase": "hashing",
                    "done": kw.get("done"), "total": kw.get("total"),
                }
            elif event == "dataset_done":
                job["done"] = job.get("done", 0) + 1
                job["current"] = f"{ds} 完成（登记 {kw.get('registered', 0)}）"

    started_at = _now_iso()
    try:
        summary = scan_local_data(
            root=root,
            datasets=datasets,
            force=force,
            progress_cb=_on_progress,
            should_cancel=_cancelled,
        )
        status = "cancelled" if summary.get("cancelled") else "completed"
        with _jobs_lock:
            job = _scan_jobs.get(job_id)
            if job is not None:
                job.update(status=status, summary=summary, finished_at=_now_iso(), current=None)
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb local-scan job %s failed: %s", job_id, exc, exc_info=True)
        with _jobs_lock:
            job = _scan_jobs.get(job_id)
            if job is not None:
                job.update(status="failed", error=str(exc), finished_at=_now_iso())
        return
    logger.info("quantdb local-scan job %s %s (started %s)", job_id, status, started_at)


@router.post("/local-scan")
async def start_local_scan(payload: LocalScanRequest, current_user: dict = Depends(require_admin)):
    """启动本地扫描（后台线程执行，返回 job_id 供轮询）。"""
    if payload.datasets:
        for name in payload.datasets:
            _spec(name)

    job_id = f"qdb-scan-{next(_job_counter)}"
    job = {
        "job_id": job_id,
        "kind": "local_scan",
        "status": "running",
        "stage": "scan",
        "root": payload.root,
        "datasets": payload.datasets,
        "force": payload.force,
        "total": 0,  # dataset_start 进度回填实际数据集数
        "done": 0,
        "current": None,
        "current_detail": None,
        "summary": None,
        "error": None,
        "cancel_requested": False,
        "started_at": _now_iso(),
        "started_by": current_user.get("username") or current_user.get("user_id"),
    }
    with _jobs_lock:
        _scan_jobs[job_id] = job
        for stale in sorted(_scan_jobs)[:-MAX_SCAN_JOB_HISTORY]:
            if _scan_jobs[stale]["status"] != "running":
                _scan_jobs.pop(stale, None)

    threading.Thread(
        target=_run_local_scan_job,
        args=(job_id, payload.root, payload.datasets, payload.force),
        daemon=True,
    ).start()
    return {"success": True, "data": {"job": job}}


@router.get("/local-scan/jobs")
async def list_local_scan_jobs(current_user: dict = Depends(require_admin)):
    """本地扫描任务列表（最新在前）。"""
    with _jobs_lock:
        jobs = [_scan_jobs[k] for k in sorted(_scan_jobs, reverse=True)]
    return {"success": True, "data": {"jobs": jobs, "timestamp": _now_iso()}}


@router.get("/local-scan/jobs/{job_id}")
async def get_local_scan_job(job_id: str, current_user: dict = Depends(require_admin)):
    """单个本地扫描任务进度。"""
    with _jobs_lock:
        job = _scan_jobs.get(job_id)
        snapshot = dict(job) if job is not None else None
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    return {"success": True, "data": {"job": snapshot}}


@router.post("/local-scan/jobs/{job_id}/cancel")
async def cancel_local_scan_job(job_id: str, current_user: dict = Depends(require_admin)):
    """取消本地扫描任务（协作式，当前数据集完成后停止）。"""
    with _jobs_lock:
        job = _scan_jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
        if job["status"] != "running":
            raise HTTPException(status_code=400, detail=f"任务状态为 {job['status']}，无法取消")
        job["cancel_requested"] = True
    return {
        "success": True,
        "data": {
            "job_id": job_id,
            "status": "cancelling",
            "message": "取消信号已发送，当前数据集完成后将停止",
        },
    }


# ---------------------------------------------------------------------------
# 初始化数据（魔搭 ModelScope → 覆盖本地 QuantDB 数据目录）
# ---------------------------------------------------------------------------
class ModelScopeInitRequest(BaseModel):
    datasets: list[str] | None = Field(None, description="数据集名列表，留空=仓库内全部")


# 独立于 _jobs / _scan_jobs：目录组件轮询 sync-jobs 并取 jobs[0]，
# 混入初始化任务会被误渲染。
_ms_init_jobs: dict[str, dict[str, Any]] = {}
MAX_MS_INIT_JOB_HISTORY = 5


@router.get("/modelscope/preflight")
async def modelscope_preflight(
    datasets: str | None = Query(None, description="数据集名（逗号分隔），留空=全部"),
    current_user: dict = Depends(require_admin),
):
    """初始化数据预检：魔搭远端各数据集文件数/字节、目标目录与磁盘余量。"""
    from backend.services.engine.data_platform.modelscope_dataset_sync import (
        preflight_modelscope,
    )

    ds = [s for s in datasets.split(",") if s] if datasets else None
    if ds:
        for name in ds:
            _spec(name)

    try:
        payload = await asyncio.to_thread(preflight_modelscope, ds)
        return {"success": True, "data": payload}
    except Exception as exc:  # noqa: BLE001
        logger.error("modelscope preflight failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}") from exc


def _reset_quantdb_runtime_caches() -> None:
    """初始化数据覆盖本地目录后，重置 api 进程内的 QuantDB 单例与个股终端缓存。

    数据目录为空时创建的 hub 单例会 fallback 并永久缓存错误路径，
    不重置则个股终端在重启容器前一直读不到新初始化的数据。
    """
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        QuantDBDataHub.reset_instance()
    except Exception:  # noqa: BLE001 - 重置失败不影响任务状态
        logger.warning("重置 QuantDBDataHub 单例失败（忽略）", exc_info=True)
    try:
        from backend.services.api.routers import stock_terminal

        stock_terminal.reset_terminal_caches()
    except Exception:  # noqa: BLE001
        logger.warning("清空个股终端缓存失败（忽略）", exc_info=True)


def _run_modelscope_init_job(job_id: str, payload: ModelScopeInitRequest) -> None:
    from backend.services.engine.data_platform.modelscope_dataset_sync import (
        init_from_modelscope,
    )

    def _cancelled() -> bool:
        with _jobs_lock:
            return bool(_ms_init_jobs.get(job_id, {}).get("cancel_requested"))

    def _on_progress(event: str, **kw: Any) -> None:
        with _jobs_lock:
            job = _ms_init_jobs.get(job_id)
            if job is None:
                return
            if event == "phase":
                job["stage"] = kw.get("phase") or job["stage"]
                job["current"] = kw.get("message")
            elif event == "enumerate":
                job["current"] = f"枚举远端清单 {kw.get('done')}/{kw.get('total')}"
            elif event == "enumerate_done":
                job["total"] = kw.get("datasets") or 0
                job["files_total"] = kw.get("files") or 0
                job["bytes_total"] = kw.get("bytes") or 0
                job["current"] = f"远端 {kw.get('files')} 个文件，开始下载"
            elif event == "dataset_start":
                job["stage"] = "download"
                job["current"] = (
                    f"{kw.get('dataset')} 下载（待下 {kw.get('pending')}/{kw.get('files')}，"
                    f"跳过 {kw.get('skipped', 0)}）"
                )
                job["current_detail"] = {
                    "dataset": kw.get("dataset"),
                    "phase": "dataset_start",
                    "files": kw.get("files"),
                    "pending": kw.get("pending"),
                    "skipped": kw.get("skipped"),
                }
            elif event == "file":
                job["bytes_done"] = (
                    kw.get("processed") or kw.get("downloaded") or job.get("bytes_done") or 0
                )
                job["current_detail"] = {
                    "dataset": kw.get("dataset"),
                    "phase": "downloading",
                    "done": kw.get("done"),
                    "total": kw.get("total"),
                }
            elif event == "dataset_done":
                job["done"] = job.get("done", 0) + 1
                job["skipped"] = job.get("skipped", 0) + (kw.get("skipped") or 0)
                job["current"] = (
                    f"{kw.get('dataset')} 完成（下载 {kw.get('downloaded')}，"
                    f"跳过 {kw.get('skipped', 0)}，失败 {kw.get('errors')}）"
                )

    started_at = _now_iso()
    try:
        summary = init_from_modelscope(
            payload.datasets,
            progress_cb=_on_progress,
            should_cancel=_cancelled,
        )
        status = "cancelled" if summary.get("cancelled") else "completed"
        with _jobs_lock:
            job = _ms_init_jobs.get(job_id)
            if job is not None:
                job.update(
                    status=status,
                    summary=summary,
                    bytes_done=job.get("bytes_total") or job.get("bytes_done"),
                    finished_at=_now_iso(),
                    current=None,
                )
    except Exception as exc:  # noqa: BLE001
        logger.error("modelscope init job %s failed: %s", job_id, exc, exc_info=True)
        with _jobs_lock:
            job = _ms_init_jobs.get(job_id)
            if job is not None:
                job.update(status="failed", error=str(exc), finished_at=_now_iso())
        return
    finally:
        # 成功/取消/中途失败都可能已写入文件，统一重置进程内缓存，
        # 使 hub 单例与个股终端重新解析数据目录。
        _reset_quantdb_runtime_caches()
    logger.info("modelscope init job %s %s (started %s)", job_id, status, started_at)


@router.post("/modelscope/init")
async def start_modelscope_init(
    payload: ModelScopeInitRequest, current_user: dict = Depends(require_admin)
):
    """启动「初始化数据」：从魔搭全量拉取并覆盖本地 QuantDB 数据目录（后台线程）。"""
    if payload.datasets:
        for name in payload.datasets:
            _spec(name)

    job_id = f"qdb-ms-{next(_job_counter)}"
    job = {
        "job_id": job_id,
        "kind": "modelscope_init",
        "status": "running",
        "stage": "enumerate",
        "datasets": payload.datasets,
        "total": 0,  # 数据集数，enumerate_done 回填
        "done": 0,
        "skipped": 0,
        "files_total": 0,
        "bytes_total": 0,
        "bytes_done": 0,
        "current": "准备开始",
        "current_detail": None,
        "summary": None,
        "error": None,
        "cancel_requested": False,
        "started_at": _now_iso(),
        "started_by": current_user.get("username") or current_user.get("user_id"),
    }
    with _jobs_lock:
        _ms_init_jobs[job_id] = job
        for stale in sorted(_ms_init_jobs)[:-MAX_MS_INIT_JOB_HISTORY]:
            if _ms_init_jobs[stale]["status"] != "running":
                _ms_init_jobs.pop(stale, None)

    threading.Thread(
        target=_run_modelscope_init_job,
        args=(job_id, payload),
        daemon=True,
    ).start()
    return {"success": True, "data": {"job": job}}


@router.get("/modelscope/jobs")
async def list_modelscope_init_jobs(current_user: dict = Depends(require_admin)):
    """初始化数据任务列表（最新在前）。"""
    with _jobs_lock:
        jobs = [_ms_init_jobs[k] for k in sorted(_ms_init_jobs, reverse=True)]
    return {"success": True, "data": {"jobs": jobs, "timestamp": _now_iso()}}


@router.get("/modelscope/jobs/{job_id}")
async def get_modelscope_init_job(job_id: str, current_user: dict = Depends(require_admin)):
    """单个初始化数据任务进度。"""
    with _jobs_lock:
        job = _ms_init_jobs.get(job_id)
        snapshot = dict(job) if job is not None else None
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    return {"success": True, "data": {"job": snapshot}}


@router.post("/modelscope/jobs/{job_id}/cancel")
async def cancel_modelscope_init_job(job_id: str, current_user: dict = Depends(require_admin)):
    """取消初始化数据任务（协作式，当前批次完成后停止）。"""
    with _jobs_lock:
        job = _ms_init_jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
        if job["status"] != "running":
            raise HTTPException(status_code=400, detail=f"任务状态为 {job['status']}，无法取消")
        job["cancel_requested"] = True
    return {
        "success": True,
        "data": {
            "job_id": job_id,
            "status": "cancelling",
            "message": "取消信号已发送，当前批次完成后将停止",
        },
    }


# ---------------------------------------------------------------------------
# 远端 vs 本地差异比对
# ---------------------------------------------------------------------------
@router.get("/diff")
async def get_remote_diff(
    datasets: str | None = Query(None, description="逗号分隔的数据集名，留空查全部"),
    current_user: dict = Depends(require_admin),
):
    """比较远端 QuantDB 数据与本地状态，返回哪些数据集有更新。

    使用 manifest 比对而非 query_meta()：manifest 是实时数据，且能检测
    单文件数据集（如 trading_calendar）的 ETag 变化，query_meta 仅反映
    日期范围差异。
    """
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import _get_client
        client = _get_client()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"QuantDB SDK 不可用: {exc}") from None

    filter_names = [s.strip() for s in datasets.split(",") if s.strip()] if datasets else None
    specs = [s for s in DATASETS if not filter_names or s.dataset in filter_names]

    root = _data_dir()

    items: list[dict[str, Any]] = []
    summary = {
        "total_datasets": len(specs),
        "up_to_date": 0,
        "updates_available": 0,
        "not_synced": 0,
        "unknown": 0,
        "new_bytes": 0,  # 预估本次需要下载的字节（manifest size 汇总，不消耗流量）
    }

    for spec in specs:
        local_stats = _dataset_stats(spec, root)
        local_synced = local_stats.get("synced", False)
        local_end = local_stats.get("end_date")
        local_files = local_stats.get("files", 0)

        item: dict[str, dict[str, Any] | Any] = {
            "dataset": spec.dataset,
            "name": spec.name,
            "category_id": spec.category_id,
            "layout": spec.layout,
            "local": {
                "synced": local_synced,
                "files": local_files,
                "size_mb": local_stats.get("size_mb", 0),
                "end_date": local_end,
                "partitions": local_stats.get("partitions"),
            },
            "remote": None,
            "status": "unknown",
            "new_files": 0,
            "new_bytes": 0,
        }

        # 通过 manifest 比对远端 vs 本地
        try:
            manifest = client.query_manifest(category_id=spec.category_id, sub_category=spec.dataset)
        except Exception:
            manifest = None

        if manifest:
            remote_end = None
            remote_files_count = len(manifest)
            etag_changed = 0
            remote_bytes = 0
            new_bytes = 0

            # 从 manifest 提取远端最新日期和 ETag 变化数
            for obj in manifest:
                key = obj.get("key", "")
                trade_date = obj.get("trade_date")
                if trade_date and (remote_end is None or str(trade_date) > str(remote_end)):
                    remote_end = str(trade_date)

                # 比对 ETag：检查本地状态库
                rel_path = obj.get("relative_path") or key
                target = root / spec.rel_dir
                remote_size = obj.get("size")
                try:
                    remote_size_int = int(remote_size or 0)
                except (TypeError, ValueError):
                    remote_size_int = 0
                remote_bytes += remote_size_int

                # partition 布局：文件存在 + 大小一致才算通过（内容被污染但存在
                # 的文件通过大小差异暴露，如 daily_backward 复权因子错误）
                if spec.layout == "partition" and trade_date:
                    dt_dir = target / f"dt={trade_date.replace('-', '')}"
                    pq = next(dt_dir.glob("*.parquet"), None) if dt_dir.exists() else None
                    if pq is None:
                        etag_changed += 1
                        new_bytes += remote_size_int
                    elif remote_size and abs(pq.stat().st_size - remote_size_int) > 64:
                        etag_changed += 1
                        new_bytes += remote_size_int
                elif spec.layout in ("single", "symbol"):
                    # 单文件/标的文件：检查本地文件是否存在且 ETag 未变
                    local_path = root / rel_path
                    if not local_path.exists():
                        etag_changed += 1
                        new_bytes += remote_size_int

            item["remote"] = {
                "end_date": remote_end,
                "files": remote_files_count,
                "bytes": remote_bytes,
            }
            item["new_bytes"] = remote_bytes if not local_synced else new_bytes

            if not local_synced:
                item["status"] = "not_synced"
                summary["not_synced"] += 1
            elif etag_changed > 0:
                item["status"] = "updates_available"
                item["new_files"] = etag_changed
                summary["updates_available"] += 1
            elif remote_end and local_end and str(remote_end) > str(local_end):
                item["status"] = "updates_available"
                summary["updates_available"] += 1
            else:
                item["status"] = "up_to_date"
                summary["up_to_date"] += 1
        elif not local_synced:
            item["status"] = "not_synced"
            summary["not_synced"] += 1
        else:
            item["status"] = "unknown"
            summary["unknown"] += 1

        summary["new_bytes"] += int(item.get("new_bytes") or 0)
        items.append(item)

    return {
        "success": True,
        "data": {
            "datasets": items,
            "summary": summary,
            "timestamp": _now_iso(),
        },
    }


# ---------------------------------------------------------------------------
# 同步看板（移动端「数据同步」）：云端 vs 本地，按数据集一行，可勾选更新
# ---------------------------------------------------------------------------
_SYNC_BOARD_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SYNC_BOARD_TTL = 300.0

#: 股票字段查询可选的本地分区数据集（按展示顺序；只取最新分区那一行）
_STOCK_FIELD_DATASETS: tuple[tuple[str, str], ...] = (
    ("daily_forward", "行情（前复权）"),
    ("valuation", "估值"),
    ("technical_indicators", "技术指标"),
    ("features_daily", "ML 特征"),
)
_STOCK_FIELDS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_STOCK_FIELDS_TTL = 120.0


def _remote_meta_map() -> dict[str, dict[str, Any]]:
    """云端各数据集元信息（一次 query_meta，不消耗下载流量）；失败返回空表。

    ``query_meta`` 的列口径：``dataset`` 是云端大类（kline/ml/...），
    **``dimension`` 才是数据集名**（daily_forward/valuation/...）。
    只有按日分区的数据集会出现在这里；单文件/按标的数据集没有日期维度。
    """
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import _get_client

        df = _get_client().query_meta()
    except Exception as exc:  # noqa: BLE001
        logger.warning("quantdb query_meta failed: %s", exc)
        return {}
    if df is None or len(df) == 0:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in df.to_dict("records"):
        name = str(row.get("dimension") or "").strip()
        if not name:
            continue
        out[name] = {
            "category": str(row.get("dataset") or ""),
            "min_date": str(row.get("min_date") or "")[:10],
            "max_date": str(row.get("max_date") or "")[:10],
            "file_count": int(row.get("file_count") or 0),
            "file_size": int(row.get("file_size") or 0),
            "updated_at": str(row.get("updated_at") or ""),
        }
    return out


def _classify_sync(spec: DatasetSpec, item: dict[str, Any], remote: dict[str, Any] | None) -> dict[str, Any]:
    """单个数据集的「云端 vs 本地」状态。

    - not_synced：本地没落盘
    - no_meta：云端没有日期元信息（单文件/按标的数据集，或云端未收录）
    - updates_available：分区数据集云端最新日 > 本地最新日；非分区数据集云端文件数更多
    - up_to_date：其余
    """
    local_end = str(item.get("end_date") or "")  # YYYYMMDD
    if not item.get("synced"):
        return {"status": "not_synced", "new_days": None, "new_files": None}
    if not remote:
        return {"status": "no_meta", "new_days": None, "new_files": None}
    if spec.layout == "partition":
        remote_end = str(remote.get("max_date") or "").replace("-", "")
        if remote_end and (not local_end or remote_end > local_end):
            gap = None
            if local_end:
                try:
                    gap = (
                        datetime.strptime(remote_end, "%Y%m%d") - datetime.strptime(local_end, "%Y%m%d")
                    ).days
                except ValueError:
                    gap = None
            return {"status": "updates_available", "new_days": gap, "new_files": None}
        return {"status": "up_to_date", "new_days": None, "new_files": None}
    remote_files = int(remote.get("file_count") or 0)
    if remote_files > int(item.get("files") or 0):
        return {
            "status": "updates_available",
            "new_days": None,
            "new_files": remote_files - int(item.get("files") or 0),
        }
    return {"status": "up_to_date", "new_days": None, "new_files": None}


def _build_sync_board(root: Path) -> dict[str, Any]:
    """同步看板载荷（全量磁盘扫盘 + 一次云端元信息）。调用方须放线程池。"""
    catalog = _build_catalog_payload(root)
    remote_map = _remote_meta_map()
    summary = {
        "total": 0,
        "up_to_date": 0,
        "updates_available": 0,
        "not_synced": 0,
        "no_meta": 0,
        "unknown": 0,
    }
    datasets: list[dict[str, Any]] = []
    for item in catalog["datasets"]:
        spec = _BY_NAME[item["dataset"]]
        remote = remote_map.get(spec.dataset)
        verdict = _classify_sync(spec, item, remote)
        summary["total"] += 1
        summary[verdict["status"]] = summary.get(verdict["status"], 0) + 1
        datasets.append(
            {
                "dataset": spec.dataset,
                "name": spec.name,
                "group": spec.group,
                "category_id": spec.category_id,
                "layout": spec.layout,
                "note": spec.note,
                "sync_mode": spec.sync,
                "local": {
                    "synced": bool(item.get("synced")),
                    "files": int(item.get("files") or 0),
                    "size_mb": float(item.get("size_mb") or 0),
                    "end_date": item.get("end_date"),
                    "partitions": item.get("partitions"),
                    "updated_at": item.get("updated_at"),
                },
                "remote": remote,
                **verdict,
            }
        )
    groups = []
    for g in catalog["groups"]:
        members = [d for d in datasets if d["group"] == g["id"]]
        groups.append(
            {
                **g,
                "dataset_count": len(members),
                "updates": sum(1 for d in members if d["status"] == "updates_available"),
                "not_synced": sum(1 for d in members if d["status"] == "not_synced"),
            }
        )
    return {
        "data_dir": catalog["data_dir"],
        "groups": groups,
        "datasets": datasets,
        "summary": summary,
        "generated_at": _now_iso(),
    }


@router.get("/sync-board")
async def get_sync_board(
    refresh: bool = Query(False, description="强制重扫（默认 5 分钟缓存，扫盘约 3 秒）"),
    current_user: dict = Depends(require_admin),
):
    """数据集同步看板：每个数据集「云端最新 / 本地最新 / 是否有更新」，供勾选更新。"""
    cached = _SYNC_BOARD_CACHE.get("cn")
    if not refresh and cached is not None and time.monotonic() - cached[0] < _SYNC_BOARD_TTL:
        return {"success": True, "data": {**cached[1], "cached": True}}
    try:
        payload = await asyncio.to_thread(_build_sync_board, _data_dir())
    except Exception as exc:  # noqa: BLE001
        logger.error("sync board failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}") from None
    _SYNC_BOARD_CACHE["cn"] = (time.monotonic(), payload)
    return {"success": True, "data": {**payload, "cached": False}}


def _latest_partition_file(root: Path, rel_dir: str) -> Path | None:
    """最新 dt= 分区里的 parquet 文件（无分区时回落目录内第一个 parquet）。"""
    d = root / rel_dir
    if not d.is_dir():
        return None
    dates = sorted(p.name for p in d.iterdir() if p.is_dir() and p.name.startswith("dt="))
    if dates:
        files = sorted((d / dates[-1]).glob("*.parquet"))
        return files[0] if files else None
    files = sorted(d.glob("*.parquet"))
    return files[0] if files else None


def _stock_row(root: Path, spec: DatasetSpec, column: str, symbol: str) -> tuple[dict[str, Any] | None, str]:
    """从数据集最新分区取出单只标的的行（Suffix 形 symbol）。返回 (行, 数据日)。"""
    import pandas as pd

    file = _latest_partition_file(root, spec.rel_dir)
    if file is None:
        return None, ""
    try:
        df = pd.read_parquet(file)
    except Exception as exc:  # noqa: BLE001
        logger.warning("stock-fields read %s failed: %s", spec.dataset, exc)
        return None, ""
    if column not in df.columns:
        return None, ""
    hit = df[df[column].astype(str).str.upper() == symbol.upper()]
    if hit.empty:
        return None, ""
    row = hit.iloc[0].to_dict()
    data_day = ""
    m = re.search(r"dt=(\d{8})", str(file))
    if m:
        data_day = m.group(1)
    elif "time" in row and row.get("time") is not None:
        data_day = str(row.get("time"))[:10].replace("-", "")
    return row, data_day


def _json_scalar(value: Any) -> Any:
    """numpy / NaN 值 → JSON 安全标量（NaN/Inf → None，绝不假填 0）。"""
    import math

    if value is None:
        return None
    try:
        import numpy as np

        if isinstance(value, (np.integer,)):
            return int(value)
        if isinstance(value, (np.floating,)):
            value = float(value)
        elif isinstance(value, np.bool_):
            return bool(value)
    except Exception:  # noqa: BLE001
        pass
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else value
    if isinstance(value, (str, int, bool)):
        return value
    return str(value)


def _field_item(key: str, value: Any) -> dict[str, Any]:
    """单个字段项：值 + 中文名/单位/类型（未登记字段回退原始列名，绝不猜）。"""
    from backend.shared.quantdb_field_meta import field_meta

    item: dict[str, Any] = {"key": key, "value": _json_scalar(value), "kind": "text"}
    meta = field_meta(key)
    if meta:
        item.update(meta)
    return item


def _build_stock_fields(root: Path, symbol: str, names: tuple[str, ...]) -> dict[str, Any]:
    """个股字段快照：基础信息 + 各数据集最新一行（全列）。调用方须放线程池。"""
    from backend.shared.stock_utils import StockCodeUtil

    suffix = str(StockCodeUtil.to_suffix(symbol) or "").strip().upper()
    sections: list[dict[str, Any]] = []

    basic = _BY_NAME.get("instrument_detail")
    if basic is not None:
        row, _ = _stock_row(root, basic, "Symbol", suffix)
        if row:
            name = str(row.get("Name") or "").strip()
            sections.append(
                {
                    "id": "basic",
                    "name": "基础信息（个股详情）",
                    "data_date": "",
                    "fields": [_field_item(k, v) for k, v in row.items()],
                }
            )
        else:
            name = ""
    else:
        name = ""

    for dataset, label in _STOCK_FIELD_DATASETS:
        if names and dataset not in names:
            continue
        spec = _BY_NAME.get(dataset)
        if spec is None:
            continue
        row, data_day = _stock_row(root, spec, "symbol", suffix)
        if row is None:
            sections.append({"id": dataset, "name": label, "data_date": "", "missing": True, "fields": []})
            continue
        sections.append(
            {
                "id": dataset,
                "name": label,
                "data_date": data_day,
                "fields": [_field_item(k, v) for k, v in row.items()],
            }
        )

    field_count = sum(len(s["fields"]) for s in sections)
    return {
        "symbol": suffix or symbol,
        "name": name,
        "field_count": field_count,
        "sections": sections,
        "generated_at": _now_iso(),
    }


@router.get("/stock-fields")
async def get_stock_fields(
    symbol: str = Query(..., description="股票代码：600519 / SH600519 / 600519.SH 均可"),
    datasets: str | None = Query(None, description="逗号分隔，留空=全部（行情/估值/技术指标/ML特征）"),
    current_user: dict = Depends(require_admin),
):
    """单只股票的字段快照（基础信息 + 各数据集最新一行），本地 parquet 直读。"""
    from backend.shared.stock_utils import StockCodeUtil

    cleaned = str(symbol or "").strip()
    suffix = str(StockCodeUtil.to_suffix(cleaned) or "").strip().upper()
    if not suffix:
        raise HTTPException(status_code=400, detail=f"无法识别的股票代码: {cleaned}")
    names = tuple(s.strip() for s in (datasets or "").split(",") if s.strip())
    key = f"{suffix}|{','.join(names)}"
    cached = _STOCK_FIELDS_CACHE.get(key)
    if cached is not None and time.monotonic() - cached[0] < _STOCK_FIELDS_TTL:
        return {"success": True, "data": cached[1]}
    try:
        payload = await asyncio.to_thread(_build_stock_fields, _data_dir(), suffix, names)
    except Exception as exc:  # noqa: BLE001
        logger.error("stock fields failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}") from None
    if len(_STOCK_FIELDS_CACHE) > 256:
        _STOCK_FIELDS_CACHE.clear()
    _STOCK_FIELDS_CACHE[key] = (time.monotonic(), payload)
    return {"success": True, "data": payload}


# ---------------------------------------------------------------------------
# API Key 配置
# ---------------------------------------------------------------------------
class QuantDBConfigRequest(BaseModel):
    api_key: str = Field(..., min_length=8, description="QuantDB API Key")


@router.get("/config")
async def get_quantdb_config(current_user: dict = Depends(require_admin)):
    """返回 API Key 配置状态（脱敏），以及数据目录等运行时配置。"""
    from backend.shared.runtime_secrets import get_secret, runtime_env_path

    api_key = get_secret("QUANTDB_API_KEY")
    return {
        "success": True,
        "data": {
            "api_key_configured": bool(api_key),
            "api_key_masked": mask_secret(api_key),
            "data_dir": str(_data_dir()),
            "runtime_env_file": str(runtime_env_path()),
            "timestamp": _now_iso(),
        },
    }


@router.post("/config")
async def save_quantdb_config(
    payload: QuantDBConfigRequest,
    current_user: dict = Depends(require_admin),
):
    """保存 API Key 到 config/runtime.env，并立即在当前进程生效。"""
    api_key = payload.api_key.strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="api_key 不能为空")

    try:
        set_secret("QUANTDB_API_KEY", api_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        logger.error("写入 runtime.env 失败: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"写入配置文件失败: {exc}")

    # 立刻验证一次，让用户当场知道 Key 是否可用
    verified, error = False, None
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import _get_client
        _get_client().get_me()
        verified = True
    except Exception as exc:  # noqa: BLE001
        error = str(exc)
        logger.warning("QuantDB API Key 校验失败: %s", exc)

    return {
        "success": True,
        "data": {
            "api_key_masked": mask_secret(api_key),
            "verified": verified,
            "error": error,
            "timestamp": _now_iso(),
        },
    }


# ---------------------------------------------------------------------------
# SDK 状态与远端查询
# ---------------------------------------------------------------------------
@router.get("/info")
async def get_quantdb_info(current_user: dict = Depends(require_admin)):
    """返回 QuantDB SDK 安装/连接状态、账户信息与流量配额。"""
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import get_sdk_info
        return {"success": True, "data": {"quantdb": get_sdk_info(), "timestamp": _now_iso()}}
    except Exception as exc:  # noqa: BLE001
        logger.error("get_quantdb_info failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}")


@router.get("/quality")
async def get_quantdb_quality(refresh: bool = Query(default=False)):
    """同步语义质量报告（A1）：分区覆盖 / 行数断崖 / 列集漂移。

    默认读最近一次同步落盘的 ``data/quantdb/.quality/latest.json``（零开销）；
    ``refresh=true`` 现场跑一遍闸门（只读，不写告警）。
    """
    from backend.shared import quantdb_paths

    root = quantdb_paths.resolve_quantdb_dir()
    if refresh:
        from backend.services.engine.data_platform.quantdb_quality import (
            run_quality_gate,
        )

        report = await asyncio.to_thread(
            run_quality_gate, None, root, mode="warn", alert_service=False
        )
        return {"success": True, "data": report, "source": "fresh"}

    report_path = root / ".quality" / "latest.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "success": True,
            "data": {
                "available": False,
                "report_path": str(report_path),
                "hint": "尚无质量报告；执行一次 QuantDB 同步或带 refresh=true 现场检查",
            },
            "source": "none",
        }
    return {"success": True, "data": report, "source": "cache"}


@router.get("/usage-stats")
async def get_quantdb_usage_stats(
    days: int = Query(default=7, ge=1, le=90),
    include_account: bool = Query(default=False),
):
    """按数据集的下载量/失败/耗时（近 N 天），可选附账户配额快照。"""
    from backend.shared import quantdb_paths
    from backend.services.engine.data_platform.quantdb_usage import load_usage

    root = quantdb_paths.resolve_quantdb_dir()
    report = await asyncio.to_thread(load_usage, root, days=days)
    if include_account:
        try:
            from backend.services.engine.data_platform.adapters.quantdb_adapter import (
                get_sdk_info,
            )

            report["account"] = await asyncio.to_thread(get_sdk_info)
        except Exception as exc:  # noqa: BLE001 - 账户信息是增强项
            report["account_error"] = str(exc)
    return {"success": True, "data": report}


class QuantDBKlineRequest(BaseModel):
    symbol: str
    adj_type: str = "forward"
    start_date: str | None = None
    end_date: str | None = None


class QuantDBTickRequest(BaseModel):
    symbol: str
    trade_date: str
    start_ts: str | None = None
    end_ts: str | None = None
    fields: str = "last_price,open,high,low,last_close,volume,amount"
    limit: int = 500


class QuantDBManifestRequest(BaseModel):
    category_id: str
    sub_category: str
    trade_date: str | None = None
    limit: int = Field(MAX_MANIFEST_FILES, ge=1, le=MAX_MANIFEST_FILES)


@router.post("/query-kline")
async def quantdb_query_kline(
    payload: QuantDBKlineRequest,
    current_user: dict = Depends(require_admin),
):
    """通过 QuantDB SDK 查询 K 线数据（消耗流量配额）。"""
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import (
            _get_client,
            _to_qdb_symbol,
        )
        qdb_symbol = _to_qdb_symbol(payload.symbol)
        df = _get_client().query_kline(
            qdb_symbol,
            adj_type=payload.adj_type,
            start_date=payload.start_date,
            end_date=payload.end_date,
        )
        if df is None or df.empty:
            return {"success": True, "data": {"rows": 0, "columns": [], "data": []}}
        return {
            "success": True,
            "data": {
                "symbol": qdb_symbol,
                "rows": int(len(df)),
                "columns": [str(c) for c in df.columns],
                "data": _json_safe_records(df.head(500)),
                "timestamp": _now_iso(),
            },
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb_query_kline failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}")


@router.get("/stock-list")
async def quantdb_stock_list(
    keyword: str | None = None,
    limit: int = Query(50, ge=1, le=10000),
    current_user: dict = Depends(require_admin),
):
    """通过 QuantDB SDK 查询股票列表。"""
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import _get_client
        df = _get_client().query_stock_list(keyword=keyword, limit=limit)
        if df is None or df.empty:
            return {"success": True, "data": {"rows": 0, "columns": [], "data": []}}
        return {
            "success": True,
            "data": {
                "rows": int(len(df)),
                "columns": [str(c) for c in df.columns],
                "data": _json_safe_records(df.head(limit)),
                "timestamp": _now_iso(),
            },
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb_stock_list failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}")


@router.get("/calendar")
async def quantdb_calendar(
    start_date: str = Query(..., description="开始日期 YYYY-MM-DD"),
    end_date: str = Query(..., description="结束日期 YYYY-MM-DD"),
    current_user: dict = Depends(require_admin),
):
    """通过 QuantDB SDK 查询交易日历。"""
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import _get_client
        df = _get_client().query_calendar(start_date=start_date, end_date=end_date)
        if df is None or df.empty:
            return {"success": True, "data": {"rows": 0, "columns": [], "data": []}}
        return {
            "success": True,
            "data": {
                "rows": int(len(df)),
                "columns": [str(c) for c in df.columns],
                "data": _json_safe_records(df),
                "timestamp": _now_iso(),
            },
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb_calendar failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}")


@router.post("/query-tick")
async def quantdb_query_tick(
    payload: QuantDBTickRequest,
    current_user: dict = Depends(require_admin),
):
    """通过 QuantDB SDK 查询 Tick 分笔数据（消耗流量配额，体积大）。"""
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import (
            _get_client,
            _to_qdb_symbol,
        )
        qdb_symbol = _to_qdb_symbol(payload.symbol)
        df = _get_client().query_tick(
            qdb_symbol,
            trade_date=payload.trade_date,
            start_ts=payload.start_ts,
            end_ts=payload.end_ts,
            fields=payload.fields,
            limit=payload.limit,
        )
        if df is None or df.empty:
            return {"success": True, "data": {"rows": 0, "columns": [], "data": []}}
        return {
            "success": True,
            "data": {
                "symbol": qdb_symbol,
                "trade_date": payload.trade_date,
                "rows": int(len(df)),
                "columns": [str(c) for c in df.columns],
                "data": _json_safe_records(df.head(payload.limit)),
                "timestamp": _now_iso(),
            },
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb_query_tick failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}")


@router.post("/query-manifest")
async def quantdb_query_manifest(
    payload: QuantDBManifestRequest,
    current_user: dict = Depends(require_admin),
):
    """查询远端 COS 可下载文件清单（不消耗流量）。"""
    try:
        from backend.services.engine.data_platform.adapters.quantdb_adapter import _get_client
        files = _get_client().query_manifest(
            category_id=payload.category_id,
            sub_category=payload.sub_category,
            trade_date=payload.trade_date,
        ) or []
        total = len(files)
        capped = [
            {k: _json_safe(v) for k, v in f.items()}
            for f in files[: payload.limit]
        ]
        return {
            "success": True,
            "data": {
                "files": capped,
                "count": len(capped),
                "total": total,
                "truncated": total > len(capped),
                "timestamp": _now_iso(),
            },
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("quantdb_query_manifest failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"failed: {exc}")
