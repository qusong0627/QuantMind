"""Unit tests for the migrated AI-IDE coding agent (WorkspaceFS, store, multi-market loop)."""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.services.engine.ai_ide_agent import loop as ai_loop
from backend.services.engine.ai_ide_agent.files import (
    WorkspaceError,
    WorkspaceFS,
    content_hash,
)
from backend.services.engine.ai_ide_agent.store import MemoryStore


class _NoopQuota:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def reserve(self, tenant_id: str, user_id: str, key: str, size: int) -> str:
        self.events.append(("reserve", key))
        return f"res-{len(self.events)}"

    def settle(self, reservation_id: str, key: str, size: int) -> None:
        self.events.append(("settle", key))

    def release(self, reservation_id: str) -> None:
        self.events.append(("release", reservation_id))

    def drop(self, tenant_id: str, user_id: str, key: str) -> None:
        self.events.append(("drop", key))


class AIIDEAgentTests(unittest.TestCase):
    def test_workspace_fs_crud_isolation_and_guards(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            quota = _NoopQuota()
            fs = WorkspaceFS("tenant-a", "user-1", "ws-1", root=root, quota=quota)

            created = fs.create_file("demo.py", "x = 1\n")
            self.assertEqual(created["path"], "demo.py")
            self.assertEqual(created["hash"], content_hash("x = 1\n"))

            loaded = fs.read_file("demo.py")
            self.assertEqual(loaded["content"], "x = 1\n")

            # Stale hash must be rejected with 409
            with self.assertRaises(WorkspaceError) as ctx:
                fs.write_file("demo.py", "x = 2\n", "bad-hash")
            self.assertEqual(ctx.exception.status_code, 409)

            # Unique patch succeeds and produces unified diff
            patched = fs.apply_patch("demo.py", "x = 1", "x = 42", loaded["hash"])
            self.assertIn("-x = 1", patched["diff"])
            self.assertIn("+x = 42", patched["diff"])
            self.assertEqual(fs.read_file("demo.py")["content"], "x = 42\n")

            # Path traversal and unsupported suffix are rejected
            for bad in ("../escape.py", ".env", "secret.pem", "run.sh"):
                with self.assertRaises(WorkspaceError) as err:
                    fs.create_file(bad, "test\n")
                self.assertEqual(err.exception.status_code, 400)

            # Symlinks are rejected
            (fs.base / "link.py").symlink_to(fs.base / "demo.py")
            with self.assertRaises(WorkspaceError) as sym_err:
                fs.list_dir("")
            self.assertEqual(sym_err.exception.code, "symlink")

    def test_system_prompt_supports_roles_and_multi_market(self) -> None:
        cn_prompt = ai_loop.system_prompt("quant_analyst", "CN")
        self.assertIn("600036.SH", cn_prompt)
        self.assertIn("000300.SH", cn_prompt)

        hk_prompt = ai_loop.system_prompt("bug_fixer", "HK")
        self.assertIn("港股", hk_prompt)
        self.assertIn("0700.HK", hk_prompt)
        self.assertIn("排错", hk_prompt)

        us_prompt = ai_loop.system_prompt("code_reviewer", "US")
        self.assertIn("美股", us_prompt)
        self.assertIn("AAPL", us_prompt)
        self.assertIn("代码审查", us_prompt)

        crypto_prompt = ai_loop.system_prompt("quant_analyst", "CRYPTO")
        self.assertIn("BTCUSDT", crypto_prompt)

    def test_run_turn_tool_loop_dirty_guard_and_undo(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            quota = _NoopQuota()
            store = MemoryStore()
            ws = store.ensure_workspace("t1", "u1")
            thread = store.ensure_thread("t1", "u1", ws["id"])
            fs = WorkspaceFS("t1", "u1", ws["id"], root=root, quota=quota)
            fs.create_file("strat.py", "topk = 10\n")

            seen_messages: list[list[dict]] = []
            round_idx = {"n": 0}

            async def fake_complete(messages, tools, on_delta=None):
                seen_messages.append(messages)
                round_idx["n"] += 1
                if round_idx["n"] == 1:
                    return {
                        "content": "",
                        "tool_calls": [
                            {"id": "c1", "name": "read_file", "arguments": {"path": "strat.py"}}
                        ],
                    }
                if round_idx["n"] == 2:
                    return {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "c2",
                                "name": "apply_patch",
                                "arguments": {
                                    "path": "strat.py",
                                    "search": "topk = 10",
                                    "replace": "topk = 20",
                                },
                            }
                        ],
                    }
                if on_delta:
                    on_delta("已修改 ")
                    on_delta("topk。")
                return {"content": "已修改 topk。", "tool_calls": []}

            async def _collect():
                events = []
                with patch.object(ai_loop, "recheck_session", return_value=None):
                    async for ev in ai_loop.run_turn(
                        store=store,
                        fs=fs,
                        tenant_id="t1",
                        user_id="u1",
                        jti="jti-1",
                        thread_id=thread["id"],
                        message="把 topk 改成 20",
                        role="quant_analyst",
                        market="HK",
                        editor_state={"mode": "local", "path": "strat.py", "dirty": False},
                        complete=fake_complete,
                    ):
                        events.append(ev)
                return events

            events = asyncio.run(_collect())

            self.assertIn("港股", seen_messages[0][0]["content"])
            self.assertEqual(fs.read_file("strat.py")["content"], "topk = 20\n")
            types = [e["type"] for e in events]
            self.assertIn("file", types)
            self.assertIn("tool", types)
            self.assertEqual(
                "".join(e["text"] for e in events if e["type"] == "delta"),
                "已修改 topk。",
            )

            # Undo restores previous content
            transcript = store.transcript("t1", "u1", thread["id"])
            undoable = [
                tool
                for msg in transcript
                for tool in msg["tools"]
                if tool.get("undoable")
            ]
            self.assertEqual(len(undoable), 1)
            ai_loop.undo_tool(fs, store, "t1", "u1", undoable[0]["id"])
            self.assertEqual(fs.read_file("strat.py")["content"], "topk = 10\n")

            # Dirty buffer blocks overwriting open file
            async def dirty_complete(_messages, _tools, on_delta=None):
                if on_delta is not None and len(seen_messages) == 3:
                    seen_messages.append([])
                    return {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "c3",
                                "name": "apply_patch",
                                "arguments": {
                                    "path": "strat.py",
                                    "search": "topk = 10",
                                    "replace": "topk = 99",
                                },
                            }
                        ],
                    }
                return {"content": "请先保存编辑器修改。", "tool_calls": []}

            async def _collect_dirty():
                events = []
                with patch.object(ai_loop, "recheck_session", return_value=None):
                    async for ev in ai_loop.run_turn(
                        store=store,
                        fs=fs,
                        tenant_id="t1",
                        user_id="u1",
                        jti="jti-1",
                        thread_id=thread["id"],
                        message="改成 99",
                        market="CN",
                        editor_state={
                            "mode": "local",
                            "path": "strat.py",
                            "dirty": True,
                            "buffer_hash": content_hash("unsaved edit"),
                        },
                        complete=dirty_complete,
                    ):
                        events.append(ev)
                return events

            dirty_events = asyncio.run(_collect_dirty())
            tool_events = [e["call"] for e in dirty_events if e["type"] == "tool"]
            self.assertEqual(tool_events[0]["status"], "error")
            self.assertEqual(tool_events[0]["error_code"], "dirty")
            self.assertEqual(fs.read_file("strat.py")["content"], "topk = 10\n")

    def test_default_complete_uses_user_profile_llm_config_first(self) -> None:
        from unittest.mock import AsyncMock

        from backend.services.engine.alpha_agent import llm_client

        profile_cfg = llm_client.LLMConfig(
            api_key="sk-user-profile-key",
            base_url="https://open.bigmodel.cn/api/paas/v4",
            model="glm-5.3",
            protocol="openai",
            headers={"X-Custom-Auth": "token-123"},
        )
        captured: dict = {}

        class _FakeResponse:
            status_code = 200
            headers = {"content-type": "application/json"}
            content = json.dumps(
                {
                    "choices": [
                        {"message": {"content": "来自个人中心配置", "tool_calls": []}}
                    ]
                }
            ).encode("utf-8")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aread(self):
                return self.content

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, headers=None, json=None):
                captured["method"] = method
                captured["url"] = url
                captured["headers"] = headers
                captured["json"] = json
                return _FakeResponse()

        async def _run():
            with (
                patch.object(
                    llm_client,
                    "fetch_profile_llm_config",
                    new=AsyncMock(return_value=profile_cfg),
                ) as mock_fetch,
                patch.object(ai_loop.httpx, "AsyncClient", _FakeClient),
            ):
                res = await ai_loop.default_complete(
                    [{"role": "user", "content": "hi"}],
                    ai_loop.TOOLS,
                    user_id="user-42",
                    tenant_id="tenant-9",
                )
                mock_fetch.assert_awaited_once_with("user-42", "tenant-9")
                return res

        result = asyncio.run(_run())
        self.assertEqual(result["content"], "来自个人中心配置")
        # 智谱 /v4 不应被错误补 /v1
        self.assertEqual(
            captured["url"], "https://open.bigmodel.cn/api/paas/v4/chat/completions"
        )
        self.assertEqual(captured["json"]["model"], "glm-5.3")
        self.assertEqual(
            captured["headers"]["Authorization"], "Bearer sk-user-profile-key"
        )
        self.assertEqual(captured["headers"]["X-Custom-Auth"], "token-123")

    def test_default_complete_supports_anthropic_protocol_and_missing_error(self) -> None:
        from unittest.mock import AsyncMock

        from backend.services.engine.alpha_agent import llm_client

        anthropic_cfg = llm_client.LLMConfig(
            api_key="sk-ant-key",
            base_url="https://api.deepseek.com/anthropic",
            model="deepseek-chat",
            protocol="anthropic",
            headers={},
        )
        captured: dict = {}

        class _FakeResp:
            status_code = 200

            def json(self):
                return {
                    "content": [
                        {"type": "text", "text": "先读取文件"},
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "read_file",
                            "input": {"path": "strat.py"},
                        },
                    ]
                }

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                captured["url"] = url
                captured["headers"] = headers
                captured["json"] = json
                return _FakeResp()

        async def _run_anthropic():
            with (
                patch.object(
                    llm_client,
                    "fetch_profile_llm_config",
                    new=AsyncMock(return_value=anthropic_cfg),
                ),
                patch.object(ai_loop.httpx, "AsyncClient", _FakeClient),
            ):
                return await ai_loop.default_complete(
                    [
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": "看下 strat.py"},
                    ],
                    ai_loop.TOOLS,
                    user_id="user-1",
                    tenant_id="default",
                )

        res = asyncio.run(_run_anthropic())
        self.assertEqual(captured["url"], "https://api.deepseek.com/anthropic/v1/messages")
        self.assertEqual(captured["json"]["system"], "sys")
        self.assertEqual(res["content"], "先读取文件")
        self.assertEqual(len(res["tool_calls"]), 1)
        self.assertEqual(res["tool_calls"][0]["name"], "read_file")
        self.assertEqual(res["tool_calls"][0]["arguments"], {"path": "strat.py"})

        async def _run_unconfigured():
            with patch.object(
                ai_loop,
                "resolve_effective_llm_config",
                new=AsyncMock(return_value=(None, "none")),
            ):
                await ai_loop.default_complete(
                    [{"role": "user", "content": "hi"}],
                    ai_loop.TOOLS,
                    user_id="user-1",
                )

        with self.assertRaises(WorkspaceError) as ctx:
            asyncio.run(_run_unconfigured())
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("个人中心", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
