"""HTTP surface for the AI-IDE coding agent. Identity comes from the session."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from backend.services.engine.ai_ide_agent.files import (
    FileLock,
    WorkspaceError,
    WorkspaceFS,
    workspace_root,
)
from backend.services.engine.ai_ide_agent.loop import (
    default_complete,
    recheck_session,
    reconcile_pending_tools,
    run_turn,
    undo_tool,
)
from backend.services.engine.ai_ide_agent.store import PostgresStore
from backend.services.engine.auth_context import get_authenticated_identity
from backend.shared.session_validation import AuthRejected
from backend.shared.sse_guard import guard_sse, identity_from_request

router = APIRouter()

_store: Any = None
_root = None
_quota: Any = None
_complete = default_complete


class EditorState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str | None = None
    dirty: bool = False
    buffer_hash: str | None = None
    mode: str | None = None


class TurnRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: str
    thread_id: str | None = None
    role: str | None = None
    market: str | None = "CN"
    editor_state: EditorState | None = None


class WriteRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str
    content: str
    expected_hash: str | None = None


class ApplyRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str
    search: str
    replace: str
    expected_hash: str


class CreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str
    content: str | None = None


class UndoRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tool_id: int


def configure_agent(
    *, store: Any | None = None, root=None, quota: Any = None, complete=None
) -> None:
    global _store, _root, _quota, _complete
    _store = store
    _root = root
    _quota = quota
    if complete is not None:
        _complete = complete


def _bound_store():
    return _store if _store is not None else PostgresStore()


def _fs(tenant_id: str, user_id: str, workspace_id: str) -> WorkspaceFS:
    try:
        fs = WorkspaceFS(
            tenant_id,
            user_id,
            workspace_id,
            root=_root if _root is not None else workspace_root(),
            quota=_quota,
        )
        fs.reconcile_pending = lambda: reconcile_pending_tools(
            fs, _bound_store(), tenant_id, user_id
        )
        with FileLock(str(fs.base / ".qm.lock")):
            fs.reconcile_pending()
        return fs
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="身份无效") from exc
    except WorkspaceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _identity(request: Request) -> tuple[str, str, str]:
    user_id, tenant_id = get_authenticated_identity(request)
    user = getattr(request.state, "user", None) or {}
    return user_id, tenant_id, str(user.get("jti") or "")


def _workspace(tenant_id: str, user_id: str) -> tuple[Any, dict]:
    store = _bound_store()
    try:
        workspace = store.ensure_workspace(tenant_id, user_id)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="身份无效") from exc
    return store, workspace


def _http(exc: WorkspaceError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get("/bootstrap")
async def bootstrap(request: Request):
    user_id, tenant_id, jti = _identity(request)
    try:
        await recheck_session(user_id, tenant_id, jti)
    except AuthRejected as exc:
        raise HTTPException(status_code=401, detail="登录已失效") from exc
    store, workspace = _workspace(tenant_id, user_id)
    thread = store.ensure_thread(tenant_id, user_id, workspace["id"])
    _fs(tenant_id, user_id, workspace["id"])
    return {
        "workspace_id": workspace["id"],
        "thread_id": thread["id"],
        "messages": store.transcript(tenant_id, user_id, thread["id"]),
    }


@router.post("/threads")
async def new_thread(request: Request):
    user_id, tenant_id, jti = _identity(request)
    try:
        await recheck_session(user_id, tenant_id, jti)
    except AuthRejected as exc:
        raise HTTPException(status_code=401, detail="登录已失效") from exc
    store, workspace = _workspace(tenant_id, user_id)
    thread = store.create_thread(tenant_id, user_id, workspace["id"])
    return {"thread_id": thread["id"], "messages": []}


@router.get("/files")
async def list_files(request: Request, path: str = ""):
    user_id, tenant_id, jti = _identity(request)
    try:
        await recheck_session(user_id, tenant_id, jti)
    except AuthRejected as exc:
        raise HTTPException(status_code=401, detail="登录已失效") from exc
    _store_obj, workspace = _workspace(tenant_id, user_id)
    try:
        return {"items": _fs(tenant_id, user_id, workspace["id"]).list_dir(path)}
    except WorkspaceError as exc:
        raise _http(exc) from exc


@router.get("/file")
async def read_file(request: Request, path: str):
    user_id, tenant_id, jti = _identity(request)
    try:
        await recheck_session(user_id, tenant_id, jti)
    except AuthRejected as exc:
        raise HTTPException(status_code=401, detail="登录已失效") from exc
    _store_obj, workspace = _workspace(tenant_id, user_id)
    try:
        return _fs(tenant_id, user_id, workspace["id"]).read_file(path)
    except WorkspaceError as exc:
        raise _http(exc) from exc


@router.post("/files")
async def create_file(request: Request, item: CreateRequest):
    user_id, tenant_id, jti = _identity(request)
    try:
        await recheck_session(user_id, tenant_id, jti)
    except AuthRejected as exc:
        raise HTTPException(status_code=401, detail="登录已失效") from exc
    _store_obj, workspace = _workspace(tenant_id, user_id)
    content = item.content if item.content is not None else "# New Strategy\n"
    try:
        written = _fs(tenant_id, user_id, workspace["id"]).create_file(
            item.path, content
        )
    except WorkspaceError as exc:
        raise _http(exc) from exc
    return written


@router.post("/files/write")
async def write_file(request: Request, item: WriteRequest):
    user_id, tenant_id, jti = _identity(request)
    try:
        await recheck_session(user_id, tenant_id, jti)
    except AuthRejected as exc:
        raise HTTPException(status_code=401, detail="登录已失效") from exc
    _store_obj, workspace = _workspace(tenant_id, user_id)
    try:
        written = _fs(tenant_id, user_id, workspace["id"]).write_file(
            item.path, item.content, item.expected_hash or ""
        )
    except WorkspaceError as exc:
        raise _http(exc) from exc
    return written


@router.post("/apply")
async def apply_patch(request: Request, item: ApplyRequest):
    user_id, tenant_id, jti = _identity(request)
    try:
        await recheck_session(user_id, tenant_id, jti)
    except AuthRejected as exc:
        raise HTTPException(status_code=401, detail="登录已失效") from exc
    _store_obj, workspace = _workspace(tenant_id, user_id)
    try:
        written = _fs(tenant_id, user_id, workspace["id"]).apply_patch(
            item.path, item.search, item.replace, item.expected_hash
        )
    except WorkspaceError as exc:
        raise _http(exc) from exc
    saved = _fs(tenant_id, user_id, workspace["id"]).read_file(written["path"])
    return {"content": saved["content"], **written}


@router.post("/undo")
async def undo(request: Request, item: UndoRequest):
    user_id, tenant_id, jti = _identity(request)
    try:
        await recheck_session(user_id, tenant_id, jti)
    except AuthRejected as exc:
        raise HTTPException(status_code=401, detail="登录已失效") from exc
    store, workspace = _workspace(tenant_id, user_id)
    fs = _fs(tenant_id, user_id, workspace["id"])
    try:
        result = undo_tool(fs, store, tenant_id, user_id, item.tool_id)
    except WorkspaceError as exc:
        raise _http(exc) from exc
    content = ""
    if result.get("hash"):
        content = fs.read_file(result["path"])["content"]
    return {"content": content, **result}


@router.post("/turns")
async def turns(request: Request, item: TurnRequest):
    user_id, tenant_id, jti = _identity(request)
    if not item.message.strip():
        raise HTTPException(status_code=400, detail="消息不能为空")
    try:
        await recheck_session(user_id, tenant_id, jti)
    except AuthRejected as exc:
        raise HTTPException(status_code=401, detail="登录已失效") from exc
    store, workspace = _workspace(tenant_id, user_id)
    thread = store.ensure_thread(tenant_id, user_id, workspace["id"])
    if item.thread_id and item.thread_id != thread["id"]:
        owned = store.get_thread(tenant_id, user_id, item.thread_id)
        if owned is None:
            raise HTTPException(status_code=404, detail="对话不存在")
        thread = owned
    fs = _fs(tenant_id, user_id, workspace["id"])

    async def events() -> AsyncIterator[str]:
        try:
            async for event in run_turn(
                store=store,
                fs=fs,
                tenant_id=tenant_id,
                user_id=user_id,
                jti=jti,
                thread_id=thread["id"],
                message=item.message,
                role=item.role or "",
                market=item.market or "CN",
                editor_state=item.editor_state.model_dump()
                if item.editor_state
                else None,
                complete=_complete,
            ):
                payload = json.dumps(event, ensure_ascii=False)
                yield f"data: {payload}\n\n"
        except WorkspaceError as exc:
            payload = json.dumps(
                {"type": "error", "message": str(exc), "code": exc.code},
                ensure_ascii=False,
            )
            yield f"data: {payload}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        guard_sse(identity_from_request(request), events()),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )
