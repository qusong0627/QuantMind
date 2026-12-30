"""Owner-scoped project files. Paths stay inside one workspace root."""

from __future__ import annotations

import difflib
import hashlib
import os
import tempfile
from collections.abc import Callable
from pathlib import Path

try:
    from filelock import FileLock
except ImportError:  # pragma: no cover - local dev without filelock installed
    import fcntl

    class FileLock:  # type: ignore[no-redef]
        """Minimal POSIX advisory file lock fallback when filelock is unavailable."""

        def __init__(self, lock_file: str) -> None:
            self._lock_file = lock_file
            self._fd: int | None = None

        def __enter__(self) -> FileLock:
            self._fd = os.open(self._lock_file, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(self._fd, fcntl.LOCK_EX)
            return self

        def __exit__(self, *_exc) -> None:
            if self._fd is not None:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                finally:
                    os.close(self._fd)
                    self._fd = None


from backend.shared.owner_path import owner_segment, user_scoped_dir
from backend.shared.storage_quota import StorageQuotaExceeded
from backend.shared.storage_quota_ledger import (
    StorageQuotaUnavailable,
    ai_ide_workspace_resource_key,
    delete_local_file_usage,
    release_local_file,
    reserve_local_file,
    settle_local_file,
)
from backend.shared.user_code_sandbox import checked_input, validate_user_code_source

ALLOWED_SUFFIXES = {".py", ".md", ".json", ".yaml", ".yml", ".txt"}
_SECRET_NAMES = {"credentials.json", "id_rsa"}


class WorkspaceError(Exception):
    def __init__(self, status_code: int, message: str, code: str = "error") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class LedgerQuota:
    def reserve(self, tenant_id: str, user_id: str, key: str, size: int) -> str | None:
        return reserve_local_file(tenant_id, user_id, key, size)

    def settle(self, reservation_id: str | None, key: str, size: int) -> None:
        settle_local_file(reservation_id, key, size)

    def release(self, reservation_id: str | None) -> None:
        release_local_file(reservation_id)

    def drop(self, tenant_id: str, user_id: str, key: str) -> None:
        delete_local_file_usage(tenant_id, user_id, key)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def workspace_root() -> Path:
    raw = os.getenv("AI_IDE_WORKSPACE_ROOT", "/data/ai_ide_workspaces")
    path = Path(raw)
    if not path.is_absolute():
        path = Path("/app") / path
    return path


def unified_diff(path: str, before: str, after: str) -> str:
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=path,
        tofile=path,
        n=2,
    )
    return "".join(lines)


