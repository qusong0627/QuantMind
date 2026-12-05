"""截面预处理结果缓存（第二级缓存）。

第一级 ``backend.shared.train_cache`` 缓存的是**原始特征+标签窄表**；
``cross_sectional_median_fill + winsor + zscore`` 仍在每个训练任务里重复跑。
本模块把「全帧预处理后的结果」按 (原始缓存键, 特征集, 预处理配置) 落盘，
同一套特征/配置的串行多模型训练只需预处理一次。

缓存只在全帧预切分路径（``preprocess_frame``）使用；``label_drop_extreme_pct>0``
回退逐帧路径时不缓存。写入原子（tmp+rename），失败只告警不阻断训练。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger("quantmind.train")

PREP_CACHE_VERSION = "v1"
MAX_PREP_FILES = 6


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def build_prep_cache_key(
    source_key: str, features: list[str], prep_kw: dict[str, Any]
) -> str:
    """源缓存键 + 特征集 + 预处理配置 → 预处理缓存键。"""
    payload = {
        "version": PREP_CACHE_VERSION,
        "source": str(source_key),
        "features": sorted(str(f) for f in features),
        "prep": sorted((str(k), str(v)) for k, v in prep_kw.items()),
    }
    return _sha(json.dumps(payload, sort_keys=True, ensure_ascii=False))


def _paths(cache_dir: str | Path, key: str) -> tuple[Path, Path]:
    base = Path(cache_dir)
    return base / f"prep_{key}.parquet", base / f"prep_{key}.json"


def read_prep_cache(
    cache_dir: str | Path,
    key: str,
    *,
    expected_rows: int | None = None,
    features: list[str] | None = None,
) -> pd.DataFrame | None:
    """命中返回预处理后的完整帧；缺文件/元数据不符返回 None。"""
    parquet_path, meta_path = _paths(cache_dir, key)
    if not parquet_path.is_file() or not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    if meta.get("key") != key or meta.get("version") != PREP_CACHE_VERSION:
        return None
    if expected_rows is not None and int(meta.get("rows") or -1) != int(expected_rows):
        return None
    need = list(features or [])
    have = set(meta.get("features") or [])
    if need and not set(need).issubset(have):
        return None
    try:
        frame = pd.read_parquet(parquet_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("预处理缓存读取失败（忽略）: %s", exc)
        return None
    if expected_rows is not None and len(frame) != int(expected_rows):
        logger.warning(
            "预处理缓存行数不符（忽略）: %d != %d", len(frame), int(expected_rows)
        )
        return None
    if need and not set(need).issubset(frame.columns):
        logger.warning("预处理缓存缺特征列（忽略）: %s", need[:5])
        return None
    return frame


def write_prep_cache(
    cache_dir: str | Path,
    key: str,
    frame: pd.DataFrame,
    *,
    source_key: str,
    features: list[str],
    prep_kw: dict[str, Any],
) -> None:
    """原子写入；任何异常只告警，不影响本次训练。"""
    parquet_path, meta_path = _paths(cache_dir, key)
    try:
        base = Path(cache_dir)
        base.mkdir(parents=True, exist_ok=True)
        tmp = parquet_path.with_name(
            f".{parquet_path.name}.tmp.{os.getpid()}.{int(time.time() * 1000)}"
        )
        frame.to_parquet(tmp, engine="pyarrow", compression="zstd", index=False)
        os.replace(tmp, parquet_path)
        meta = {
            "key": key,
            "version": PREP_CACHE_VERSION,
            "source_key": str(source_key),
            "features": list(features),
            "prep": {str(k): str(v) for k, v in prep_kw.items()},
            "rows": int(len(frame)),
            "columns": list(frame.columns),
            "bytes": int(parquet_path.stat().st_size),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        meta_tmp = meta_path.with_name(
            f".{meta_path.name}.tmp.{os.getpid()}.{int(time.time() * 1000)}"
        )
        meta_tmp.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(meta_tmp, meta_path)
        logger.info(
            "Prep cache wrote: key=%s rows=%d size=%.1fMB",
            key[:12], len(frame), meta["bytes"] / 1024 / 1024,
        )
        _cleanup(base)
    except Exception as exc:  # noqa: BLE001
        logger.warning("预处理缓存写入失败（忽略）: %s", exc)


def _cleanup(cache_dir: Path) -> None:
    """只保留最新 MAX_PREP_FILES 份预处理缓存（单飞训练下安全）。"""
    try:
        files = sorted(
            cache_dir.glob("prep_*.parquet"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in files[MAX_PREP_FILES:]:
            meta = old.with_suffix(".json")
            old.unlink(missing_ok=True)
            meta.unlink(missing_ok=True)
    except OSError:
        pass
