-- AI-IDE coding agent. One workspace per (tenant_id, user_id).
-- Threads, messages and tool traces carry both owner columns.
-- Idempotent and free of percent signs so startup replay stays safe.

CREATE TABLE IF NOT EXISTS public.ai_ide_workspaces (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ai_ide_workspaces_owner_unique UNIQUE (tenant_id, user_id)
);

CREATE TABLE IF NOT EXISTS public.ai_ide_threads (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ai_ide_threads_owner_idx
    ON public.ai_ide_threads (tenant_id, user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS public.ai_ide_messages (
    id BIGSERIAL PRIMARY KEY,
    thread_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ai_ide_messages_thread_seq UNIQUE (thread_id, seq)
);

CREATE INDEX IF NOT EXISTS ai_ide_messages_owner_idx
    ON public.ai_ide_messages (tenant_id, user_id, thread_id, seq);

CREATE TABLE IF NOT EXISTS public.ai_ide_tool_calls (
    id BIGSERIAL PRIMARY KEY,
    thread_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    message_seq INTEGER NOT NULL,
    tool_name TEXT NOT NULL,
    args_summary TEXT NOT NULL DEFAULT '',
    relative_path TEXT,
    before_hash TEXT,
    after_hash TEXT,
    status TEXT NOT NULL,
    error_code TEXT,
    diff_text TEXT,
    undo_content TEXT,
    undone BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ai_ide_tool_calls_owner_idx
    ON public.ai_ide_tool_calls (tenant_id, user_id, thread_id, id);