def _file_relative(relative: str) -> Path:
    text = str(relative or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or "\x00" in text:
        raise WorkspaceError(400, "路径无效", "bad_path")
    pure = Path(text)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise WorkspaceError(400, "路径无效", "bad_path")
    for part in pure.parts:
        if any(ch in part for ch in "*?[]"):
            raise WorkspaceError(400, "路径无效", "bad_path")
    name = pure.name
    lowered = name.lower()
    if name.startswith(".") or lowered in _SECRET_NAMES or lowered.endswith(".pem"):
        raise WorkspaceError(400, "不允许凭证或隐藏文件", "bad_path")
    if pure.suffix.lower() not in ALLOWED_SUFFIXES:
        raise WorkspaceError(400, "只允许文本源码与说明文件", "bad_path")
    return pure


def _dir_relative(relative: str) -> Path:
    text = str(relative or "").strip().replace("\\", "/")
    if not text or text in {".", "/"}:
        return Path(".")
    if text.startswith("/") or "\x00" in text:
        raise WorkspaceError(400, "路径无效", "bad_path")
    pure = Path(text)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise WorkspaceError(400, "路径无效", "bad_path")
    for part in pure.parts:
        if part.startswith(".") or any(ch in part for ch in "*?[]"):
            raise WorkspaceError(400, "路径无效", "bad_path")
    return pure


class WorkspaceFS:
    def __init__(
        self,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        root: Path | None = None,
        quota: LedgerQuota | None = None,
    ) -> None:
        self.tenant_id = str(tenant_id)
        self.user_id = str(user_id)
        self.workspace_id = owner_segment(workspace_id)
        base = root or workspace_root()
        self.base = (
            user_scoped_dir(base, self.tenant_id, self.user_id) / self.workspace_id
        )
        self.quota = quota or LedgerQuota()
        self.reconcile_pending: Callable | None = None
        self._ensure_base(base)

    def _ensure_base(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        if root.is_symlink() or not root.is_dir():
            raise WorkspaceError(500, "工作区根不安全", "unsafe_root")
        current = root
        for part in self.base.relative_to(root).parts:
            current = current / part
            if current.is_symlink():
                raise WorkspaceError(400, "拒绝符号链接", "symlink")
            if not current.exists():
                current.mkdir(mode=0o700, exist_ok=True)
            elif not current.is_dir():
                raise WorkspaceError(500, "工作区目录不安全", "unsafe_root")
        checked_input(self.base, root)

    def _key(self, relative: Path) -> str:
        return ai_ide_workspace_resource_key(
            self.tenant_id, self.user_id, self.workspace_id, relative.as_posix()
        )

    def _existing(self, relative: Path) -> Path:
        try:
            return checked_input(self.base / relative, self.base)
        except (ValueError, OSError) as exc:
            if "Symlink" in str(exc):
                raise WorkspaceError(400, "拒绝符号链接", "symlink") from exc
            raise WorkspaceError(404, "文件不存在或无权访问", "not_found") from exc

    def list_dir(self, relative: str = "") -> list[dict]:
        rel = _dir_relative(relative)
        directory = self.base if rel == Path(".") else self._existing(rel)
        if directory.is_symlink() or not directory.is_dir():
            raise WorkspaceError(404, "目录不存在或无权访问", "not_found")
        items: list[dict] = []
        with os.scandir(directory) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                if entry.is_symlink():
                    raise WorkspaceError(
                        400, "工作区含有符号链接，已拒绝访问", "symlink"
                    )
                if entry.name.startswith(".") or entry.name.endswith(".qmwrite"):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    items.append(
                        {
                            "name": entry.name,
                            "path": (rel / entry.name).as_posix()
                            if rel != Path(".")
                            else entry.name,
                            "type": "dir",
                        }
                    )
                elif entry.is_file(follow_symlinks=False):
                    path = (
                        (rel / entry.name).as_posix()
                        if rel != Path(".")
                        else entry.name
                    )
                    items.append(
                        {
                            "name": entry.name,
                            "path": path,
                            "type": "file",
                            "size": entry.stat(follow_symlinks=False).st_size,
                        }
                    )
        return items

    def read_file(self, relative: str) -> dict:
        rel = _file_relative(relative)
        path = self._existing(rel)
        if path.is_symlink() or not path.is_file():
            raise WorkspaceError(404, "文件不存在或无权访问", "not_found")
        data = path.read_bytes()
        if b"\x00" in data:
            raise WorkspaceError(400, "只允许文本文件", "binary")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceError(400, "只允许文本文件", "binary") from exc
        try:
            validate_user_code_source(text)
        except ValueError as exc:
            raise WorkspaceError(400, "文件过大或不是文本", "bad_source") from exc
        return {"path": rel.as_posix(), "content": text, "hash": content_hash(text)}

    def search(self, query: str, limit: int = 20) -> list[dict]:
        needle = str(query or "")
        if not needle or len(needle) > 200:
            raise WorkspaceError(400, "搜索内容无效", "bad_query")
        found: list[dict] = []
        scanned = 0
        for item in self._files(""):
            if item["type"] != "file" or len(found) >= limit:
                continue
            payload = self.read_file(item["path"])
            scanned += len(payload["content"].encode("utf-8"))
            if scanned > 2 * 1024 * 1024:
                break
            for lineno, line in enumerate(payload["content"].splitlines(), start=1):
                if needle in line:
                    found.append(
                        {
                            "path": item["path"],
                            "line": lineno,
                            "text": line[:240],
                        }
                    )
                    if len(found) >= limit:
                        break
        return found

    def _files(self, relative: str) -> list[dict]:
        found: list[dict] = []
        for item in self.list_dir(relative):
            if item["type"] == "dir":
                found.extend(self._files(item["path"]))
            else:
                found.append(item)
        return found

    def create_file(
        self, relative: str, content: str, *, before_commit: Callable | None = None
    ) -> dict:
        return self._write(
            relative,
            content,
            expected_hash=None,
            create=True,
            before_commit=before_commit,
        )

    def write_file(
        self,
        relative: str,
        content: str,
        expected_hash: str,
        *,
        before_commit: Callable | None = None,
    ) -> dict:
        return self._write(
            relative,
            content,
            expected_hash=expected_hash,
            create=False,
            before_commit=before_commit,
        )

    def apply_patch(
        self,
        relative: str,
        search: str,
        replace: str,
        expected_hash: str,
        *,
        before_commit: Callable | None = None,
    ) -> dict:
        current = self.read_file(relative)
        if not expected_hash or expected_hash != current["hash"]:
            raise WorkspaceError(409, "文件已被修改，请先重新读取", "conflict")
        if not search or current["content"].count(search) != 1:
            raise WorkspaceError(409, "补丁无法唯一匹配", "patch_mismatch")
        updated = current["content"].replace(search, replace, 1)
        return self._write(
            relative,
            updated,
            expected_hash=current["hash"],
            create=False,
            before_commit=before_commit,
        )

    def remove_created(self, relative: str, expected_hash: str) -> dict:
        with FileLock(str(self.base / ".qm.lock")):
            if self.reconcile_pending is not None:
                self.reconcile_pending()
            return self._remove_created_locked(relative, expected_hash)

    def _remove_created_locked(self, relative: str, expected_hash: str) -> dict:
        current = self.read_file(relative)
        if current["hash"] != expected_hash:
            raise WorkspaceError(409, "文件已被修改，无法撤销", "conflict")
        rel = _file_relative(relative)
        path = self._existing(rel)
        path.unlink()
        self.quota.drop(self.tenant_id, self.user_id, self._key(rel))
        return {"path": rel.as_posix(), "hash": None}

    def _write(
        self,
        relative: str,
        content: str,
        *,
        expected_hash: str | None,
        create: bool,
        before_commit: Callable | None = None,
    ) -> dict:
        with FileLock(str(self.base / ".qm.lock")):
            if self.reconcile_pending is not None:
                self.reconcile_pending()
            return self._write_locked(
                relative,
                content,
                expected_hash=expected_hash,
                create=create,
                before_commit=before_commit,
            )

    def _write_locked(
        self,
        relative: str,
        content: str,
        *,
        expected_hash: str | None,
        create: bool,
        before_commit: Callable | None = None,
    ) -> dict:
        try:
            validate_user_code_source(content)
        except ValueError as exc:
            raise WorkspaceError(400, "文件过大或不是文本", "bad_source") from exc
        rel = _file_relative(relative)
        key = self._key(rel)
        previous = ""
        before_hash = None
        if create:
            candidate = self.base / rel
            if candidate.exists() or candidate.is_symlink():
                raise WorkspaceError(409, "文件已存在", "exists")
            target = self._parent_for_create(rel)
        else:
            target = self._existing(rel)
            if target.is_symlink() or not target.is_file():
                raise WorkspaceError(404, "文件不存在或无权访问", "not_found")
            previous = target.read_text(encoding="utf-8")
            before_hash = content_hash(previous)
            if not expected_hash or expected_hash != before_hash:
                raise WorkspaceError(409, "文件已被修改，请先重新读取", "conflict")
        result = {
            "path": rel.as_posix(),
            "hash": content_hash(content),
            "before_hash": before_hash,
            "previous": None if create else previous,
            "diff": unified_diff(rel.as_posix(), previous, content),
            "created": create,
        }
        if before_commit is not None:
            before_commit(result)
        self._commit(target, content, key, previous if not create else None)
        return result

    def _parent_for_create(self, relative: Path) -> Path:
        if relative.parent in {Path("."), Path("")}:
            parent = self.base
        else:
            parent = self._existing(relative.parent)
        if parent.is_symlink() or not parent.is_dir():
            raise WorkspaceError(400, "父目录不存在", "bad_path")
        target = parent / relative.name
        if target.is_symlink():
            raise WorkspaceError(400, "拒绝符号链接", "symlink")
        return target

    def _commit(
        self, target: Path, content: str, key: str, previous: str | None
    ) -> None:
        if target.is_symlink():
            raise WorkspaceError(400, "拒绝符号链接", "symlink")
        size = len(content.encode("utf-8"))
        try:
            reservation = self.quota.reserve(self.tenant_id, self.user_id, key, size)
        except StorageQuotaExceeded as exc:
            raise WorkspaceError(413, "存储配额不足，文件未写入", "quota") from exc
        except StorageQuotaUnavailable as exc:
            raise WorkspaceError(
                503, "存储配额暂不可用，文件未写入", "quota_unavailable"
            ) from exc
        temporary = None
        replaced = False
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=".qmwrite-", dir=target.parent
            )
            temporary = Path(temp_name)
            with os.fdopen(descriptor, "wb") as output:
                output.write(content.encode("utf-8"))
            os.replace(temporary, target)
            replaced = True
            self.quota.settle(reservation, key, size)
        except Exception:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            if replaced:
                if previous is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_text(previous, encoding="utf-8")
            self.quota.release(reservation)
            raise
