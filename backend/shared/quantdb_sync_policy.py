"""QuantDB 数据同步策略持久化（防增量同步误拉最小数据跳过的 ML 历史）。

策略文件默认落在 ``<quantdb_root>/_meta/sync_policy.json``：
- 「最小数据」初始化完成后写入 ``{"profile": "minimal", "ml_recent_days": 30}``；
- 「全量初始化」完成后写入 ``{"profile": "full", "ml_recent_days": null}``；
- 文件缺失或损坏时回退为 ``full``（兼容存量全量部署服务器）。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ML_GROUP_ID = "ml"
MINIMAL_ML_DAYS = 30
# 回测强依赖 features_daily.is_st（历史 ST 状态），且全量体积很小（约 2MB/天），
# 因此「最小数据」模式必须保留 features_daily 全量历史，只裁剪其余庞大因子/训练数据集。
ML_REQUIRED_FULL_DATASETS = frozenset({"features_daily"})
# etf_factors 远端已迁移至 4_bond_etf（group=bond_etf），但全量约 2.7GB，
# 「最小数据」模式仍需按最近 N 天裁剪，防止误拉历史。
EXTRA_MINIMAL_TRIMMED_DATASETS = frozenset({"etf_factors"})
POLICY_REL_PATH = Path("_meta") / "sync_policy.json"


def ml_dataset_names() -> set[str]:
    """模型训练数据集（group='ml'，即 6_ml_datasets/*）。"""
    from backend.shared.quantdb_datasets import DATASETS

    return {spec.dataset for spec in DATASETS if spec.group == ML_GROUP_ID}


def ml_trimmed_dataset_names() -> set[str]:
    """「最小数据」模式下允许按最近 N 天裁剪的庞大 ML/因子数据集（保留 features_daily）。"""
    return (ml_dataset_names() | EXTRA_MINIMAL_TRIMMED_DATASETS) - ML_REQUIRED_FULL_DATASETS


def policy_path(root: Path) -> Path:
    return Path(root) / POLICY_REL_PATH


def default_sync_policy() -> dict[str, Any]:
    return {"profile": "full", "ml_recent_days": None}


def read_sync_policy(root: Path) -> dict[str, Any]:
    """读取同步策略；不存在或非法时回退为 full。"""
    path = policy_path(root)
    if not path.is_file():
        return default_sync_policy()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default_sync_policy()
    if not isinstance(raw, dict):
        return default_sync_policy()
    days_raw = raw.get("ml_recent_days")
    days: int | None = None
    if isinstance(days_raw, int) and not isinstance(days_raw, bool) and days_raw > 0:
        days = days_raw
    profile = str(raw.get("profile") or ("minimal" if days else "full")).lower()
    if profile not in {"minimal", "full"}:
        profile = "minimal" if days else "full"
    return {
        "profile": profile,
        "ml_recent_days": days if profile == "minimal" else None,
        "updated_at": raw.get("updated_at"),
        "source": raw.get("source"),
    }


def write_sync_policy(
    root: Path,
    *,
    profile: str,
    ml_recent_days: int | None,
    source: str = "",
) -> Path:
    """原子写入同步策略文件。"""
    normalized_profile = "minimal" if profile == "minimal" or (ml_recent_days and ml_recent_days > 0) else "full"
    normalized_days = (
        int(ml_recent_days)
        if normalized_profile == "minimal" and ml_recent_days and ml_recent_days > 0
        else (MINIMAL_ML_DAYS if normalized_profile == "minimal" else None)
    )
    payload = {
        "profile": normalized_profile,
        "ml_recent_days": normalized_days,
        "source": source,
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    target = policy_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def compute_ml_recent_cutoff(
    keys: Iterable[str],
    ml_recent_days: int,
    parse_date: Callable[[str], date | None],
) -> tuple[date, date] | None:
    """按给定 key 集合自身的最新分区日期计算 (latest_date, cutoff_date)。"""
    if ml_recent_days <= 0:
        return None
    dates = [d for key in keys if (d := parse_date(str(key))) is not None]
    if not dates:
        return None
    latest = max(dates)
    return latest, latest - timedelta(days=ml_recent_days)
