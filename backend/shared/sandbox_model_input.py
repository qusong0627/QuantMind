"""Materialize one authorized model prediction for an isolated task."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from backend.shared.model_registry import model_registry_service
from backend.shared.user_code_sandbox import checked_input


async def resolve_prediction(
    *,
    tenant_id: str,
    user_id: str,
    model_id: str | None,
    strategy_id: str | None,
) -> dict:
    resolved = await model_registry_service.resolve_effective_model(
        tenant_id=tenant_id, user_id=user_id, model_id=model_id, strategy_id=strategy_id
    )
    if (
        model_id
        and resolved.effective_model_id != model_id
        and resolved.model_source != "explicit_system_model"
    ):
        raise ValueError("Requested model is not available to this user")
    if not resolved.effective_model_id:
        return {}
    from backend.shared.model_artifact_paths import (
        resolve_user_model_artifact_dir,
        safe_model_artifact_file,
    )

    artifact = {
        "storage_path": resolved.storage_path,
        "metadata_json": (
            {"system_default": True}
            if resolved.model_source == "explicit_system_model"
            else {}
        ),
    }
    storage = resolve_user_model_artifact_dir(
        artifact,
        tenant_id=tenant_id,
        user_id=user_id,
        allow_system_read=True,
    )
    if storage is None:
        raise ValueError("Requested model artifact path is not owned or accessible")
    for name in ("pred.parquet", "pred.pkl"):
        candidate = safe_model_artifact_file(storage, name)
        if candidate is None:
            continue
        safe_file = checked_input(candidate, storage)
        max_prediction_bytes = int(
            os.getenv("USER_CODE_MAX_PREDICTION_BYTES", "536870912")
        )
        file_size = safe_file.stat().st_size
        if file_size > max_prediction_bytes:
            raise ValueError(
                f"Prediction input exceeds the task size limit ({file_size} > {max_prediction_bytes} bytes)"
            )
        return {
            "model_id": resolved.effective_model_id,
            "sandbox_pred_path": f"/input/{name}",
            "prediction_source": str(safe_file),
        }
    if model_id:
        raise ValueError("Requested model has no prediction file")
    return {}


async def prepare_prediction(*, destination: Path, **identity) -> dict:
    resolved = await resolve_prediction(**identity)
    if not resolved:
        return {}
    source = Path(resolved.pop("prediction_source"))
    target = destination / source.name
    await asyncio.to_thread(shutil.copyfile, source, target)
    target.chmod(0o644)
    return {**resolved, "prediction_file": str(target)}
