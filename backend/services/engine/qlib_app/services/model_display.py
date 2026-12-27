"""模型展示名解析。

历史回测记录里的 ``result_json->>'model_name'`` 早期写入的是原始 model_id，
而 ``qm_user_models`` 只保存了部分已物化模型；因此统一从 ``qm_user_models``
与 ``admin_training_jobs`` 解析人类可读名称，供回测历史/详情/对比复用，
避免在界面上直接暴露 ``mdl_...`` 形式的内部 ID。
"""

from __future__ import annotations

import logging
import re
from typing import Iterable

from sqlalchemy import text

from backend.shared.database_manager_v2 import get_session

logger = logging.getLogger(__name__)

_RUN_ID_RE = re.compile(r"(train_\d{8,14}_[0-9a-fA-F]+)")
_MODEL_ID_RE = re.compile(r"^(mdl_|sys[-_])", re.IGNORECASE)


def looks_like_model_id(value: str | None) -> bool:
    s = str(value or "").strip()
    return bool(s) and " " not in s and bool(_MODEL_ID_RE.match(s))


def derive_source_run_id(model_id: str | None) -> str | None:
    match = _RUN_ID_RE.search(str(model_id or ""))
    return match.group(1) if match else None


async def resolve_model_display_names(model_ids: Iterable[str | None]) -> dict[str, str]:
    """批量解析模型展示名，返回 {model_id: display_name}（仅包含解析成功的项）。"""
    ids = sorted({str(x).strip() for x in model_ids if str(x or "").strip()})
    if not ids:
        return {}

    names: dict[str, str] = {}
    run_ids = sorted({rid for rid in (derive_source_run_id(mid) for mid in ids) if rid})
    try:
        async with get_session(read_only=True) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT model_id,
                                   COALESCE(NULLIF(metadata_json->>'display_name', ''),
                                            NULLIF(metadata_json->>'name', '')) AS display_name
                            FROM qm_user_models
                            WHERE model_id = ANY(:ids)
                            """
                        ),
                        {"ids": ids},
                    )
                )
                .mappings()
                .all()
            )
            for row in rows:
                name = str(row.get("display_name") or "").strip()
                if name:
                    names[str(row["model_id"])] = name

            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT result->'model_registration'->>'model_id' AS registered_model_id,
                                   id AS job_id,
                                   COALESCE(NULLIF(request_payload->>'display_name', ''),
                                            NULLIF(result->>'display_name', ''),
                                            NULLIF(request_payload->>'job_name', '')) AS display_name
                            FROM admin_training_jobs
                            WHERE result->'model_registration'->>'model_id' = ANY(:ids)
                               OR id = ANY(:run_ids)
                            ORDER BY created_at DESC
                            """
                        ),
                        {"ids": ids, "run_ids": run_ids or [""]},
                    )
                )
                .mappings()
                .all()
            )
            job_names: dict[str, str] = {}
            for row in rows:
                name = str(row.get("display_name") or "").strip()
                if not name:
                    continue
                job_names[str(row.get("job_id") or "")] = name
                registered = str(row.get("registered_model_id") or "").strip()
                if registered:
                    names.setdefault(registered, name)

            for mid in ids:
                if mid in names:
                    continue
                run_id = derive_source_run_id(mid)
                if run_id and job_names.get(run_id):
                    names[mid] = job_names[run_id]
    except Exception as exc:  # pragma: no cover - 解析失败时保留调用方原始值
        logger.warning("resolve_model_display_names failed: %s", exc)
    return names


async def resolve_model_display_name(model_id: str | None) -> str | None:
    mid = str(model_id or "").strip()
    if not mid:
        return None
    names = await resolve_model_display_names([mid])
    return names.get(mid)
