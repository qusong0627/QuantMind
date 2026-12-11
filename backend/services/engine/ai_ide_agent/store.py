"""Durable agent threads. Every read and write filters tenant_id and user_id."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text

from backend.shared.utc_datetime import utc_now


class MemoryStore:
    """Process-local store used by tests and as the behavior reference."""

    def __init__(self) -> None:
        self.workspaces: dict[tuple[str, str], str] = {}
        self.threads: dict[str, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self.tools: list[dict[str, Any]] = []
        self._tool_id = 1

    def ensure_workspace(self, tenant_id: str, user_id: str) -> dict[str, str]:
        key = (tenant_id, user_id)
        workspace_id = self.workspaces.setdefault(key, uuid.uuid4().hex)
        return {"id": workspace_id, "tenant_id": tenant_id, "user_id": user_id}

    def ensure_thread(
        self, tenant_id: str, user_id: str, workspace_id: str
    ) -> dict[str, Any]:
        for thread in reversed(list(self.threads.values())):
            if (
                thread["tenant_id"] == tenant_id
                and thread["user_id"] == user_id
                and thread["workspace_id"] == workspace_id
            ):
                return dict(thread)
        return self.create_thread(tenant_id, user_id, workspace_id)

    def create_thread(
        self, tenant_id: str, user_id: str, workspace_id: str
    ) -> dict[str, Any]:
        if self.workspaces.get((tenant_id, user_id)) != workspace_id:
            raise KeyError("workspace")
        thread = {
            "id": uuid.uuid4().hex,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace_id": workspace_id,
            "title": "默认对话",
        }
        self.threads[thread["id"]] = thread
        return dict(thread)

    def get_thread(
        self, tenant_id: str, user_id: str, thread_id: str
    ) -> dict[str, Any] | None:
        thread = self.threads.get(thread_id)
        if (
            thread is None
            or thread["tenant_id"] != tenant_id
            or thread["user_id"] != user_id
        ):
            return None
        return dict(thread)

    def append_message(
        self, tenant_id: str, user_id: str, thread_id: str, role: str, content: str
    ) -> int:
        if self.get_thread(tenant_id, user_id, thread_id) is None:
            raise KeyError("thread")
        seq = 1 + max(
            (
                item["seq"]
                for item in self.messages
                if item["thread_id"] == thread_id
                and item["tenant_id"] == tenant_id
                and item["user_id"] == user_id
            ),
            default=0,
        )
        self.messages.append(
            {
                "thread_id": thread_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "seq": seq,
                "role": role,
                "content": content,
            }
        )
        if role == "user" and content.strip():
            thread = self.threads[thread_id]
            if thread["title"] == "默认对话":
                thread["title"] = content.strip()[:40]
        return seq

    def append_tool(
        self,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        message_seq: int,
        payload: dict,
    ) -> int:
        if self.get_thread(tenant_id, user_id, thread_id) is None:
            raise KeyError("thread")
        tool_id = self._tool_id
        self._tool_id += 1
        self.tools.append(
            {
                "id": tool_id,
                "thread_id": thread_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "message_seq": message_seq,
                "undone": False,
                **payload,
            }
        )
        return tool_id

    def transcript(
        self, tenant_id: str, user_id: str, thread_id: str
    ) -> list[dict[str, Any]]:
        if self.get_thread(tenant_id, user_id, thread_id) is None:
            return []
        tools_by_seq: dict[int, list[dict]] = {}
        for tool in self.tools:
            if (
                tool["thread_id"] == thread_id
                and tool["tenant_id"] == tenant_id
                and tool["user_id"] == user_id
            ):
                tools_by_seq.setdefault(tool["message_seq"], []).append(
                    _public_tool(tool)
                )
        return [
            {
                "seq": item["seq"],
                "role": item["role"],
                "content": item["content"],
                "tools": tools_by_seq.get(item["seq"], []),
            }
            for item in self.messages
            if item["thread_id"] == thread_id
            and item["tenant_id"] == tenant_id
            and item["user_id"] == user_id
        ]

    def get_tool(
        self, tenant_id: str, user_id: str, tool_id: int
    ) -> dict[str, Any] | None:
        for tool in self.tools:
            if (
                tool["id"] == tool_id
                and tool["tenant_id"] == tenant_id
                and tool["user_id"] == user_id
            ):
                return dict(tool)
        return None

    def pending_tools(self, tenant_id: str, user_id: str) -> list[dict[str, Any]]:
        return [
            dict(item)
            for item in self.tools
            if item["tenant_id"] == tenant_id
            and item["user_id"] == user_id
            and item["status"] == "pending"
        ]

    def finish_pending(
        self, tenant_id: str, user_id: str, tool_id: int, status: str
    ) -> None:
        for item in self.tools:
            if (
                item["id"] == tool_id
                and item["tenant_id"] == tenant_id
                and item["user_id"] == user_id
                and item["status"] == "pending"
            ):
                item["status"] = status
                return

    def mark_undone(self, tenant_id: str, user_id: str, tool_id: int) -> None:
        tool = self.get_tool(tenant_id, user_id, tool_id)
        if tool is None:
            raise KeyError("tool")
        for item in self.tools:
            if item["id"] == tool_id:
                item["undone"] = True


def _public_tool(tool: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": tool["id"],
        "name": tool.get("tool_name"),
        "path": tool.get("relative_path"),
        "status": tool.get("status"),
        "error_code": tool.get("error_code"),
        "diff": tool.get("diff_text") or "",
        "undoable": bool(
            tool.get("status") == "ok"
            and not tool.get("undone")
            and tool.get("undo_content") is not None
        ),
    }


class PostgresStore:
    def ensure_workspace(self, tenant_id: str, user_id: str) -> dict[str, str]:
        with _session() as session:
            row = session.execute(
                text(
                    "INSERT INTO public.ai_ide_workspaces "
                    "(id, tenant_id, user_id, created_at, updated_at) "
                    "VALUES (:id, :tenant, :user, :now, :now) "
                    "ON CONFLICT (tenant_id, user_id) DO UPDATE "
                    "SET tenant_id=EXCLUDED.tenant_id RETURNING id"
                ),
                {
                    "id": uuid.uuid4().hex,
                    "tenant": tenant_id,
                    "user": user_id,
                    "now": utc_now(),
                },
            ).first()
            return {"id": str(row[0]), "tenant_id": tenant_id, "user_id": user_id}

    def ensure_thread(
        self, tenant_id: str, user_id: str, workspace_id: str
    ) -> dict[str, Any]:
        with _session() as session:
            owned = session.execute(
                text(
                    "SELECT id FROM public.ai_ide_workspaces WHERE id=:id "
                    "AND tenant_id=:tenant AND user_id=:user FOR UPDATE"
                ),
                {"id": workspace_id, "tenant": tenant_id, "user": user_id},
            ).first()
            if owned is None:
                raise KeyError("workspace")
            row = session.execute(
                text(
                    "SELECT id, title FROM public.ai_ide_threads "
                    "WHERE tenant_id=:tenant AND user_id=:user "
                    "AND workspace_id=:workspace "
                    "ORDER BY updated_at DESC LIMIT 1"
                ),
                {
                    "tenant": tenant_id,
                    "user": user_id,
                    "workspace": workspace_id,
                },
            ).first()
            if row:
                return {
                    "id": str(row[0]),
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "workspace_id": workspace_id,
                    "title": row[1],
                }
            thread_id = uuid.uuid4().hex
            now = utc_now()
            session.execute(
                text(
                    "INSERT INTO public.ai_ide_threads "
                    "(id, tenant_id, user_id, workspace_id, title, created_at, updated_at) "
                    "VALUES (:id, :tenant, :user, :workspace, :title, :now, :now)"
                ),
                {
                    "id": thread_id,
                    "tenant": tenant_id,
                    "user": user_id,
                    "workspace": workspace_id,
                    "title": "默认对话",
                    "now": now,
                },
            )
            return {
                "id": thread_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "workspace_id": workspace_id,
                "title": "默认对话",
            }

    def create_thread(
        self, tenant_id: str, user_id: str, workspace_id: str
    ) -> dict[str, Any]:
        with _session() as session:
            owned = session.execute(
                text(
                    "SELECT id FROM public.ai_ide_workspaces WHERE id=:id "
                    "AND tenant_id=:tenant AND user_id=:user FOR UPDATE"
                ),
                {"id": workspace_id, "tenant": tenant_id, "user": user_id},
            ).first()
            if owned is None:
                raise KeyError("workspace")
            thread_id = uuid.uuid4().hex
            session.execute(
                text(
                    "INSERT INTO public.ai_ide_threads "
                    "(id, tenant_id, user_id, workspace_id, title, created_at, updated_at) "
                    "VALUES (:id, :tenant, :user, :workspace, :title, :now, :now)"
                ),
                {
                    "id": thread_id,
                    "tenant": tenant_id,
                    "user": user_id,
                    "workspace": workspace_id,
                    "title": "默认对话",
                    "now": utc_now(),
                },
            )
            return {
                "id": thread_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "workspace_id": workspace_id,
                "title": "默认对话",
            }

    def get_thread(
        self, tenant_id: str, user_id: str, thread_id: str
    ) -> dict[str, Any] | None:
        with _session() as session:
            row = session.execute(
                text(
                    "SELECT id, workspace_id, title FROM public.ai_ide_threads "
                    "WHERE id=:id AND tenant_id=:tenant AND user_id=:user"
                ),
                {"id": thread_id, "tenant": tenant_id, "user": user_id},
            ).first()
            if row is None:
                return None
            return {
                "id": str(row[0]),
                "tenant_id": tenant_id,
                "user_id": user_id,
                "workspace_id": str(row[1]),
                "title": row[2],
            }

    def append_message(
        self, tenant_id: str, user_id: str, thread_id: str, role: str, content: str
    ) -> int:
        with _session() as session:
            owned = session.execute(
                text(
                    "SELECT id FROM public.ai_ide_threads "
                    "WHERE id=:id AND tenant_id=:tenant AND user_id=:user FOR UPDATE"
                ),
                {"id": thread_id, "tenant": tenant_id, "user": user_id},
            ).first()
            if owned is None:
                raise KeyError("thread")
            seq = session.execute(
                text(
                    "SELECT COALESCE(MAX(seq), 0) + 1 FROM public.ai_ide_messages "
                    "WHERE thread_id=:id AND tenant_id=:tenant AND user_id=:user"
                ),
                {"id": thread_id, "tenant": tenant_id, "user": user_id},
            ).scalar_one()
            session.execute(
                text(
                    "INSERT INTO public.ai_ide_messages "
                    "(thread_id, tenant_id, user_id, seq, role, content, created_at) "
                    "VALUES (:thread, :tenant, :user, :seq, :role, :content, :now)"
                ),
                {
                    "thread": thread_id,
                    "tenant": tenant_id,
                    "user": user_id,
                    "seq": seq,
                    "role": role,
                    "content": content,
                    "now": utc_now(),
                },
            )
            if role == "user" and content.strip():
                session.execute(
                    text(
                        "UPDATE public.ai_ide_threads SET title=:title, updated_at=:now "
                        "WHERE id=:id AND tenant_id=:tenant AND user_id=:user "
                        "AND title='默认对话'"
                    ),
                    {
                        "title": content.strip()[:40],
                        "now": utc_now(),
                        "id": thread_id,
                        "tenant": tenant_id,
                        "user": user_id,
                    },
                )
            return int(seq)

    def append_tool(
        self,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        message_seq: int,
        payload: dict,
    ) -> int:
        with _session() as session:
            row = session.execute(
                text(
                    "INSERT INTO public.ai_ide_tool_calls ("
                    "thread_id, tenant_id, user_id, message_seq, tool_name, "
                    "args_summary, relative_path, before_hash, after_hash, status, "
                    "error_code, diff_text, undo_content, undone, created_at"
                    ") VALUES ("
                    ":thread, :tenant, :user, :seq, :name, :args, :path, :before, "
                    ":after, :status, :error, :diff, :undo, FALSE, :now"
                    ") RETURNING id"
                ),
                {
                    "thread": thread_id,
                    "tenant": tenant_id,
                    "user": user_id,
                    "seq": message_seq,
                    "name": payload.get("tool_name"),
                    "args": payload.get("args_summary") or "",
                    "path": payload.get("relative_path"),
                    "before": payload.get("before_hash"),
                    "after": payload.get("after_hash"),
                    "status": payload.get("status"),
                    "error": payload.get("error_code"),
                    "diff": payload.get("diff_text"),
                    "undo": payload.get("undo_content"),
                    "now": utc_now(),
                },
            ).first()
            return int(row[0])

    def transcript(
        self, tenant_id: str, user_id: str, thread_id: str
    ) -> list[dict[str, Any]]:
        if self.get_thread(tenant_id, user_id, thread_id) is None:
            return []
        with _session() as session:
            messages = session.execute(
                text(
                    "SELECT seq, role, content FROM public.ai_ide_messages "
                    "WHERE thread_id=:thread AND tenant_id=:tenant AND user_id=:user "
                    "ORDER BY seq"
                ),
                {"thread": thread_id, "tenant": tenant_id, "user": user_id},
            ).all()
            tools = session.execute(
                text(
                    "SELECT id, message_seq, tool_name, relative_path, status, "
                    "diff_text, undone, undo_content, error_code FROM public.ai_ide_tool_calls "
                    "WHERE thread_id=:thread AND tenant_id=:tenant AND user_id=:user "
                    "ORDER BY id"
                ),
                {"thread": thread_id, "tenant": tenant_id, "user": user_id},
            ).all()
        grouped: dict[int, list[dict]] = {}
        for tool in tools:
            grouped.setdefault(int(tool[1]), []).append(
                _public_tool(
                    {
                        "id": int(tool[0]),
                        "tool_name": tool[2],
                        "relative_path": tool[3],
                        "status": tool[4],
                        "diff_text": tool[5],
                        "undone": tool[6],
                        "undo_content": tool[7],
                        "error_code": tool[8],
                    }
                )
            )
        return [
            {
                "seq": int(item[0]),
                "role": item[1],
                "content": item[2],
                "tools": grouped.get(int(item[0]), []),
            }
            for item in messages
        ]

    def get_tool(
        self, tenant_id: str, user_id: str, tool_id: int
    ) -> dict[str, Any] | None:
        with _session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT id, thread_id, message_seq, tool_name, relative_path, "
                        "before_hash, after_hash, status, diff_text, undo_content, undone "
                        "FROM public.ai_ide_tool_calls "
                        "WHERE id=:id AND tenant_id=:tenant AND user_id=:user"
                    ),
                    {"id": tool_id, "tenant": tenant_id, "user": user_id},
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            return dict(row)

    def pending_tools(self, tenant_id: str, user_id: str) -> list[dict[str, Any]]:
        with _session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT id, tool_name, relative_path, before_hash, after_hash "
                        "FROM public.ai_ide_tool_calls WHERE tenant_id=:tenant "
                        "AND user_id=:user AND status='pending' ORDER BY id"
                    ),
                    {"tenant": tenant_id, "user": user_id},
                )
                .mappings()
                .all()
            )
            return [dict(row) for row in rows]

    def finish_pending(
        self, tenant_id: str, user_id: str, tool_id: int, status: str
    ) -> None:
        if status not in {"ok", "error"}:
            raise ValueError("invalid tool status")
        with _session() as session:
            session.execute(
                text(
                    "UPDATE public.ai_ide_tool_calls SET status=:status "
                    "WHERE id=:id AND tenant_id=:tenant AND user_id=:user "
                    "AND status='pending'"
                ),
                {"status": status, "id": tool_id, "tenant": tenant_id, "user": user_id},
            )

    def mark_undone(self, tenant_id: str, user_id: str, tool_id: int) -> None:
        with _session() as session:
            updated = session.execute(
                text(
                    "UPDATE public.ai_ide_tool_calls SET undone=TRUE "
                    "WHERE id=:id AND tenant_id=:tenant AND user_id=:user "
                    "RETURNING id"
                ),
                {"id": tool_id, "tenant": tenant_id, "user": user_id},
            ).first()
            if updated is None:
                raise KeyError("tool")


def _session():
    from backend.shared.strategy_storage import get_db

    return get_db()
