"""Resolve a strategy stock-pool reference before acquiring execution capacity."""

from __future__ import annotations

import ast
from typing import Any

from backend.shared.strategy_runtime.quantdb_topk import MAX_PANDAS_SYMBOLS


class StrategyPoolPreflightError(ValueError):
    """The requested pool cannot be fixed and validated before admission."""


def resolve_strategy_pool_snapshot(
    source: str,
    *,
    requested_ref: str | None,
    tenant_id: str,
    user_id: str,
) -> dict[str, Any] | None:
    """Resolve one immutable, owner-scoped snapshot without executing source."""

    code_ref = _literal_setup_stock_pool(source)
    request_ref = str(requested_ref or "").strip() or None
    if request_ref and code_ref and request_ref != code_ref:
        raise StrategyPoolPreflightError(
            "request stock_pool conflicts with the strategy setup stock_pool"
        )
    ref = request_ref or code_ref
    if ref is None:
        return None
    if not str(tenant_id or "").strip() or not str(user_id or "").strip():
        raise StrategyPoolPreflightError(
            "stock-pool resolution requires session tenant_id and user_id"
        )

    from backend.shared.stock_pool.resolver import resolve_pool_sync

    snapshot = resolve_pool_sync(
        ref,
        tenant_id=tenant_id,
        user_id=user_id,
        strict=True,
        persist=False,
    )
    if snapshot.source in {"missing", "unsupported", "unresolved"}:
        raise StrategyPoolPreflightError(
            "; ".join(snapshot.warnings) or f"stock pool {ref!r} is unavailable"
        )
    if not snapshot.unfiltered and len(snapshot.symbols) > MAX_PANDAS_SYMBOLS:
        raise StrategyPoolPreflightError(
            f"stock pool exceeds the {MAX_PANDAS_SYMBOLS}-symbol PandasEngine limit"
        )
    # `api_symbols` is the legacy/provider-facing spelling list and may retain
    # malformed entries that normalize to no internal symbols. Admission must
    # validate the canonical set consumed by execution, before taking a lease.
    if not snapshot.unfiltered and not snapshot.symbols:
        raise StrategyPoolPreflightError(
            "; ".join(snapshot.warnings) or f"stock pool {ref!r} is empty"
        )
    return {
        "ref": ref,
        "pool_id": snapshot.pool_id,
        "checksum": snapshot.checksum,
        "symbols": list(snapshot.symbols),
        "unfiltered": bool(snapshot.unfiltered),
    }


def _literal_setup_stock_pool(source: str) -> str | None:
    """Read a literal stock-pool assignment without running strategy code."""

    try:
        tree = ast.parse(source)
    except (SyntaxError, TypeError, ValueError, RecursionError) as exc:
        raise StrategyPoolPreflightError("strategy source cannot be parsed") from exc

    references: set[str] = set()
    assigned = False
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if function.name not in {"initialize", "setup"}:
            continue
        context_names = {
            arg.arg for arg in (*function.args.posonlyargs, *function.args.args)
        }
        changed = True
        while changed:
            changed = False
            for candidate in ast.walk(function):
                if not isinstance(candidate, ast.Assign) or not isinstance(
                    candidate.value, ast.Name
                ):
                    continue
                if candidate.value.id not in context_names:
                    continue
                for target in candidate.targets:
                    if isinstance(target, ast.Name) and target.id not in context_names:
                        context_names.add(target.id)
                        changed = True
        for node in ast.walk(function):
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                if any(_is_stock_pool_target(target) for target in node.targets):
                    value = node.value
            elif isinstance(node, ast.AnnAssign) and _is_stock_pool_target(node.target):
                value = node.value
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "setattr"
                and len(node.args) >= 3
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in context_names
            ):
                attribute = node.args[1]
                if not isinstance(attribute, ast.Constant) or not isinstance(
                    attribute.value, str
                ):
                    raise StrategyPoolPreflightError(
                        "dynamic ctx attributes are unsupported during pool preflight"
                    )
                if attribute.value == "stock_pool":
                    value = node.args[2]
            if value is None:
                continue
            assigned = True
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                raise StrategyPoolPreflightError(
                    "ctx.stock_pool must be a literal string so it can be "
                    "validated before admission"
                )
            ref = value.value.strip()
            if not ref:
                raise StrategyPoolPreflightError("ctx.stock_pool cannot be empty")
            references.add(ref)

    if len(references) > 1:
        raise StrategyPoolPreflightError(
            "setup assigns multiple stock pools; one pool must be fixed "
            "before admission"
        )
    if not assigned:
        return None
    return next(iter(references))


def _is_stock_pool_target(target: ast.expr) -> bool:
    return isinstance(target, ast.Attribute) and target.attr == "stock_pool"
