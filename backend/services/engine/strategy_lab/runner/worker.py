"""Subprocess worker entrypoint.

Run as ``python -m backend.services.engine.strategy_lab.runner.worker``
(or from ``subprocess_runner.py``). Reads a JSON RunRequest from stdin,
runs the backtest, writes the RunResult to Redis under qm:lab:result:{run_id}
and pushes progress events under qm:lab:progress:{run_id}.

The process exits with code 0 on success, 1 on user-script failure, 2 on
infrastructure errors. Stdout/stderr are captured by the parent and merged
into the result logs.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import traceback
from typing import Any

from .ast_checker import ASTCheckError, assert_safe
from .progress import Phase, ProgressPublisher, RunStatus
from .result_collector import RunResult, compute_script_sha, store_result
from ..sdk.context import Context

logger = logging.getLogger(__name__)


def _build_user_globals() -> dict[str, Any]:
    """Sanitize globals dict the user script will exec into."""
    # The AST checker has already gated which modules the script may import.
    # At runtime ``import numpy`` (etc.) still calls ``__builtins__.__import__``,
    # so we must expose a constrained version — otherwise every script that
    # imports a whitelisted package crashes with "ImportError: __import__ not
    # found".
    from .ast_checker import ALLOWED_MODULES

    _real_import = __import__

    def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        top = (name or "").split(".")[0]
        if top not in ALLOWED_MODULES:
            raise ImportError(
                f"module '{name}' is not in the strategy sandbox whitelist"
            )
        return _real_import(name, globals, locals, fromlist, level)

    safe_builtins: dict[str, Any] = {
        # Core types
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "bytes": bytes,
        "callable": callable,
        "chr": chr,
        "complex": complex,
        "dict": dict,
        "divmod": divmod,
        "enumerate": enumerate,
        "filter": filter,
        "float": float,
        "frozenset": frozenset,
        "hex": hex,
        "int": int,
        "isinstance": isinstance,
        "issubclass": issubclass,
        "iter": iter,
        "len": len,
        "list": list,
        "map": map,
        "max": max,
        "min": min,
        "next": next,
        "object": object,
        "oct": oct,
        "ord": ord,
        "pow": pow,
        "print": print,
        "range": range,
        "repr": repr,
        "reversed": reversed,
        "round": round,
        "set": set,
        "slice": slice,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "type": type,
        "zip": zip,
        "hasattr": hasattr,
        "getattr": getattr,
        "setattr": setattr,
        # Whitelisted import — gated to ALLOWED_MODULES
        "__import__": _safe_import,
        # Exceptions user code may catch
        "Exception": Exception,
        "ValueError": ValueError,
        "KeyError": KeyError,
        "TypeError": TypeError,
        "RuntimeError": RuntimeError,
        "ZeroDivisionError": ZeroDivisionError,
        "IndexError": IndexError,
        "ImportError": ImportError,
        "ArithmeticError": ArithmeticError,
        "True": True,
        "False": False,
        "None": None,
        "__name__": "__strategy__",
    }
    return {"__builtins__": safe_builtins}


def run_request(req: dict[str, Any]) -> int:
    run_id: str = req["run_id"]
    code: str = req["code"]
    params: dict[str, Any] = req.get("params") or {}
    qlib_data_path: str | None = req.get("qlib_data_path")
    stock_pool: str | None = req.get("stock_pool")
    drawn_lines: dict[str, Any] = req.get("drawn_lines") or {}

    publisher = ProgressPublisher(run_id=run_id)
    publisher.set_status(RunStatus.running, started_at=time.time())
    publisher.publish(Phase.boot, 1.0, "worker booted")

    started_at = time.time()
    try:
        publisher.publish(Phase.ast_check, 3.0, "AST checking script")
        assert_safe(code, require_hooks=False)
        from backend.shared.strategy_runtime.dispatch import (
            StrategyDispatchError,
            require_strategy_engine_enabled,
            resolve_strategy_dispatch,
            resolve_strategy_execution_mode,
        )

        runtime_config = req.get("runtime_config") or {}
        if not isinstance(runtime_config, dict):
            raise ValueError("runtime_config must be an object")
        try:
            dispatch = resolve_strategy_dispatch(
                code, requested_engine=str(req.get("engine", "auto"))
            )
            execution_mode = resolve_strategy_execution_mode(
                code,
                dispatch,
                use_vectorized=runtime_config.get("use_vectorized"),
            )
            if dispatch.engine == "pandas":
                require_strategy_engine_enabled(dispatch)
        except StrategyDispatchError as exc:
            return _fail(
                run_id,
                publisher,
                started_at,
                code,
                params,
                str(exc),
                "",
                exit_code=1,
            )
        declared_execution_mode = runtime_config.get("execution_mode")
        if (
            declared_execution_mode is not None
            and declared_execution_mode != execution_mode
        ):
            raise ValueError("requested strategy execution mode changed before launch")
        if dispatch.engine != "pandas":
            # Preserve the legacy Strategy Lab setup hook for Qlib strategies;
            # Pandas signal strategies are valid with generate() alone.
            assert_safe(code)

        ctx = Context()
        if stock_pool and str(stock_pool).strip():
            ctx.stock_pool = str(stock_pool).strip()
        # Trusted host supplied execution settings are applied before user
        # setup, so strategy code can intentionally override them where the
        # protocol allows it. This object is constructed by the controller;
        # identity never comes from this payload inside the worker.
        for key in (
            "start",
            "end",
            "cash",
            "universe",
            "benchmark",
            "commission",
            "slippage",
            "tax_sell",
            "transfer_fee",
            "max_position_per_stock",
            "max_positions",
            "max_gross",
            "signal_lag_days",
            "deal_price",
        ):
            if key not in runtime_config:
                continue
            if (
                dispatch.engine == "pandas"
                and key == "universe"
                and str(runtime_config.get(key) or "").strip().lower() in {"", "all"}
            ):
                # Qlib's default pool name is not a pandas universe. The
                # strategy's ctx.universe list or a single symbol is the source.
                continue
            setattr(ctx, key, runtime_config[key])
        if isinstance(params, dict):
            ctx._param_values.update(params)

        if isinstance(drawn_lines, dict):
            normalized: dict[str, float] = {}
            for k, v in drawn_lines.items():
                if not isinstance(k, str) or not k:
                    continue
                try:
                    normalized[k] = float(v)
                except (TypeError, ValueError):
                    continue
            ctx._drawn_lines = normalized

        publisher.publish(Phase.setup, 5.0, "executing script body")
        user_globals = _build_user_globals()
        try:
            compiled = compile(code, f"<strategy:{run_id}>", "exec")
            exec(compiled, user_globals, user_globals)
        except Exception as e:
            tb = traceback.format_exc()
            return _fail(
                run_id,
                publisher,
                started_at,
                code,
                params,
                f"script load failed: {e}",
                tb,
                ctx=ctx,
                exit_code=1,
            )

        try:
            if dispatch.engine == "pandas":
                from ..engine.pandas_engine import run_pandas_backtest

                test_provider = globals().get("_TEST_PROVIDER")
                result = run_pandas_backtest(
                    ctx=ctx,
                    provider=test_provider,
                    user_globals=user_globals,
                    protocol=dispatch.protocol,
                    source=code,
                    tenant_id=req.get("tenant_id"),
                    user_id=req.get("user_id"),
                    pool_snapshot=req.get("pool_snapshot"),
                    publisher=publisher,
                    use_vectorized=runtime_config.get("use_vectorized"),
                    execution_mode=execution_mode,
                    expected_data_digest=runtime_config.get("expected_data_digest"),
                    min_commission=float(runtime_config.get("min_commission", 5.0)),
                    require_historical_status=runtime_config.get("require_historical_status") is True,
                    quantdb_topk=runtime_config.get("quantdb_topk"),
                    quantdb_topk_pred_path=runtime_config.get("quantdb_topk_pred_path"),
                    model_pred_path=runtime_config.get("model_pred_path"),
                    model_id=runtime_config.get("model_id"),
                    topk_n_drop=runtime_config.get("topk_n_drop", 0),
                    topk_rebalance_days=runtime_config.get("topk_rebalance_days", 1),
                    topk_policy=runtime_config.get("topk_policy"),
                )
            else:
                # Qlib provider is lazy and only constructed for the legacy
                # Strategy Lab Qlib-compatible worker path.
                provider = _resolve_provider(req, qlib_data_path)
                from ..engine.loop import run_backtest

                result = run_backtest(
                    ctx=ctx,
                    provider=provider,
                    user_globals=user_globals,
                    publisher=publisher,
                )
        except Exception as e:
            tb = traceback.format_exc()
            return _fail(
                run_id,
                publisher,
                started_at,
                code,
                params,
                str(e),
                tb,
                ctx=ctx,
                exit_code=1,
            )

        result.run_id = run_id
        result.script_sha = compute_script_sha(code, params)
        result.config = {**ctx.to_config_dict(), **(result.config or {})}
        # Re-attach data_snapshot_at via provider helper if present
        try:
            if dispatch.engine == "qlib":
                from ..engine.data_provider import data_snapshot_at

                result.data_snapshot_at = data_snapshot_at(qlib_data_path)
        except Exception:
            pass

        result.logs = list(ctx._logs)
        result.overlays = {
            "lines": list(ctx._plot_lines),
            "markers": list(ctx._plot_markers),
        }
        store_result(result)
        publisher.publish(Phase.done, 100.0, "ok")
        publisher.set_status(
            RunStatus.success,
            finished_at=time.time(),
            elapsed_sec=result.elapsed_sec,
            n_trades=result.metrics.n_trades,
            cum_return=result.metrics.cum_return,
        )
        return 0

    except ASTCheckError as e:
        return _fail(
            run_id, publisher, started_at, code, params, str(e), "", exit_code=1
        )
    except Exception as e:
        return _fail(
            run_id,
            publisher,
            started_at,
            code,
            params,
            str(e),
            traceback.format_exc(),
            exit_code=2,
        )


def _resolve_provider(req: dict[str, Any], qlib_data_path: str | None) -> Any:
    """Worker uses real Qlib by default; tests patch ``runner.worker._TEST_PROVIDER``."""
    test_provider = globals().get("_TEST_PROVIDER")
    if test_provider is not None:
        return test_provider
    from ..engine.data_provider import QlibProvider

    return QlibProvider(data_path=qlib_data_path)


def _fail(
    run_id: str,
    publisher: ProgressPublisher,
    started_at: float,
    code: str,
    params: dict[str, Any],
    err: str,
    tb: str,
    *,
    ctx: Context | None = None,
    exit_code: int = 1,
) -> int:
    finished_at = time.time()
    result = RunResult(
        run_id=run_id,
        status="failed",
        error=err,
        error_traceback=tb,
        config=ctx.to_config_dict() if ctx is not None else {},
        script_sha=compute_script_sha(code, params),
        elapsed_sec=round(finished_at - started_at, 3),
        started_at=started_at,
        finished_at=finished_at,
    )
    if ctx is not None:
        result.logs = list(ctx._logs)
    store_result(result)
    publisher.publish(Phase.done, 100.0, f"failed: {err[:120]}")
    publisher.set_status(RunStatus.failed, finished_at=finished_at, error=err)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    if os.getenv("USER_CODE_OUTPUT_DIR"):
        from pathlib import Path

        raw = Path("/input/request.json").read_text(encoding="utf-8")
    else:
        raw = sys.stdin.read()
    if not raw.strip():
        print("worker: empty stdin, expected JSON RunRequest", file=sys.stderr)
        return 2
    try:
        req = json.loads(raw)
    except Exception as e:
        print(f"worker: bad request JSON: {e}", file=sys.stderr)
        return 2
    if os.getenv("USER_CODE_OUTPUT_DIR") and req.get("mode") in {"overfit", "single"}:
        try:
            assert_safe(req["code"])
            if req["mode"] == "overfit":
                from ..overfit.runner import run_overfit_check
                from .file_sink import sandbox_sink

                report = run_overfit_check(req["code"]).to_dict()
                sandbox_sink().set(
                    "report", json.dumps({"run_id": req["run_id"], "report": report})
                )
            else:
                from ..overfit.runner import _run_one

                result = _run_one(
                    req["code"], start=req.get("start"), end=req.get("end")
                )
                if result is None:
                    raise RuntimeError("Scan backtest failed")
                result.run_id = req["run_id"]
                store_result(result)
            return 0
        except Exception:
            logger.exception("Sandbox operation failed")
            return 1
    return run_request(req)


if __name__ == "__main__":
    sys.exit(main())
