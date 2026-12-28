"""Owner-scoped filesystem paths for model artifacts exposed by user APIs."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from backend.shared.owner_path import owner_segment


def _absolute_from_app(path: str | Path) -> Path:
    value = Path(path)
    return Path(os.path.abspath(value if value.is_absolute() else Path("/app") / value))


def _classify_directory(path: Path) -> tuple[Path | None, str]:
    """Classify an authorized artifact directory path without following symlinks.

    ``missing_directory`` is returned only when every existing ancestor is a real
    directory and the target path itself is absent. A symlink, non-directory
    component, or inaccessible path is ``invalid_directory``.
    """
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    parts = absolute.parts[1:]
    for index, component in enumerate(parts):
        current = current / component
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            return None, "missing_directory"
        except OSError:
            return None, "invalid_directory"
        if stat.S_ISLNK(mode):
            return None, "invalid_directory"
        if index < len(parts) - 1:
            if not stat.S_ISDIR(mode):
                return None, "invalid_directory"
        elif not stat.S_ISDIR(mode):
            return None, "invalid_directory"
    return absolute, "ok"


def _existing_directory_without_symlinks(path: Path) -> bool:
    """Require every path component to exist and be a real directory."""
    resolved, reason = _classify_directory(path)
    return resolved is not None and reason == "ok"


def safe_model_artifact_file(model_dir: Path, relative_path: str) -> Path | None:
    """Return an existing regular artifact file without symlink traversal."""
    relative = Path(relative_path)
    if relative.is_absolute() or any(
        part in {"", ".", ".."} for part in relative.parts
    ):
        return None
    candidate = model_dir / relative
    current = model_dir
    for index, component in enumerate(relative.parts):
        current = current / component
        try:
            mode = os.lstat(current).st_mode
        except OSError:
            return None
        if stat.S_ISLNK(mode):
            return None
        if index < len(relative.parts) - 1 and not stat.S_ISDIR(mode):
            return None
    try:
        return candidate if stat.S_ISREG(os.lstat(candidate).st_mode) else None
    except OSError:
        return None


def inspect_user_model_artifact_dir(
    model: dict[str, Any],
    *,
    tenant_id: str,
    user_id: str,
    allow_system_read: bool = False,
) -> tuple[Path | None, str]:
    """Resolve an authorized model directory and return a failure reason.

    The reason separates an authorized path whose directory is missing
    (``missing_directory``, e.g. an artifact lost from storage) from a path
    that violates ownership rules (``owner_mismatch``) or traverses unsafe
    components (``invalid_directory``). Callers can therefore surface an
    actionable missing-artifact message without weakening fail-closed checks.
    """
    storage_path = str(model.get("storage_path") or "").strip()
    if not storage_path or "\x00" in storage_path:
        return None, "invalid_storage_path"
    target = _absolute_from_app(storage_path)
    metadata = model.get("metadata_json")
    is_system = isinstance(metadata, dict) and metadata.get("system_default") is True

    if is_system:
        if not allow_system_read:
            return None, "owner_mismatch"
        roots = [os.getenv("MODELS_PRODUCTION", "/app/models/production")]
        fallback = os.getenv("MODELS_FALLBACK_PRODUCTION", "").strip()
        if fallback:
            roots.append(fallback)
        for raw_root in roots:
            root = _absolute_from_app(raw_root)
            try:
                relative = target.relative_to(root)
            except ValueError:
                continue
            if not relative.parts or len(relative.parts) != 1:
                continue
            return _classify_directory(target)
        return None, "owner_mismatch"

    try:
        tenant = owner_segment(tenant_id)
        user = owner_segment(user_id)
    except ValueError:
        return None, "owner_mismatch"
    root = _absolute_from_app(os.getenv("USER_MODELS_ROOT", "models/users"))
    owner_root = root / tenant / user
    try:
        relative = target.relative_to(owner_root)
    except ValueError:
        return None, "owner_mismatch"
    if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        return None, "invalid_storage_path"
    return _classify_directory(target)


def resolve_user_model_artifact_dir(
    model: dict[str, Any],
    *,
    tenant_id: str,
    user_id: str,
    allow_system_read: bool = False,
) -> Path | None:
    """Resolve a model directory only when its path matches its recorded owner.

    System model artifacts are public/read-only inputs. They may be read only
    when explicitly allowed and only from a direct child of a configured
    production model root. Private artifacts must live below the matching
    tenant/user directory. Symlink components are rejected in both cases.
    """
    target, _reason = inspect_user_model_artifact_dir(
        model,
        tenant_id=tenant_id,
        user_id=user_id,
        allow_system_read=allow_system_read,
    )
    return target
