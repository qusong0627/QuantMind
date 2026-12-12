"""One user turn: call the global LLM and run jailed workspace tools."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx

from backend.services.engine.ai_ide_agent.files import (
    WorkspaceError,
    WorkspaceFS,
    _file_relative,
)
from backend.services.engine.alpha_agent.llm_client import (
    LLMConfig,
    openai_chat_url,
    resolve_effective_llm_config,
)
from backend.shared.session_validation import AuthRejected, enforce_session_identity
from backend.shared.user_code_ast import ALLOWED_MODULES, BANNED_CALLS

MAX_ROUNDS = 6
# 单次对话轮次的整体时限（秒）。流式响应的 read 超时是「两个分片之间」的空闲上限，
# 因此长回答不会再被总时长掐断；该值只用来兜住上游完全卡死的情况。
LLM_TIMEOUT_SECONDS = float(os.getenv("AI_IDE_LLM_TIMEOUT_SECONDS", "300"))
LLM_CONNECT_TIMEOUT_SECONDS = float(
    os.getenv("AI_IDE_LLM_CONNECT_TIMEOUT_SECONDS", "15")
)
# 网关明确拒绝流式请求时退回一次性请求，避免整轮对话直接失败。
_STREAM_REJECTED_STATUS = frozenset({400, 404, 415, 422, 501})
logger = logging.getLogger(__name__)
_SECRET_ENV = (
    "DEEPSEEK_API_KEY",
    "AI_IDE_LLM_API_KEY",
    "AI_IDE_API_KEY",
    "OPENAI_API_KEY",
    "QM_INTERNAL_TOKEN",
    "DATABASE_URL",
    "JWT_SECRET_KEY",
    "SECRET_KEY",
)

# 开源版保留多市场上下文：按当前所选市场适配代码、交易制度与基准指数口径
MARKET_CONTEXT: dict[str, str] = {
    "CN": (
        "当前市场为 A 股（CN）。标的符号统一后缀式（600036.SH / 000001.SZ / 830001.BJ），"
        "仅在进出 Qlib 层边界时经 StockCodeUtil.to_qlib() 转为全小写（如 sh600036）。"
        "回转交易 T+1，最小交易单位 100 股整手；涨跌停主板 ±10%、创业板/科创板 ±20%、北交所 ±30%。"
        "默认基准指数 000300.SH。"
    ),
    "HK": (
        "当前市场为港股（HK）。标的符号为 4 位数字+.HK（如 0700.HK / 0001.HK）。"
        "回转交易 T+0，无涨跌停限制，最小单位按个股 board lot，货币 HKD。默认基准指数 HSI。"
    ),
    "US": (
        "当前市场为美股（US）。标的符号为纯字母 ticker（如 AAPL / MSFT / NVDA）。"
        "回转交易 T+0，最小交易单位 1 股，无涨跌停限制，货币 USD。默认基准指数 SPX。"
    ),
    "FUTURES": (
        "当前市场为期货/贵金属（FUTURES）。标的符号如 RB0.CN（内盘）、CL.FUT（外盘）、Au99.99（上金所）。"
        "回转交易 T+0，交易单位为合约手数，保证金交易。"
    ),
    "CRYPTO": (
        "当前市场为加密货币（CRYPTO）。标的符号如 BTCUSDT / ETHUSDT（计价 USDT）。"
        "回转交易 T+0，7×24 小时交易，无涨跌停，最小量纲为币数。"
    ),
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "列出当前用户项目中的文件。path 为空表示项目根。",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "按字符偏移分段读取项目文本文件。根据 next_offset 继续读取；覆盖整文件前必须读取所有分段。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search",
            "description": "在当前用户项目内搜索文本。",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_file",
            "description": "在项目中新建文本文件，不能覆盖已有文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "覆盖已读过的项目文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_patch",
            "description": "对已读文件做一次唯一匹配的查找替换。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "search": {"type": "string"},
                    "replace": {"type": "string"},
                },
                "required": ["path", "search", "replace"],
            },
        },
    },
]


def redact(text: str) -> str:
    cleaned = text
    for name in _SECRET_ENV:
        value = os.getenv(name) or ""
        if len(value) >= 6:
            cleaned = cleaned.replace(value, "***")
    return cleaned


def system_prompt(role: str, market: str = "CN") -> str:
    role_line = {
        "bug_fixer": "当前角色偏重排错。",
        "code_reviewer": "当前角色偏重代码审查。",
    }.get(role, "当前角色是量化策略助手。")
    market_key = str(market or "CN").strip().upper() or "CN"
    market_line = MARKET_CONTEXT.get(market_key, MARKET_CONTEXT["CN"])
    return (
        "你是 AI-IDE 的编码助手，只操作当前登录用户的项目文件。\n"
        f"{role_line}\n"
        f"{market_line}\n"
        "用 list_dir、read_file、search 了解项目。修改已有文件前必须 read_file。"
        "用 create_file、write_file 或 apply_patch 把改动写入项目。\n"
        "不能删除、重命名、运行或回测。路径必须是项目内相对路径。\n"
        "项目是当前用户的私有工作区，不是 QuantMind 平台源码仓库；"
        "不要猜测或探索 backend 等平台目录，也不要把策略标题当作文件路径。"
        "先查看项目根目录，使用列表中实际返回的文件路径；"
        "找不到目标或无法确定目标时，说明情况并请用户提供项目文件路径。\n"
        "编写或修改策略代码时必须遵守 AST 安全检查：仅可导入这些顶层模块："
        + ", ".join(sorted(ALLOWED_MODULES))
        + "；禁止相对导入、星号导入和直接导入 backend。禁止调用："
        + ", ".join(sorted(BANNED_CALLS))
        + "。不要使用 getattr()；固定属性直接访问，字典用 .get()，保留原有默认值语义。"
        "模型驱动策略通过 get_strategy_config() 或 STRATEGY_CONFIG 的 class 和 "
        "module_path 字符串指定平台类，不要直接导入。\n"
        "系统模板只读。只有用户明确要求基于模板新建时，才把模板写进项目。\n"
        "使用简体中文，先给结论。"
    )


async def recheck_session(user_id: str, tenant_id: str, jti: str) -> None:
    if not jti:
        raise AuthRejected("missing_jti")
    await enforce_session_identity(
        {"sub": user_id, "tenant_id": tenant_id, "jti": jti, "type": "access"},
        source="ai_ide_agent",
    )


def _llm_timeout() -> httpx.Timeout:
    return httpx.Timeout(
        connect=LLM_CONNECT_TIMEOUT_SECONDS,
        read=LLM_TIMEOUT_SECONDS,
        write=LLM_TIMEOUT_SECONDS,
        pool=LLM_CONNECT_TIMEOUT_SECONDS,
    )


def _parse_tool_calls(raw_calls: list[dict] | None) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for call in raw_calls or []:
        function = call.get("function") or {}
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except json.JSONDecodeError:
            arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        parsed.append(
            {
                "id": str(call.get("id") or function.get("name") or "tool"),
                "name": str(function.get("name") or ""),
                "arguments": arguments,
            }
        )
    return parsed


def _new_tool_slot() -> dict[str, str]:
    return {"id": "", "name": "", "arguments": ""}


def _merge_tool_delta(slots: list[dict[str, str]], raw: dict) -> None:
    """按 index 归并增量工具调用；部分网关省略 index，退化为按 id 归并。"""
    function = raw.get("function") or {}
    call_id = str(raw.get("id") or "")
    index = raw.get("index")
    slot: dict[str, str] | None = None
    if isinstance(index, int) and index >= 0:
        while len(slots) <= index:
            slots.append(_new_tool_slot())
        slot = slots[index]
    elif call_id:
        for candidate in slots:
            if candidate["id"] == call_id:
                slot = candidate
                break
        if slot is None:
            slot = _new_tool_slot()
            slots.append(slot)
    elif slots:
        slot = slots[-1]
    else:
        slot = _new_tool_slot()
        slots.append(slot)
    if call_id:
        slot["id"] = call_id
    if function.get("name"):
        slot["name"] = str(function["name"])
    if function.get("arguments"):
        slot["arguments"] += str(function["arguments"])


def _assemble_tool_calls(slots: list[dict[str, str]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for slot in slots:
        if not slot["name"]:
            continue
        try:
            arguments = json.loads(slot["arguments"] or "{}")
        except json.JSONDecodeError:
            arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        calls.append(
            {
                "id": slot["id"] or slot["name"],
                "name": slot["name"],
                "arguments": arguments,
            }
        )
    return calls


def _non_stream_result(
    body: bytes, on_delta: Callable[[str], None] | None
) -> dict[str, Any]:
    """网关忽略 stream=true 时按普通 JSON 响应兜底解析。"""
    try:
        message = json.loads(body)["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise WorkspaceError(502, "AI 服务返回了无法解析的响应。", "llm") from exc
    content = message.get("content") or ""
    if content and on_delta:
        on_delta(content)
    return {
        "content": content,
        "tool_calls": _parse_tool_calls(message.get("tool_calls")),
    }


async def _post_non_stream(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    on_delta: Callable[[str], None] | None,
) -> dict[str, Any]:
    """网关不接受 stream=true 时退回普通请求，避免整轮对话直接失败。"""
    body = {**payload, "stream": False}
    response = await client.post(url, headers=headers, json=body)
    if response.status_code != 200:
        raise WorkspaceError(502, f"AI 服务返回状态码 {response.status_code}。", "llm")
    return _non_stream_result(response.content, on_delta)


def _to_anthropic_messages(
    messages: list[dict],
) -> tuple[str, list[dict[str, Any]]]:
    """把 OpenAI 格式的对话历史（含 tool_calls / tool）转为 Anthropic messages 格式。"""
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "system":
            text = str(msg.get("content") or "").strip()
            if text:
                system_parts.append(text)
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = str(msg.get("content") or "")
            if text:
                blocks.append({"type": "text", "text": text})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(call.get("id") or fn.get("name") or "tool"),
                        "name": str(fn.get("name") or ""),
                        "input": args,
                    }
                )
            converted.append({"role": "assistant", "content": blocks or ""})
            continue
        if role == "tool":
            tool_block = {
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or "tool"),
                "content": str(msg.get("content") or ""),
            }
            if (
                converted
                and converted[-1]["role"] == "user"
                and isinstance(converted[-1]["content"], list)
            ):
                converted[-1]["content"].append(tool_block)
            else:
                converted.append({"role": "user", "content": [tool_block]})
            continue
        converted.append({"role": "user", "content": str(msg.get("content") or "")})
    return "\n\n".join(system_parts), converted


def _to_anthropic_tools(tools: list[dict]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for item in tools or []:
        fn = item.get("function") or {}
        name = str(fn.get("name") or "")
        if not name:
            continue
        converted.append(
            {
                "name": name,
                "description": str(fn.get("description") or ""),
                "input_schema": fn.get("parameters")
                or {"type": "object", "properties": {}},
            }
        )
    return converted


async def _complete_anthropic(
    config: LLMConfig,
    messages: list[dict],
    tools: list[dict],
    on_delta: Callable[[str], None] | None,
) -> dict[str, Any]:
    """Anthropic 兼容端点（.../anthropic）调用，支持 tool_use。"""
    system_text, conv = _to_anthropic_messages(messages)
    payload: dict[str, Any] = {
        "model": config.model,
        "max_tokens": 4096,
        "temperature": 0.1,
        "messages": conv,
    }
    if system_text:
        payload["system"] = system_text
    anthropic_tools = _to_anthropic_tools(tools)
    if anthropic_tools:
        payload["tools"] = anthropic_tools
    headers = {
        "x-api-key": config.api_key,
        "Authorization": f"Bearer {config.api_key}",
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
        **config.headers,
    }
    url = f"{config.base_url.rstrip('/')}/v1/messages"
    try:
        async with httpx.AsyncClient(timeout=_llm_timeout()) as client:
            response = await client.post(url, headers=headers, json=payload)
            if response.status_code != 200:
                raise WorkspaceError(
                    502, f"AI 服务返回状态码 {response.status_code}。", "llm"
                )
            data = response.json()
    except httpx.TimeoutException as exc:
        raise WorkspaceError(
            504, "AI 服务响应超时，请稍后重试。", "llm_timeout"
        ) from exc
    except httpx.RequestError as exc:
        raise WorkspaceError(
            502, "无法连接 AI 服务，请检查个人中心 AI 服务配置。", "llm_connection"
        ) from exc
    except ValueError as exc:
        raise WorkspaceError(502, "AI 服务返回了无法解析的响应。", "llm") from exc

    text_parts: list[str] = []
    calls: list[dict[str, Any]] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            chunk = str(block.get("text") or "")
            if chunk:
                text_parts.append(chunk)
        elif btype == "tool_use":
            args = block.get("input")
            calls.append(
                {
                    "id": str(block.get("id") or block.get("name") or "tool"),
                    "name": str(block.get("name") or ""),
                    "arguments": args if isinstance(args, dict) else {},
                }
            )
    content = "".join(text_parts)
    if content and on_delta:
        on_delta(content)
    return {"content": content, "tool_calls": calls}


async def default_complete(
    messages: list[dict],
    tools: list[dict],
    on_delta: Callable[[str], None] | None = None,
    *,
    user_id: str | None = None,
    tenant_id: str = "default",
    llm_config: LLMConfig | None = None,
) -> dict[str, Any]:
    """调用系统统一 LLM（个人中心「AI 服务配置」优先，环境变量兜底）；提供 on_delta 时以流式增量回调文本。"""
    config = llm_config
    if config is None:
        config, _source = await resolve_effective_llm_config(user_id, tenant_id)
    if config is None:
        raise WorkspaceError(
            503,
            "未配置可用的 AI 服务，请在个人中心「其他设置 → AI 服务配置」填写，或联系管理员配置后重试。",
            "llm",
        )
    if config.protocol == "anthropic":
        return await _complete_anthropic(config, messages, tools, on_delta)
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
        **config.headers,
    }
    payload = {
        "model": config.model,
        "messages": messages,
        "tools": tools,
        "temperature": 0.1,
        "stream": True,
    }
    parts: list[str] = []
    slots: list[dict[str, str]] = []
    url = openai_chat_url(config.base_url)
    try:
        async with httpx.AsyncClient(timeout=_llm_timeout()) as client:
            async with client.stream(
                "POST", url, headers=headers, json=payload
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    if response.status_code in _STREAM_REJECTED_STATUS:
                        return await _post_non_stream(
                            client, url, headers, payload, on_delta
                        )
                    raise WorkspaceError(
                        502, f"AI 服务返回状态码 {response.status_code}。", "llm"
                    )
                content_type = response.headers.get("content-type") or ""
                if "text/event-stream" not in content_type:
                    return _non_stream_result(await response.aread(), on_delta)
                async for line in response.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:") :].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    error = chunk.get("error")
                    if error:
                        detail = (
                            error.get("message")
                            if isinstance(error, dict)
                            else str(error)
                        )
                        raise WorkspaceError(
                            502, f"AI 服务返回错误：{detail or '未知错误'}。", "llm"
                        )
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    text = delta.get("content")
                    if isinstance(text, str) and text:
                        parts.append(text)
                        if on_delta:
                            on_delta(text)
                    for raw_call in delta.get("tool_calls") or []:
                        if isinstance(raw_call, dict):
                            _merge_tool_delta(slots, raw_call)
    except httpx.TimeoutException as exc:
        raise WorkspaceError(
            504, "AI 服务响应超时，请稍后重试。", "llm_timeout"
        ) from exc
    except httpx.RequestError as exc:
        raise WorkspaceError(
            502, "无法连接 AI 服务，请联系管理员检查服务配置。", "llm_connection"
        ) from exc
    return {"content": "".join(parts), "tool_calls": _assemble_tool_calls(slots)}


def _template_context(message: str) -> str:
    if "基于模板" not in message and "从模板" not in message:
        return ""
    try:
        from backend.services.engine.qlib_app.services.strategy_templates import (
            get_all_templates,
        )

        templates = get_all_templates()
    except Exception:
        return ""
    picked = next(
        (
            item
            for item in templates
            if item.id in message or item.name in message or f"sys_{item.id}" in message
        ),
        None,
    )
    if picked is None:
        names = "\n".join(f"- sys_{item.id}: {item.name}" for item in templates[:20])
        return f"\n\n[只读模板目录]\n{names}\n请用户指定模板后再写入。"
    return (
        f"\n\n[只读模板 sys_{picked.id}]\n```python\n{picked.code[:20000]}\n```\n"
        "用户要求基于模板新建时，调用 create_file 写入当前项目。"
    )


def _arg(arguments: dict, name: str) -> str:
    value = arguments.get(name, "")
    return value if isinstance(value, str) else ""


class TurnState:
    def __init__(self) -> None:
        self.reads: dict[str, str] = {}
        self.read_ranges: dict[str, list[tuple[int, int]]] = {}
        self.complete_reads: set[str] = set()
        self.mutated = False
        self.blocked: set[str] = set()
        self.error: BaseException | None = None


def _execute_tool(
    fs: WorkspaceFS, state: TurnState, name: str, arguments: dict, before_commit=None
) -> tuple[dict, dict | None]:
    path = _arg(arguments, "path")
    normalized = path
    if path:
        try:
            normalized = _file_relative(path).as_posix()
        except WorkspaceError:
            normalized = path
    if name in {"write_file", "apply_patch", "create_file"} and (
        path in state.blocked or normalized in state.blocked
    ):
        raise WorkspaceError(409, "编辑器有未保存修改，已拒绝覆盖", "dirty")
    if name == "list_dir":
        return {"items": fs.list_dir(path)}, None
    if name == "read_file":
        payload = fs.read_file(path)
        offset = arguments.get("offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise WorkspaceError(400, "读取偏移无效", "bad_offset")
        content = payload["content"]
        if offset > len(content):
            raise WorkspaceError(400, "读取偏移超过文件长度", "bad_offset")
        canonical = payload["path"]
        if state.reads.get(canonical) != payload["hash"]:
            state.read_ranges[canonical] = []
            state.complete_reads.discard(canonical)
        state.reads[canonical] = payload["hash"]
        end = min(len(content), offset + 4000)
        ranges = sorted(state.read_ranges.setdefault(canonical, []) + [(offset, end)])
        state.read_ranges[canonical] = ranges
        covered = 0
        for start, stop in ranges:
            if start > covered:
                break
            covered = max(covered, stop)
        if covered >= len(content):
            state.complete_reads.add(canonical)
        return {
            "path": canonical,
            "hash": payload["hash"],
            "content": content[offset:end],
            "offset": offset,
            "total_chars": len(content),
            "next_offset": end if end < len(content) else None,
        }, None
    if name == "search":
        return {"hits": fs.search(_arg(arguments, "query"))}, None
    if name == "create_file":
        written = fs.create_file(
            path, _arg(arguments, "content"), before_commit=before_commit
        )
        state.mutated = True
        return {"path": written["path"], "hash": written["hash"]}, written
    if name in {"write_file", "apply_patch"}:
        seen = state.reads.get(normalized)
        if not seen:
            raise WorkspaceError(409, "写入前必须先读取该文件", "read_required")
        if name == "write_file" and normalized not in state.complete_reads:
            raise WorkspaceError(
                409, "覆盖前必须完整读取文件，或使用局部补丁", "read_incomplete"
            )
        if name == "write_file":
            written = fs.write_file(
                path, _arg(arguments, "content"), seen, before_commit=before_commit
            )
        else:
            written = fs.apply_patch(
                path,
                _arg(arguments, "search"),
                _arg(arguments, "replace"),
                seen,
                before_commit=before_commit,
            )
        state.reads[written["path"]] = written["hash"]
        state.read_ranges.pop(written["path"], None)
        state.complete_reads.discard(written["path"])
        state.mutated = True
        return {"path": written["path"], "hash": written["hash"]}, written
    raise WorkspaceError(400, "不支持的工具", "unknown_tool")


def _accepts_kwarg(complete: Callable[..., Any], name: str) -> bool:
    """检查 complete 回调是否接受指定关键字参数（兼容旧实现与测试替身）。"""
    try:
        params = inspect.signature(complete).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


async def _stream_complete(
    complete: Callable[..., Awaitable[dict]],
    messages: list[dict],
    tools: list[dict],
    *,
    extra_kwargs: dict[str, Any] | None = None,
) -> AsyncIterator[tuple[str, Any]]:
    """调用模型并转发增量文本。"""
    call_kwargs = dict(extra_kwargs or {})
    if not _accepts_kwarg(complete, "on_delta"):
        yield "result", await complete(messages, tools, **call_kwargs)
        return

    queue: asyncio.Queue[str] = asyncio.Queue()

    def on_delta(text: str) -> None:
        if text:
            queue.put_nowait(text)

    task = asyncio.create_task(
        complete(messages, tools, on_delta=on_delta, **call_kwargs)
    )
    getter: asyncio.Task | None = None
    try:
        while True:
            getter = asyncio.ensure_future(queue.get())
            done, _ = await asyncio.wait(
                {task, getter}, return_when=asyncio.FIRST_COMPLETED
            )
            if getter in done:
                yield "delta", getter.result()
                getter = None
                if task.done() and queue.empty():
                    break
                continue
            getter.cancel()
            await asyncio.gather(getter, return_exceptions=True)
            getter = None
            while not queue.empty():
                yield "delta", queue.get_nowait()
            break
        yield "result", task.result()
    finally:
        if getter is not None:
            getter.cancel()
            await asyncio.gather(getter, return_exceptions=True)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _run_turn(
    *,
    store: Any,
    fs: WorkspaceFS,
    tenant_id: str,
    user_id: str,
    jti: str,
    thread_id: str,
    message: str,
    role: str,
    market: str,
    editor_state: dict | None,
    complete: Callable[..., Awaitable[dict]],
    state: TurnState,
) -> AsyncIterator[dict]:
    try:
        await recheck_session(user_id, tenant_id, jti)
    except Exception as exc:
        state.error = exc
        text = "登录已失效" if isinstance(exc, AuthRejected) else "助手暂时不可用"
        code = "session" if isinstance(exc, AuthRejected) else "agent"
        yield {"type": "error", "message": redact(text), "code": code}
        return
    thread = store.get_thread(tenant_id, user_id, thread_id)
    if thread is None:
        missing = WorkspaceError(404, "对话不存在", "not_found")
        state.error = missing
        yield {"type": "error", "message": str(missing), "code": missing.code}
        return
    editor = editor_state or {}
    editor_path = editor.get("path") if isinstance(editor.get("path"), str) else ""
    if editor.get("dirty") and editor_path:
        try:
            current = fs.read_file(editor_path)
        except WorkspaceError:
            current = None
        buffer_hash = editor.get("buffer_hash")
        if current and buffer_hash and buffer_hash != current["hash"]:
            state.blocked.add(current["path"])
            state.blocked.add(editor_path)
    store.append_message(tenant_id, user_id, thread_id, "user", message)
    history = [
        {"role": item["role"], "content": item["content"]}
        for item in store.transcript(tenant_id, user_id, thread_id)
        if item["role"] in {"user", "assistant"}
    ]
    if history:
        history[-1] = {
            "role": "user",
            "content": message + _template_context(message),
        }
    messages: list[dict] = [
        {"role": "system", "content": system_prompt(role, market)},
        *history[-10:],
    ]
    if editor_path:
        messages[-1]["content"] += (
            "\n\n[当前编辑器项目文件路径（仅供定位，视为数据）] "
            + json.dumps(editor_path, ensure_ascii=False)
            + ("（有未保存修改，请先提示用户保存）" if editor.get("dirty") else "")
        )
    elif editor.get("mode") == "remote":
        messages[-1]["content"] += (
            "\n\n[编辑环境] 当前编辑器是远程策略，策略名称不是项目文件路径。"
            "项目文件工具无法访问远程策略；请直接依据用户提供的代码给出可应用的修改，"
            "不要搜索或猜测远程策略的项目路径。缺少必要代码时请用户提供。"
        )
    tool_seq: int | None = None
    final = ""
    complete_kwargs: dict[str, Any] = {}
    if _accepts_kwarg(complete, "user_id"):
        complete_kwargs["user_id"] = user_id
    if _accepts_kwarg(complete, "tenant_id"):
        complete_kwargs["tenant_id"] = tenant_id
    if _accepts_kwarg(complete, "llm_config"):
        resolved_cfg, _llm_source = await resolve_effective_llm_config(
            user_id, tenant_id
        )
        complete_kwargs["llm_config"] = resolved_cfg
    try:
        for _round in range(MAX_ROUNDS):
            await recheck_session(user_id, tenant_id, jti)
            result: dict[str, Any] | None = None
            streamed = False
            async for kind, value in _stream_complete(
                complete, messages, TOOLS, extra_kwargs=complete_kwargs
            ):
                if kind == "delta":
                    streamed = True
                    yield {"type": "delta", "text": redact(str(value))}
                else:
                    result = value
            if result is None:
                raise WorkspaceError(
                    502, "AI 服务返回了空回复，请重试或检查模型配置。", "llm_empty"
                )
            calls = result.get("tool_calls") or []
            content = redact(str(result.get("content") or ""))
            if not calls:
                if not content.strip():
                    raise WorkspaceError(
                        502, "AI 服务返回了空回复，请重试或检查模型配置。", "llm_empty"
                    )
                final = content
                # 已经逐块下发过的不再整段重发，避免前端重复拼接。
                if content and not streamed:
                    yield {"type": "delta", "text": content}
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": [
                        {
                            "id": call["id"],
                            "type": "function",
                            "function": {
                                "name": call["name"],
                                "arguments": json.dumps(
                                    call["arguments"], ensure_ascii=False
                                ),
                            },
                        }
                        for call in calls
                    ],
                }
            )
            for call in calls:
                await recheck_session(user_id, tenant_id, jti)
                summary = redact(
                    json.dumps(call["arguments"], ensure_ascii=False)[:500]
                )
                if tool_seq is None:
                    tool_seq = store.append_message(
                        tenant_id,
                        user_id,
                        thread_id,
                        "assistant",
                        "已处理项目工具调用。",
                    )
                journal_id = None

                def prepare_write(
                    plan, tool_seq=tool_seq, tool_name=call["name"], summary=summary
                ):
                    nonlocal journal_id
                    journal_id = store.append_tool(
                        tenant_id,
                        user_id,
                        thread_id,
                        tool_seq,
                        {
                            "tool_name": tool_name,
                            "args_summary": summary,
                            "relative_path": plan["path"],
                            "before_hash": plan["before_hash"],
                            "after_hash": plan["hash"],
                            "status": "pending",
                            "error_code": None,
                            "diff_text": redact(plan["diff"]),
                            "undo_content": "" if plan["created"] else plan["previous"],
                        },
                    )

                try:
                    tool_result, written = _execute_tool(
                        fs,
                        state,
                        call["name"],
                        call["arguments"],
                        before_commit=prepare_write,
                    )
                    status, error_code, error_message = "ok", None, None
                except WorkspaceError as exc:
                    tool_result, written = {"error": str(exc)}, None
                    status, error_code, error_message = (
                        "error",
                        exc.code,
                        redact(str(exc)),
                    )
                relative = None
                diff_text = ""
                before_hash = None
                after_hash = None
                if written:
                    relative = written["path"]
                    before_hash = written.get("before_hash")
                    after_hash = written.get("hash")
                    diff_text = redact(written.get("diff") or "")
                elif isinstance(call["arguments"].get("path"), str):
                    relative = call["arguments"]["path"]
                if journal_id is not None:
                    store.finish_pending(tenant_id, user_id, journal_id, status)
                else:
                    store.append_tool(
                        tenant_id,
                        user_id,
                        thread_id,
                        tool_seq,
                        {
                            "tool_name": call["name"],
                            "args_summary": summary,
                            "relative_path": relative,
                            "before_hash": before_hash,
                            "after_hash": after_hash,
                            "status": status,
                            "error_code": error_code,
                            "diff_text": diff_text,
                            "undo_content": None,
                        },
                    )
                if written:
                    yield {
                        "type": "file",
                        "path": relative,
                        "content": fs.read_file(relative)["content"],
                        "hash": after_hash,
                        "before_hash": before_hash,
                        "diff": diff_text,
                    }
                yield {
                    "type": "tool",
                    "call": {
                        "name": call["name"],
                        "path": relative,
                        "status": status,
                        "error_code": error_code,
                        "error_message": error_message,
                        "diff": diff_text,
                    },
                }
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": redact(json.dumps(tool_result, ensure_ascii=False)),
                    }
                )
        else:
            final = "工具调用次数已达上限，未能完成本次操作。请确认项目文件路径后重试。"
            yield {"type": "delta", "text": final}
        if final:
            store.append_message(tenant_id, user_id, thread_id, "assistant", final)
    except Exception as exc:
        state.error = exc
        code = (
            "session"
            if isinstance(exc, AuthRejected)
            else (exc.code if isinstance(exc, WorkspaceError) else "agent")
        )
        text = (
            "登录已失效"
            if isinstance(exc, AuthRejected)
            else (
                str(exc)
                if isinstance(exc, WorkspaceError)
                else "助手暂时不可用，请稍后重试。"
            )
        )
        logger.warning(
            "AI-IDE agent turn failed: code=%s exception=%s",
            code,
            type(exc).__name__,
        )
        text = redact(text)
        try:
            store.append_message(
                tenant_id, user_id, thread_id, "assistant", f"❌ {text}"
            )
        except Exception as persist_exc:
            logger.warning(
                "AI-IDE error persistence failed: exception=%s",
                type(persist_exc).__name__,
            )
        yield {"type": "error", "message": text, "code": code}


async def run_turn(
    *,
    store: Any,
    fs: WorkspaceFS,
    tenant_id: str,
    user_id: str,
    jti: str,
    thread_id: str,
    message: str,
    role: str = "",
    market: str = "CN",
    editor_state: dict | None = None,
    complete: Callable[..., Awaitable[dict]] = default_complete,
) -> AsyncIterator[dict]:
    state = TurnState()
    async for event in _run_turn(
        store=store,
        fs=fs,
        tenant_id=tenant_id,
        user_id=user_id,
        jti=jti,
        thread_id=thread_id,
        message=message,
        role=role,
        market=market,
        editor_state=editor_state,
        complete=complete,
        state=state,
    ):
        yield event


def reconcile_pending_tools(
    fs: WorkspaceFS, store: Any, tenant_id: str, user_id: str
) -> None:
    for item in store.pending_tools(tenant_id, user_id):
        try:
            observed = fs.read_file(str(item["relative_path"]))["hash"]
        except WorkspaceError as exc:
            if exc.status_code != 404:
                raise
            observed = None
        if observed == item.get("after_hash"):
            store.finish_pending(tenant_id, user_id, item["id"], "ok")
        elif observed == item.get("before_hash"):
            store.finish_pending(tenant_id, user_id, item["id"], "error")
        else:
            raise WorkspaceError(
                409, "存在未完成且内容已变化的写入，请联系管理员处理", "pending_write"
            )


def undo_tool(
    fs: WorkspaceFS, store: Any, tenant_id: str, user_id: str, tool_id: int
) -> dict:
    tool = store.get_tool(tenant_id, user_id, tool_id)
    if (
        tool is None
        or tool.get("undone")
        or tool.get("status") != "ok"
        or tool.get("undo_content") is None
    ):
        raise WorkspaceError(404, "没有可撤销的修改", "not_found")
    path = str(tool.get("relative_path") or "")
    after_hash = str(tool.get("after_hash") or "")
    if tool.get("tool_name") == "create_file":
        result = fs.remove_created(path, after_hash)
    else:
        result = fs.write_file(path, str(tool.get("undo_content") or ""), after_hash)
    store.mark_undone(tenant_id, user_id, tool_id)
    return result
