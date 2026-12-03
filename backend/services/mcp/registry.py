"""Declarative MCP tool registry, decoupled from the transport."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ToolHandler = Callable[["ToolContext", dict[str, Any]], Awaitable[dict[str, Any]]]  # noqa: F821

# Reserved key: handlers put poll_after_ms / task summary here; the transport
# moves it into meta and removes it from data.
TOOL_META_KEY = "_meta_extra"


def arg(
    title: str,
    *,
    type: str = "string",  # noqa: A002 - mirrors JSON Schema
    description: str = "",
    enum: list[str] | None = None,
    default: Any = None,
    minimum: int | None = None,
    maximum: int | None = None,
    items: dict[str, Any] | None = None,
) -> dict[str, Any]:
    schema_type: str | list[str] = type
    if type == "array" and items and items.get("type") == "string":
        schema_type = ["array", "string"]
        description = (description + "；也可传逗号分隔字符串").strip("；")
    schema: dict[str, Any] = {"type": schema_type, "title": title}
    if description:
        schema["description"] = description
    if enum:
        if type == "array":
            items = {**(items or {}), "enum": enum}
        else:
            schema["enum"] = enum
    if default is not None:
        schema["default"] = default
    if minimum is not None:
        schema["minimum"] = minimum
    if maximum is not None:
        schema["maximum"] = maximum
    if items:
        schema["items"] = items
    return schema


def build_input_schema(
    properties: dict[str, Any], required: list[str] | None = None
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    scopes: list[str] = field(default_factory=list)
    annotations: dict[str, bool] = field(default_factory=dict)
    handler: ToolHandler | None = None
    task_type: bool = False


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        if spec.name in self._tools:
            raise ValueError(f"duplicate tool: {spec.name}")
        if spec.task_type:
            spec.input_schema["properties"]["idempotency_key"] = {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": "同一用户同一工具重试时复用同一个键；不同请求不要复用。",
            }
        self._tools[spec.name] = spec
        return spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def all(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def visible(self, scopes: list[str]) -> list[ToolSpec]:
        return [
            spec
            for spec in self._tools.values()
            if all(scope in scopes for scope in spec.scopes)
        ]

    def to_manifest(self, scopes: list[str] | None = None) -> list[dict[str, Any]]:
        specs = self.visible(scopes) if scopes is not None else self.all()
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "inputSchema": spec.input_schema,
                "requiredScopes": spec.scopes,
                "annotations": spec.annotations
                or {"readOnlyHint": True, "openWorldHint": False},
            }
            for spec in specs
        ]

    def export_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {"tools": self.to_manifest()},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return target


registry = ToolRegistry()


def register_tool(**kwargs: Any) -> Callable[[ToolHandler], ToolHandler]:
    def decorator(func: ToolHandler) -> ToolHandler:
        spec = ToolSpec(handler=func, **kwargs)
        registry.register(spec)
        return func

    return decorator
