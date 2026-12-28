"""AST-only strategy protocol classification.

This module does not execute user source and does not start a backtest,
sandbox, or simulation. ``detect_strategy_runtime`` in
``backend.shared.strategy_config`` stays the launch classifier so existing
runtime labels (``sdk``, ``qlib_custom``, ``sandbox_sdk``, …) do not change.

Recognition order:

1. Literal ``STRATEGY_CONFIG["class"] == CompoundPlanStrategy`` → ``compound_plan``.
2. That configured class is not a builtin and the source declares it as a
   ``BaseStrategy`` subclass → ``qlib`` (wins over a module-level ``generate``).
3. Module-level ``generate`` → ``pandas_signal``. A paired ``generate_batch``
   is an optional explicitly vectorized backtest callback.
4. Module-level ``on_tick`` → ``sandbox_sdk``.
5. Module-level ``setup`` plus ``on_bar`` or ``on_universe`` → ``pandas_event``.
6. Whitelisted ``STRATEGY_CONFIG`` class → ``topk_config``.
7. Any other configured class, or a ``generate_trade_decision`` function → ``qlib``.
8. A batch-only callback without another supported protocol → ``unsupported``.
9. Otherwise ``topk_config``. Syntax errors are ``invalid``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any, Literal

from backend.shared.strategy_config import (
    BUILTIN_STRATEGY_CLASSES,
    COMPOUND_PLAN_STRATEGY_CLASS,
    extract_strategy_class,
)

ProtocolKind = Literal[
    "compound_plan",
    "pandas_signal",
    "sandbox_sdk",
    "pandas_event",
    "unsupported",
    "topk_config",
    "qlib",
    "invalid",
]

_HOOKS = frozenset(
    {
        "generate",
        "generate_batch",
        "initialize",
        "on_finish",
        "on_tick",
        "setup",
        "on_bar",
        "on_universe",
    }
)


@dataclass(frozen=True, slots=True)
class ProtocolInspection:
    """Facts read from source plus the protocol those facts select."""

    kind: ProtocolKind
    strategy_class: str | None = None
    has_generate: bool = False
    has_generate_batch: bool = False
    has_initialize: bool = False
    has_on_finish: bool = False
    has_on_bar: bool = False
    has_on_tick: bool = False
    has_on_universe: bool = False
    has_setup: bool = False
    has_generate_trade_decision: bool = False
    qlib_base_classes: tuple[str, ...] = ()


def detect_strategy_protocol(code: Any) -> ProtocolKind:
    """Classify source without executing it."""

    return classify_strategy_protocol(code).kind


def classify_strategy_protocol(code: Any) -> ProtocolInspection:
    """Parse source and return the protocol plus the hooks that were seen."""

    if not isinstance(code, str) or not code.strip():
        return ProtocolInspection(kind="topk_config")
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return ProtocolInspection(kind="invalid")

    hooks = _top_level_hooks(tree)
    qlib_classes = tuple(sorted(_qlib_base_subclasses(tree)))
    strategy_class = extract_strategy_class(code)
    has_decision = _defines_generate_trade_decision(tree)
    kind = _select_kind(
        strategy_class=strategy_class,
        hooks=hooks,
        qlib_classes=set(qlib_classes),
        has_decision=has_decision,
    )
    return ProtocolInspection(
        kind=kind,
        strategy_class=strategy_class,
        has_generate="generate" in hooks,
        has_generate_batch="generate_batch" in hooks,
        has_initialize="initialize" in hooks,
        has_on_finish="on_finish" in hooks,
        has_on_bar="on_bar" in hooks,
        has_on_tick="on_tick" in hooks,
        has_on_universe="on_universe" in hooks,
        has_setup="setup" in hooks,
        has_generate_trade_decision=has_decision,
        qlib_base_classes=qlib_classes,
    )


def _select_kind(
    *,
    strategy_class: str | None,
    hooks: set[str],
    qlib_classes: set[str],
    has_decision: bool,
) -> ProtocolKind:
    if strategy_class == COMPOUND_PLAN_STRATEGY_CLASS:
        return "compound_plan"
    if (
        strategy_class
        and strategy_class not in BUILTIN_STRATEGY_CLASSES
        and strategy_class in qlib_classes
    ):
        return "qlib"
    if "generate" in hooks:
        return "pandas_signal"
    if "on_tick" in hooks:
        return "sandbox_sdk"
    if "setup" in hooks and ({"on_bar", "on_universe"} & hooks):
        return "pandas_event"
    if strategy_class is not None and strategy_class in BUILTIN_STRATEGY_CLASSES:
        return "topk_config"
    if has_decision or (
        strategy_class is not None and strategy_class not in BUILTIN_STRATEGY_CLASSES
    ):
        return "qlib"
    if "generate_batch" in hooks:
        return "unsupported"
    return "topk_config"


def _top_level_hooks(tree: ast.Module) -> set[str]:
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in _HOOKS:
                found.add(node.name)
    return found


def _defines_generate_trade_decision(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "generate_trade_decision":
                return True
    return False


def _qlib_base_subclasses(tree: ast.Module) -> set[str]:
    """Top-level classes whose bases name ``BaseStrategy``.

    ``class Foo(BaseStrategy)`` and ``class Foo(qlib.strategy.base.BaseStrategy)``
    both count. A method named ``generate`` on the class does not.
    """

    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and any(
            _is_base_strategy(base) for base in node.bases
        ):
            names.add(node.name)
    return names


def _is_base_strategy(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "BaseStrategy"
    if isinstance(node, ast.Attribute):
        return node.attr == "BaseStrategy"
    return False
