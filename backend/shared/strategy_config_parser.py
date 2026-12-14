"""策略代码静态配置解析器（唯一真源）。

供策略存储、模板同步、API 更新、AI IDE 保存、托管启动与模拟盘引擎复用，
避免各处重复写 AST 解析导致口径漂移。
"""

from __future__ import annotations

import ast
from typing import Any

STRATEGY_KWARG_KEYS: tuple[str, ...] = (
    "topk",
    "n_drop",
    "rebalance_days",
    "weight_mode",
    "min_score",
    "max_position_pct",
    "lot_size",
    "custom_weights",
    "enable_min_score",
    "renormalize_weights",
    "deterministic_buy_order",
    "force_exit_on_limit_down",
    # 股票池引用（STRATEGY_CONFIG.kwargs.pool_id / stock_pool 或 ctx.stock_pool）
    "pool_id",
    "stock_pool",
    # 动态仓位 / 动态股票池（动态仓位TOPK、动态股票池TOPK）
    "dynamic_exposure",
    "score_threshold",
    "pos_up",
    "pos_down",
    "target_exposure",
    "defensive_universe",
    "defensive_market",
    # 快速崩盘过滤（动态风控 TOPK）
    "crash_filter",
    "crash_exposure",
    "crash_ret10",
    "crash_ret5",
)

_UNSET = object()


def normalize_pool_ref(value: Any) -> str | None:
    """规范化股票池引用；非字符串、空串或 all/none 视作未限定。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.lower() in {"all", "none", "null"}:
        return None
    return text


def strip_system_sync_tag(tags: Any) -> list[str]:
    """用户编辑策略后剥离 SystemSync 标签，防止下次列表自动同步覆盖用户修改。"""
    if not isinstance(tags, (list, tuple)):
        return []
    return [str(t) for t in tags if str(t) != "SystemSync"]


def _safe_eval(node: ast.AST, env: dict[str, Any]) -> Any:
    """安全求值简单 AST 节点（支持字面量、容器、一元正负号与顶层常量引用）。"""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id, _UNSET)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        val = _safe_eval(node.operand, env)
        if val is _UNSET or not isinstance(val, (int, float)) or isinstance(val, bool):
            return _UNSET
        return +val if isinstance(node.op, ast.UAdd) else -val
    if isinstance(node, ast.List):
        items = [_safe_eval(elt, env) for elt in node.elts]
        return _UNSET if any(v is _UNSET for v in items) else items
    if isinstance(node, ast.Tuple):
        items = [_safe_eval(elt, env) for elt in node.elts]
        return _UNSET if any(v is _UNSET for v in items) else tuple(items)
    if isinstance(node, ast.Dict):
        out: dict[Any, Any] = {}
        for k_node, v_node in zip(node.keys, node.values, strict=True):
            if k_node is None:
                continue
            k = _safe_eval(k_node, env)
            v = _safe_eval(v_node, env)
            if k is _UNSET or v is _UNSET:
                # 单个键无法静态求值时跳过该键，不连累同字典内的 topk/pool_id
                continue
            out[k] = v
        return out
    return _UNSET


def _collect_module_constants(tree: ast.Module) -> dict[str, Any]:
    """收集模块顶层简单常量赋值，供 STRATEGY_CONFIG 引用（如 TOPK = 10）。"""
    env: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if name == "STRATEGY_CONFIG":
                    continue
                val = _safe_eval(node.value, env)
                if val is not _UNSET:
                    env[name] = val
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                name = node.target.id
                if name == "STRATEGY_CONFIG":
                    continue
                val = _safe_eval(node.value, env)
                if val is not _UNSET:
                    env[name] = val
    return env


def extract_ctx_stock_pool(code_str: str) -> str | None:
    """从策略代码中提取 `ctx.stock_pool = "pool:xxx"` 形式的股票池配置。"""
    if not code_str or not str(code_str).strip():
        return None
    try:
        tree = ast.parse(str(code_str))
    except Exception:
        return None
    env = _collect_module_constants(tree)
    found: str | None = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value_node = node.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Attribute) and target.attr == "stock_pool":
                val = _safe_eval(value_node, env)
                pool_ref = normalize_pool_ref(val)
                if pool_ref:
                    found = pool_ref
    return found


def extract_strategy_config_kwargs(code_str: str) -> dict[str, Any]:
    """从策略代码提取选股与股票池参数（STRATEGY_CONFIG.kwargs + ctx.stock_pool）。

    除白名单键外，``f_`` 前缀的基本面约束与 ``exclude_st`` 开关一并透出，
    由下游 FundamentalAligner / ST 名单执行（与实盘 manual_execution 同口径）。
    """
    if not code_str or not str(code_str).strip():
        return {}
    try:
        tree = ast.parse(str(code_str))
    except Exception:
        return {}

    env = _collect_module_constants(tree)
    result: dict[str, Any] = {}

    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(
            isinstance(t, ast.Name) and t.id == "STRATEGY_CONFIG" for t in targets
        ):
            continue
        if node.value is None:
            continue
        cfg = _safe_eval(node.value, env)
        if not isinstance(cfg, dict):
            break
        kwargs = cfg.get("kwargs") if isinstance(cfg.get("kwargs"), dict) else {}
        merged = {**kwargs}
        for key in STRATEGY_KWARG_KEYS:
            if key in cfg and key not in merged:
                merged[key] = cfg[key]
        result = {
            key: merged[key]
            for key in merged
            if key in STRATEGY_KWARG_KEYS
            or key == "exclude_st"
            or (isinstance(key, str) and key.startswith("f_"))
        }
        break

    # 规范化股票池键，并兼容 ctx.stock_pool = "pool:xxx" 写法
    pool_ref = (
        normalize_pool_ref(result.get("pool_id"))
        or normalize_pool_ref(result.get("stock_pool"))
        or extract_ctx_stock_pool(code_str)
    )
    if pool_ref:
        result["pool_id"] = pool_ref
        result["stock_pool"] = pool_ref
    else:
        result.pop("pool_id", None)
        result.pop("stock_pool", None)

    return result


def resolve_strategy_pool_ref(
    *,
    code_str: str | None = None,
    parameters: dict[str, Any] | None = None,
) -> str | None:
    """从策略代码和 parameters 中解析股票池引用（代码优先于 parameters）。"""
    if code_str:
        code_kwargs = extract_strategy_config_kwargs(code_str)
        pool_ref = normalize_pool_ref(code_kwargs.get("pool_id")) or normalize_pool_ref(
            code_kwargs.get("stock_pool")
        )
        if pool_ref:
            return pool_ref
    if isinstance(parameters, dict):
        return normalize_pool_ref(parameters.get("pool_id")) or normalize_pool_ref(
            parameters.get("stock_pool")
        )
    return None
