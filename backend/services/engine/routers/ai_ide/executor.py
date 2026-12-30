import ast
import asyncio
import hashlib
import logging
import os
import sys
import uuid
import re
import time
from typing import Dict, Any, Optional, List

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

logger = logging.getLogger("AI-IDE-Executor")
router = APIRouter()


class SyntaxCheckRequest(BaseModel):
    code: str | None = None
    content: str | None = None


@router.post("/check-syntax")
async def check_syntax(request: Request, item: SyntaxCheckRequest):
    """
    检查 Python 代码语法是否正确。
    """
    try:
        code = item.code or item.content
        if not code:
            return {"valid": True}  # 空代码视为通过

        ast.parse(code)
        return {"valid": True}
    except SyntaxError as e:
        return {
            "valid": False,
            "error": str(e),
            "line": e.lineno,
            "offset": e.offset,
            "text": e.text,
        }
    except Exception as e:
        return {"valid": False, "error": f"Internal error during syntax check: {e}"}


from backend.shared.strategy_storage import get_strategy_storage_service

# 存储执行任务状态
jobs = {}

_DEFAULT_IMAGE = os.getenv("AI_IDE_RUNNER_IMAGE", "quantmind-oss:latest")
_IMAGE = _DEFAULT_IMAGE
_NETWORK = os.getenv("AI_IDE_DOCKER_NETWORK", "quantmind_quantmind-net")
_SMOKE_CACHE_TTL = int(os.getenv("AI_IDE_SMOKE_CACHE_TTL_SECONDS", "1800"))
_SMOKE_ALLOW_PULL = os.getenv(
    "AI_IDE_SMOKE_ALLOW_PULL", "true"
).strip().lower() not in {"0", "false", "no"}
_SMOKE_IMPORTS = [
    item.strip()
    for item in os.getenv("AI_IDE_SMOKE_IMPORTS", "numpy,pandas").split(",")
    if item.strip()
]
_SMOKE_OPTIONAL_IMPORTS = [
    item.strip()
    for item in os.getenv("AI_IDE_SMOKE_OPTIONAL_IMPORTS", "").split(",")
    if item.strip()
]
_SMOKE_CACHE: dict[str, dict[str, Any]] = {}

# 使用共享卷目录，以便 Docker 宿主机能看到并挂载到下级容器
TMP_ROOT = os.getenv("AI_IDE_TEMP_DIR", "/app/db/ai_ide_tmp")
HOST_PROJECT_PATH = os.getenv("HOST_PROJECT_PATH", "/home/quantmind")


def _build_runner_environment(
    user_id: str, request_meta: dict[str, Any] | None = None
) -> dict[str, str]:
    request_meta = request_meta or {}
    # Normalize provider_uri: frontend sends relative paths like "db/qlib_data/hk_data"
    # but container expects absolute paths like "/app/db/qlib_data/hk_data"
    provider_uri = str(request_meta.get("qlib_provider_uri") or "").strip()
    if provider_uri and not provider_uri.startswith("/"):
        provider_uri = f"/app/{provider_uri}"
    if not provider_uri:
        provider_uri = "/app/db/qlib_data"

    # Compute market-specific default pred path
    # （pred 仍按调用方给定的旧容器约定解析，不随缓存归一改位置）
    default_pred = os.path.join(provider_uri, "predictions", "pred.pkl")

    # 用户策略里的 qlib.init 必须与引擎读同一份缓存：旧前端传的是历史容器路径
    # /app/db/qlib_data，而系统实际解析/维护的是 /data/qlib/{market}_data。
    try:
        from backend.shared.qlib_paths import fallback_to_ready_provider_uri

        ready_uri = fallback_to_ready_provider_uri(provider_uri)
        if ready_uri != provider_uri:
            logger.warning(
                "AI-IDE provider_uri 未就绪，回退到可用缓存目录: %s -> %s",
                provider_uri,
                ready_uri,
            )
        provider_uri = ready_uri
    except Exception as exc:  # noqa: BLE001
        logger.warning("AI-IDE provider_uri 归一失败，沿用原路径: %s", exc)
    env = {
        "PYTHONPATH": "/app",
        "PYTHONUNBUFFERED": "1",
        "TZ": os.getenv("TZ") or "Asia/Shanghai",
        "USER_ID": user_id,
        "TENANT_ID": os.getenv("TENANT_ID", "default"),
        "QLIB_DATA_PATH": provider_uri,
        "QLIB_PRED_PATH": os.getenv("AI_IDE_PRED_PATH", default_pred),
        "QLIB_BACKTEST_RESULT_DIR": (
            os.getenv("QLIB_BACKTEST_RESULT_DIR") or "/data/backtest_results"
        ),
        "QUANTDB_READ_BACKEND": os.getenv("QUANTDB_READ_BACKEND", "parquet"),
        "AI_IDE_BACKTEST_LEASED": "true",
        "AI_IDE_ALLOW_FEATURE_SIGNAL_FALLBACK": os.getenv(
            "AI_IDE_ALLOW_FEATURE_SIGNAL_FALLBACK", "false"
        ),
        "AI_IDE_BACKTEST_VECTORIZED": os.getenv(
            "AI_IDE_BACKTEST_VECTORIZED", "false"
        ),
    }
    meta_env_map = {
        "model_id": "AI_IDE_BACKTEST_MODEL_ID",
        "strategy_id": "AI_IDE_BACKTEST_STRATEGY_ID",
        "run_id": "AI_IDE_BACKTEST_RUN_ID",
        "qlib_provider_uri": "AI_IDE_BACKTEST_PROVIDER_URI",
        "qlib_region": "AI_IDE_BACKTEST_REGION",
        "benchmark": "AI_IDE_BACKTEST_BENCHMARK",
    }
    for meta_key, env_key in meta_env_map.items():
        value = str(request_meta.get(meta_key) or "").strip()
        if value:
            env[env_key] = value
    # runner 脚本优先读 AI_IDE_BACKTEST_PROVIDER_URI，这里必须用归一后的值，
    # 否则子容器里的用户代码又会去读那份没人同步的旧缓存
    if env.get("AI_IDE_BACKTEST_PROVIDER_URI"):
        env["AI_IDE_BACKTEST_PROVIDER_URI"] = provider_uri
    passthrough_keys = [
        "APP_EDITION",
        "APP_ENV",
        "DB_DRIVER",
        "DB_HOST",
        "DB_PORT",
        "DB_NAME",
        "DB_USER",
        "DB_PASSWORD",
        "DATABASE_URL",
        "REDIS_HOST",
        "REDIS_PORT",
        "REDIS_PASSWORD",
        "SECRET_KEY",
        "JWT_SECRET_KEY",
        "INTERNAL_CALL_SECRET",
        "STORAGE_MODE",
        "STORAGE_ROOT",
        "DASHSCOPE_API_KEY",
        "QWEN_API_KEY",
        "AI_STRATEGY_TOTAL_MV_PER_YI",
        "MARGIN_STOCK_POOL_PATH",
        "STRATEGY_TEMPLATES_DIR",
        "QM_QUANTDB_DATA_DIR",
        "QUANTDB_STATE_DIR",
        "QM_REPORTS_DIR",
        "QM_REPORT_ARCHIVE_DIR",
        "QLIB_BACKTEST_KERNELS",
        "QLIB_ALLOW_FEATURE_SIGNAL_FALLBACK",
        "QLIB_BACKTEST_REQUIRE_PRED",
        "QLIB_SIGNAL_MIN_DATES",
        "QLIB_SIGNAL_MIN_INSTRUMENTS",
        "QLIB_SIGNAL_MAX_NAN_RATIO",
        "PANDAS_BACKTEST_ENABLED",
        "PANDAS_BACKTEST_AUTO_ROUTE",
        "PANDAS_BACKTEST_VECTORIZED_ENABLED",
        "PANDAS_MODEL_TOPK_PILOT_ENABLED",
        "AI_IDE_BACKTEST_ENGINE",
        "AI_IDE_BACKTEST_MODEL_PRED_FILE",
        "AI_IDE_BACKTEST_DEAL_PRICE",
        "AI_IDE_BACKTEST_SIGNAL_LAG_DAYS",
        "AI_IDE_BACKTEST_START_DATE",
        "AI_IDE_BACKTEST_END_DATE",
        "AI_IDE_BACKTEST_INITIAL_CAPITAL",
        "AI_IDE_BACKTEST_UNIVERSE",
        "AI_IDE_BACKTEST_COMMISSION",
        "AI_IDE_BACKTEST_MIN_COMMISSION",
        "AI_IDE_BACKTEST_STAMP_DUTY",
        "AI_IDE_BACKTEST_TRANSFER_FEE",
        "AI_IDE_BACKTEST_MIN_TRANSFER_FEE",
        "AI_IDE_BACKTEST_IMPACT_COST_COEFFICIENT",
        "AI_IDE_BACKTEST_RISK_FREE_RATE",
    ]
    for key in passthrough_keys:
        value = os.getenv(key)
        if value is not None:
            env[key] = value
    return env


class StartRequest(BaseModel):
    file_id: str | None = None
    path: str | None = None  # 兼容前端字段，通常即 ID
    content: str | None = None  # 运行未保存的代码
    code: str | None = None  # 兼容前端字段
    filename: str | None = None  # 辅助文件名
    runner_image: str | None = None  # 可显式切换临时验证镜像
    strategy_id: str | None = None
    model_id: str | None = None
    run_id: str | None = None
    qlib_provider_uri: str | None = None
    qlib_region: str | None = None
    benchmark: str | None = None


class SmokeImageRequest(BaseModel):
    image: str | None = None
    strict: bool = False
    imports: list[str] | None = None
    optional_imports: list[str] | None = None
    cache_bypass: bool = False


def _is_docstring_expr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(getattr(node, "value", None), ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_main_guard(node: ast.AST) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if (
        not isinstance(test, ast.Compare)
        or len(test.ops) != 1
        or len(test.comparators) != 1
    ):
        return False
    left = test.left
    comparator = test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and isinstance(test.ops[0], ast.Eq)
        and isinstance(comparator, ast.Constant)
        and comparator.value == "__main__"
    )


def _analyze_execution_entrypoint(code: str) -> dict[str, Any]:
    tree = ast.parse(code)
    info = {
        "has_main_guard": False,
        "has_top_level_exec": False,
        "function_names": [],
        "class_names": [],
        "has_strategy_config": False,
        "has_get_strategy_config": False,
        "has_get_strategy_instance": False,
    }

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info["function_names"].append(node.name)
            if node.name == "get_strategy_config":
                info["has_get_strategy_config"] = True
            if node.name == "get_strategy_instance":
                info["has_get_strategy_instance"] = True
            continue

        if isinstance(node, ast.ClassDef):
            info["class_names"].append(node.name)
            continue

        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "STRATEGY_CONFIG":
                    info["has_strategy_config"] = True
                    break
            continue

        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "STRATEGY_CONFIG"
        ):
            info["has_strategy_config"] = True
            continue

        if _is_docstring_expr(node):
            continue
        if _is_main_guard(node):
            info["has_main_guard"] = True
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Pass)):
            continue

        info["has_top_level_exec"] = True

    # Pandas SDK 协议识别（与回测中心 / 模拟盘同源）
    protocol_kind = None
    has_pandas_entry = False
    try:
        from backend.shared.strategy_runtime.protocol import classify_strategy_protocol

        inspection = classify_strategy_protocol(code)
        protocol_kind = inspection.kind
        has_pandas_entry = inspection.kind in {
            "pandas_signal",
            "pandas_event",
            "sandbox_sdk",
        }
    except Exception:  # noqa: BLE001
        pass
    info["protocol"] = protocol_kind
    info["has_pandas_entry"] = has_pandas_entry

    # 更新 runnable 判断：Pandas SDK 与模块型策略均视为可运行
    info["runnable"] = bool(
        info["has_main_guard"]
        or info["has_top_level_exec"]
        or "main" in info["function_names"]
        or "run" in info["function_names"]
        or info["has_strategy_config"]
        or info["has_get_strategy_config"]
        or info["has_get_strategy_instance"]
        or has_pandas_entry
    )
    return info


def _build_runnable_error(info: dict[str, Any]) -> str:
    details: list[str] = []
    if info.get("has_strategy_config"):
        details.append("已检测到 STRATEGY_CONFIG")
    if info.get("has_get_strategy_config"):
        details.append("已检测到 get_strategy_config()")
    if info.get("has_get_strategy_instance"):
        details.append("已检测到 get_strategy_instance()")
    if info.get("class_names"):
        details.append(f"策略类: {', '.join(info['class_names'][:3])}")
    if info.get("function_names"):
        details.append(f"函数: {', '.join(info['function_names'][:5])}")

    # 如果是模块型策略，不再报错，而是提示将使用兼容模式
    if (
        info.get("has_strategy_config")
        or info.get("has_get_strategy_config")
        or info.get("has_get_strategy_instance")
    ):
        return (
            "当前策略文件是模块型策略，AI-IDE 将使用回测中心兼容模式执行。"
            f"（{'；'.join(details)}）"
        )

    suffix = f"（{'；'.join(details)}）" if details else ""
    return (
        "当前策略文件是模块型策略或配置文件，不包含可直接执行入口。"
        "AI-IDE 运行器只会执行脚本入口（main/run 或 if __name__ == '__main__'），"
        "不会自动替你启动 Qlib 回测。"
        f"{suffix}"
    )


def _normalize_image_ref(image: str | None) -> str:
    normalized = str(image or "").strip()
    return normalized or _DEFAULT_IMAGE


def _build_smoke_script(
    mandatory_imports: list[str], optional_imports: list[str], strict: bool
) -> str:
    mandatory_repr = repr([item for item in mandatory_imports if item])
    optional_repr = repr([item for item in optional_imports if item])
    strict_flag = "True" if strict else "False"
    return f"""import importlib
import platform
import sys
import traceback

MANDATORY_IMPORTS = {mandatory_repr}
OPTIONAL_IMPORTS = {optional_repr}
STRICT = {strict_flag}

print(f"[SMOKE] python={{sys.version.replace(chr(10), ' ')}}")
print(f"[SMOKE] platform={{platform.platform()}}")
print(f"[SMOKE] strict={{STRICT}}")

for module_name in MANDATORY_IMPORTS:
    try:
        importlib.import_module(module_name)
        print(f"[SMOKE] import ok: {{module_name}}")
    except Exception as exc:
        print(f"[ERROR] mandatory import failed: {{module_name}}: {{exc}}")
        traceback.print_exc()
        raise

failed_optional = []
for module_name in OPTIONAL_IMPORTS:
    try:
        importlib.import_module(module_name)
        print(f"[SMOKE] optional import ok: {{module_name}}")
    except Exception as exc:
        failed_optional.append(module_name)
        print(f"[WARN] optional import failed: {{module_name}}: {{exc}}")

if STRICT and failed_optional:
    raise RuntimeError(f"optional imports failed: {{', '.join(failed_optional)}}")

print("[SMOKE] smoke test completed")
"""


def _smoke_cache_key(
    image_id: str,
    mandatory_imports: list[str],
    optional_imports: list[str],
    strict: bool,
) -> str:
    payload = "|".join(
        [
            str(image_id or "").strip(),
            ",".join(sorted([item for item in mandatory_imports if item])),
            ",".join(sorted([item for item in optional_imports if item])),
            "strict" if strict else "loose",
        ]
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


async def _cleanup_job_artifacts(job_info: dict[str, Any]) -> None:
    for key in ("file", "runner", "smoke"):
        path = job_info.get(key)
        if not path:
            continue
        if os.path.isfile(path):
            try:
                os.remove(path)
            except Exception:
                pass
        elif os.path.isdir(path):
            # Docker 有时会把挂载点创建为目录，需要清理
            try:
                import shutil
                shutil.rmtree(path, ignore_errors=True)
            except Exception:
                pass


async def _resolve_docker_image(client, image_ref: str):
    from docker.errors import ImageNotFound

    normalized = _normalize_image_ref(image_ref)
    try:
        return await asyncio.to_thread(client.images.get, normalized)
    except ImageNotFound:
        if not _SMOKE_ALLOW_PULL:
            raise
        logger.info(
            "Image %s not found locally, pulling for smoke validation", normalized
        )
        return await asyncio.to_thread(client.images.pull, normalized)


async def _run_image_smoke_check(
    client,
    image_ref: str,
    queue: asyncio.Queue,
    *,
    strict: bool = False,
    mandatory_imports: list[str] | None = None,
    optional_imports: list[str] | None = None,
    cache_bypass: bool = False,
    smoke_name_prefix: str = "qm-ide-smoke",
) -> dict[str, Any]:
    mandatory = [item for item in (mandatory_imports or _SMOKE_IMPORTS) if item]
    optional = [item for item in (optional_imports or _SMOKE_OPTIONAL_IMPORTS) if item]
    normalized_image = _normalize_image_ref(image_ref)
    image_obj = await _resolve_docker_image(client, normalized_image)
    image_attrs = getattr(image_obj, "attrs", {}) or {}
    image_id = str(
        getattr(image_obj, "id", "") or image_attrs.get("Id") or normalized_image
    ).strip()
    cache_key = _smoke_cache_key(image_id, mandatory, optional, strict)
    now = time.time()
    cache_entry = _SMOKE_CACHE.get(cache_key)
    if (
        not cache_bypass
        and cache_entry
        and now - float(cache_entry.get("checked_at", 0)) <= _SMOKE_CACHE_TTL
        and cache_entry.get("ok")
    ):
        await queue.put(f"[SMOKE] 使用缓存结果跳过镜像检查: {normalized_image}")
        return cache_entry

    smoke_id = str(uuid.uuid4())
    smoke_name = f"{smoke_name_prefix}-{smoke_id[:8]}"
    smoke_root = os.path.join(TMP_ROOT, "smoke")
    os.makedirs(smoke_root, exist_ok=True)
    smoke_script_path = os.path.join(smoke_root, f"{smoke_id}_smoke.py")
    smoke_logs: list[str] = []
    result: dict[str, Any] = {
        "ok": False,
        "image": normalized_image,
        "image_id": image_id,
        "container_id": None,
        "digest": None,
        "duration_ms": 0,
        "logs": smoke_logs,
        "warnings": [],
        "stage": "prepare",
        "error": None,
    }

    with open(smoke_script_path, "w", encoding="utf-8") as f:
        f.write(_build_smoke_script(mandatory, optional, strict))

    start_ts = time.time()
    container = None
    try:
        container = await asyncio.to_thread(
            client.containers.run,
            normalized_image,
            command=["python", "-u", "/tmp/smoke.py"],
            name=smoke_name,
            detach=True,
            volumes={smoke_script_path: {"bind": "/tmp/smoke.py", "mode": "ro"}},
            read_only=True,
            network_mode="none",
            tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
            mem_limit="256m",
            cpu_quota=50000,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            environment={
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        result["container_id"] = getattr(container, "short_id", None) or getattr(
            container, "id", None
        )
        result["stage"] = "stream"

        loop = asyncio.get_running_loop()

        def stream_logs():
            try:
                for line in container.logs(stream=True, follow=True):
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    smoke_logs.append(text)
                    loop.call_soon_threadsafe(queue.put_nowait, text)
            except Exception as le:
                logger.error("Smoke log streaming error: %s", le, exc_info=True)
                smoke_logs.append(f"[ERROR] smoke log streaming error: {le}")
                loop.call_soon_threadsafe(
                    queue.put_nowait, f"[ERROR] smoke log streaming error: {le}"
                )

        await asyncio.to_thread(stream_logs)
        result["stage"] = "wait"
        wait_result = await asyncio.to_thread(container.wait)
        exit_code = int(wait_result.get("StatusCode", 0) or 0)
        result["duration_ms"] = int((time.time() - start_ts) * 1000)
        if exit_code != 0:
            result["stage"] = "exit"
            result["error"] = f"smoke container exit code {exit_code}"
            raise RuntimeError(f"smoke container exited with code {exit_code}")

        result["ok"] = True
        result["stage"] = "ok"
        repo_digests = (
            image_attrs.get("RepoDigests") if isinstance(image_attrs, dict) else None
        )
        result["digest"] = (
            repo_digests[0] if isinstance(repo_digests, list) and repo_digests else None
        )
        await queue.put(
            f"[SMOKE] 镜像验证通过: image={normalized_image}, container={result['container_id']}, digest={result['digest'] or image_id}"
        )
        _SMOKE_CACHE[cache_key] = {**result, "checked_at": time.time()}
        return _SMOKE_CACHE[cache_key]
    except Exception as exc:
        result["duration_ms"] = int((time.time() - start_ts) * 1000)
        result["error"] = str(exc)
        await queue.put(f"[ERROR] [SMOKE] 镜像验证失败: {exc}")
        logger.error(
            "Runner image smoke failed: image=%s stage=%s error=%s",
            normalized_image,
            result["stage"],
            exc,
            exc_info=True,
        )
        return result
    finally:
        if container is not None:
            try:
                await asyncio.to_thread(container.remove, force=True)
            except Exception:
                pass
        try:
            if os.path.exists(smoke_script_path):
                os.remove(smoke_script_path)
        except Exception:
            pass


def _build_runner_script() -> str:
    return r'''import ast
import importlib.util
import inspect
import os
import pathlib
import runpy
import sys
import traceback

STRATEGY_PATH = "/app/strategy.py"
try:
    from backend.shared.qlib_paths import fallback_to_ready_provider_uri as _fallback_qlib

    QLIB_DATA_PATH = _fallback_qlib(os.getenv("AI_IDE_BACKTEST_PROVIDER_URI", ""))
except Exception:  # noqa: BLE001
    QLIB_DATA_PATH = os.getenv("AI_IDE_BACKTEST_PROVIDER_URI", "/app/db/qlib_data")


def _is_docstring_expr(node):
    return isinstance(node, ast.Expr) and isinstance(getattr(node, "value", None), ast.Constant) and isinstance(
        node.value.value, str
    )


def _is_main_guard(node):
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    left = test.left
    comparator = test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and isinstance(test.ops[0], ast.Eq)
        and isinstance(comparator, ast.Constant)
        and comparator.value == "__main__"
    )


def _analyze(code):
    tree = ast.parse(code)
    info = {
        "has_main_guard": False,
        "has_top_level_exec": False,
        "function_names": [],
        "has_strategy_config": False,
        "has_get_strategy_config": False,
        "has_get_strategy_instance": False,
    }
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info["function_names"].append(node.name)
            if node.name == "get_strategy_config":
                info["has_get_strategy_config"] = True
            if node.name == "get_strategy_instance":
                info["has_get_strategy_instance"] = True
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "STRATEGY_CONFIG":
                    info["has_strategy_config"] = True
                    break
            continue
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "STRATEGY_CONFIG":
            info["has_strategy_config"] = True
            continue
        if _is_docstring_expr(node) or isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef, ast.Pass)):
            continue
        if _is_main_guard(node):
            info["has_main_guard"] = True
            continue
        info["has_top_level_exec"] = True
    info["runnable"] = bool(
        info["has_main_guard"]
        or info["has_top_level_exec"]
        or "main" in info["function_names"]
        or "run" in info["function_names"]
        or info["has_strategy_config"]
        or info["has_get_strategy_config"]
        or info["has_get_strategy_instance"]
    )
    return info


def _load_module(path):
    spec = importlib.util.spec_from_file_location("ai_ide_strategy", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载策略模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _call_callable(module, name):
    fn = getattr(module, name, None)
    if not callable(fn):
        return False
    print(f"[SYSTEM] 调用 {name}() 入口")
    result = fn()
    if inspect.isawaitable(result):
        import asyncio

        asyncio.run(result)
    return True


def _init_qlib():
    """初始化 Qlib"""
    import qlib
    from qlib.data import D

    provider_uri = QLIB_DATA_PATH
    region = os.getenv("AI_IDE_BACKTEST_REGION") or "cn"
    if not os.path.exists(provider_uri):
        print(f"[ERROR] Qlib 数据目录不存在: {provider_uri}")
        return False

    print(f"[SYSTEM] 初始化 Qlib: provider_uri={provider_uri}, region={region}")
    qlib.init(provider_uri=provider_uri, region=region)
    print("[SYSTEM] Qlib 初始化成功")
    return True


def _require_ai_ide_user_id() -> str:
    """AI-IDE 本地回测必须携带真实用户身份，拒绝占位值。

    fail-closed：USER_ID 缺失/空/"default"/全零时直接抛错，
    禁止回测落盘到 data/backtest_results/default/default 孤儿目录
    （对账端拒绝猜测归属，会把 storage_quota_state.ready 打回 FALSE，
    全站配额写盘被拒）。
    """
    from backend.shared.utils import normalize_user_id

    raw = (os.getenv("USER_ID") or "").strip()
    normalized = normalize_user_id(raw) if raw else ""
    if not normalized or normalized in {"default", "00000000"}:
        raise RuntimeError(
            "AI_IDE backtest requires a real USER_ID "
            "(refusing placeholder 'default'); "
            "set USER_ID to the authenticated user before running"
        )
    return normalized


def _run_module_backtest(module):
    """执行模块型策略（回测中心兼容模式）"""
    import json
    from datetime import datetime, timedelta

    # 1. 获取策略配置
    config = None
    if callable(getattr(module, "get_strategy_config", None)):
        try:
            config = module.get_strategy_config()
            print("[SYSTEM] 通过 get_strategy_config() 获取策略配置")
        except Exception as exc:
            print(f"[ERROR] get_strategy_config() 执行失败: {exc}")
            traceback.print_exc()
            return 2
    elif isinstance(getattr(module, "STRATEGY_CONFIG", None), dict):
        config = module.STRATEGY_CONFIG
        print("[SYSTEM] 通过 STRATEGY_CONFIG 获取策略配置")

    if not isinstance(config, dict):
        print("[ERROR] 无法获取有效的策略配置 (dict)")
        return 2

    class_name = config.get("class", "<unknown>")
    module_path = config.get("module_path", "")
    kwargs = config.get("kwargs", {})

    print(f"[SYSTEM] 策略配置: class={class_name}, module_path={module_path}")
    print(f"[SYSTEM] 策略参数: {json.dumps(kwargs, ensure_ascii=False, default=str)}")

    # 2. 初始化 Qlib
    if not _init_qlib():
        return 2

    # 3. 从环境变量获取回测参数（由 AI-IDE 前端/后端注入）
    start_date = os.getenv("AI_IDE_BACKTEST_START_DATE", (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d"))
    end_date = os.getenv("AI_IDE_BACKTEST_END_DATE", datetime.now().strftime("%Y-%m-%d"))
    initial_capital = float(os.getenv("AI_IDE_BACKTEST_INITIAL_CAPITAL", "1000000"))
    universe = os.getenv("AI_IDE_BACKTEST_UNIVERSE", "all")
    benchmark = os.getenv("AI_IDE_BACKTEST_BENCHMARK", "SH000300")
    model_id = os.getenv("AI_IDE_BACKTEST_MODEL_ID", "").strip() or None
    strategy_id = os.getenv("AI_IDE_BACKTEST_STRATEGY_ID", "").strip() or None
    run_id = os.getenv("AI_IDE_BACKTEST_RUN_ID", "").strip() or None
    commission = float(os.getenv("AI_IDE_BACKTEST_COMMISSION", "0.00025"))
    min_commission = float(os.getenv("AI_IDE_BACKTEST_MIN_COMMISSION", "5.0"))
    stamp_duty = float(os.getenv("AI_IDE_BACKTEST_STAMP_DUTY", "0.0005"))
    transfer_fee = float(os.getenv("AI_IDE_BACKTEST_TRANSFER_FEE", "0.00001"))
    min_transfer_fee = float(os.getenv("AI_IDE_BACKTEST_MIN_TRANSFER_FEE", "0.01"))
    impact_cost_coefficient = float(os.getenv("AI_IDE_BACKTEST_IMPACT_COST_COEFFICIENT", "0.0005"))
    signal_lag_days = int(os.getenv("AI_IDE_BACKTEST_SIGNAL_LAG_DAYS", "1"))
    # deal_price 解析优先级：策略代码显式声明 > 环境变量 > 默认 open（对齐回测中心与 T-1/T 口径）
    _valid_deal_prices = {"open", "close"}
    _code_deal_price = str(
        config.get("deal_price")
        or (kwargs.get("deal_price") if isinstance(kwargs, dict) else "")
        or ""
    ).strip().lower()
    _env_deal_price = os.getenv("AI_IDE_BACKTEST_DEAL_PRICE", "").strip().lower()
    if _code_deal_price in _valid_deal_prices:
        deal_price = _code_deal_price
        deal_price_source = "strategy_code"
    elif _env_deal_price in _valid_deal_prices:
        deal_price = _env_deal_price
        deal_price_source = "env"
    else:
        deal_price = "open"
        deal_price_source = "default"
    risk_free_rate = float(os.getenv("AI_IDE_BACKTEST_RISK_FREE_RATE", "0.02"))
    allow_feature_signal_fallback = os.getenv(
        "AI_IDE_ALLOW_FEATURE_SIGNAL_FALLBACK", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    use_vectorized = os.getenv(
        "AI_IDE_BACKTEST_VECTORIZED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}

    print(
        f"[SYSTEM] 回测参数: {start_date} ~ {end_date}, "
        f"capital={initial_capital}, universe={universe}, "
        f"deal_price={deal_price} (source={deal_price_source}), "
        f"vectorized={use_vectorized}, "
        f"feature_fallback={allow_feature_signal_fallback}, "
        f"result_dir={os.getenv('QLIB_BACKTEST_RESULT_DIR') or '<default>'}"
    )
    if model_id or strategy_id or run_id:
        print(
            "[SYSTEM] 回测上下文: "
            f"model_id={model_id or '<none>'}, "
            f"strategy_id={strategy_id or '<none>'}, "
            f"run_id={run_id or '<none>'}"
        )

    # 4. 直接复用回测中心同一套引擎
    print("[SYSTEM] 使用回测中心同一回测引擎执行")
    try:
        import asyncio

        from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest
        from backend.services.engine.qlib_app.services.backtest_service import (
            QlibBacktestService,
        )

        request = QlibBacktestRequest(
            strategy_type="CustomStrategy",
            strategy_content=pathlib.Path(STRATEGY_PATH).read_text(encoding="utf-8"),
            strategy_params=dict(kwargs or {}),
            model_id=model_id,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            benchmark=benchmark,
            universe=universe,
            commission=commission,
            min_commission=min_commission,
            stamp_duty=stamp_duty,
            transfer_fee=transfer_fee,
            min_transfer_fee=min_transfer_fee,
            impact_cost_coefficient=impact_cost_coefficient,
            user_id=_require_ai_ide_user_id(),
            tenant_id=(os.getenv("TENANT_ID", "default").strip() or "default"),
            strategy_id=strategy_id,
            signal_lag_days=signal_lag_days,
            deal_price=deal_price,
            risk_free_rate=risk_free_rate,
            allow_feature_signal_fallback=allow_feature_signal_fallback,
            qlib_provider_uri=QLIB_DATA_PATH,
            qlib_region=os.getenv("AI_IDE_BACKTEST_REGION"),
            # 与回测中心 Qlib 口径对齐：默认走 step 逐日撮合模式，
            # 仅在显式设置 AI_IDE_BACKTEST_VECTORIZED=true 时启用向量化引擎。
            use_vectorized=use_vectorized,
        )

        print("[SYSTEM] 开始执行回测...")
        result = asyncio.run(QlibBacktestService().run_backtest(request))
    except Exception as e:
        print(f"\n[ERROR] 回测执行失败: {e}")
        traceback.print_exc()
        return 2

    if getattr(result, "status", "") != "completed":
        print(f"\n[ERROR] 回测未完成: status={getattr(result, 'status', '<unknown>')}")
        if getattr(result, "error_message", None):
            print(f"[ERROR] {result.error_message}")
        if getattr(result, "full_error", None):
            print(result.full_error)
        return 2

    print(f"\n{'='*60}")
    print(f"[RESULT] 回测完成 (耗时: {float(getattr(result, 'execution_time', 0.0) or 0.0):.2f}s)")
    print(f"{'='*60}")
    print(f"[RESULT] annual_return: {float(getattr(result, 'annual_return', 0.0) or 0.0):.4f}")
    print(f"[RESULT] sharpe_ratio: {float(getattr(result, 'sharpe_ratio', 0.0) or 0.0):.4f}")
    print(f"[RESULT] max_drawdown: {float(getattr(result, 'max_drawdown', 0.0) or 0.0):.4f}")
    if getattr(result, "total_return", None) is not None:
        print(f"[RESULT] total_return: {float(result.total_return or 0.0):.4f}")
    if getattr(result, "win_rate", None) is not None:
        print(f"[RESULT] win_rate: {float(result.win_rate or 0.0):.4f}")
    if getattr(result, "total_trades", None) is not None:
        print(f"[RESULT] total_trades: {int(result.total_trades or 0)}")
    if getattr(result, "profit_factor", None) is not None:
        print(f"[RESULT] profit_factor: {float(result.profit_factor or 0.0):.4f}")
    if getattr(result, "avg_win", None) is not None:
        print(f"[RESULT] avg_win: {float(result.avg_win or 0.0):.4f}")
    print("\n[RESULT] 回测成功")
    return 0


def _resolve_model_pred_file(tenant_id, user_id, model_id):
    explicit = os.getenv("AI_IDE_BACKTEST_MODEL_PRED_FILE", "").strip()
    if explicit and os.path.isfile(explicit):
        return explicit
    if not model_id:
        return None
    candidates = [
        os.path.join("/app/models/users", tenant_id, user_id, model_id),
        os.path.join("/data/models/users", tenant_id, user_id, model_id),
    ]
    for base in candidates:
        for fname in ("pred.parquet", "pred.pkl"):
            path = os.path.join(base, fname)
            if os.path.isfile(path):
                return path
    return None


def _run_pandas_backtest(source, dispatch):
    """优先使用统一 Pandas 引擎执行（与回测中心 / 模拟盘共享 MatchConfig 口径）。"""
    import asyncio

    from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest
    from backend.services.engine.qlib_app.services.pandas_backtest_service import (
        PandasBacktestService,
    )

    user_id = _require_ai_ide_user_id()
    tenant_id = os.getenv("TENANT_ID", "default").strip() or "default"
    model_id = os.getenv("AI_IDE_BACKTEST_MODEL_ID", "").strip() or None
    strategy_id = os.getenv("AI_IDE_BACKTEST_STRATEGY_ID", "").strip() or None

    req_kwargs = {
        "strategy_type": "CustomStrategy",
        "strategy_content": source,
        "engine": "pandas",
        "user_id": user_id,
        "tenant_id": tenant_id,
        "model_id": model_id,
        "strategy_id": strategy_id,
    }
    # 仅透传显式设置的环境变量，未设置字段交由 apply_pandas_request_defaults
    # 自动补齐 MatchConfig 默认口径（close / 0.0003 / 5bps / 100万）及源码日期。
    env_str_map = {
        "start_date": "AI_IDE_BACKTEST_START_DATE",
        "end_date": "AI_IDE_BACKTEST_END_DATE",
        "universe": "AI_IDE_BACKTEST_UNIVERSE",
        "benchmark": "AI_IDE_BACKTEST_BENCHMARK",
        "deal_price": "AI_IDE_BACKTEST_DEAL_PRICE",
    }
    for field_name, env_name in env_str_map.items():
        val = os.getenv(env_name, "").strip()
        if val:
            req_kwargs[field_name] = val
    env_float_map = {
        "initial_capital": "AI_IDE_BACKTEST_INITIAL_CAPITAL",
        "commission": "AI_IDE_BACKTEST_COMMISSION",
        "min_commission": "AI_IDE_BACKTEST_MIN_COMMISSION",
        "stamp_duty": "AI_IDE_BACKTEST_STAMP_DUTY",
        "transfer_fee": "AI_IDE_BACKTEST_TRANSFER_FEE",
        "min_transfer_fee": "AI_IDE_BACKTEST_MIN_TRANSFER_FEE",
        "impact_cost_coefficient": "AI_IDE_BACKTEST_IMPACT_COST_COEFFICIENT",
        "risk_free_rate": "AI_IDE_BACKTEST_RISK_FREE_RATE",
    }
    for field_name, env_name in env_float_map.items():
        val = os.getenv(env_name, "").strip()
        if val:
            req_kwargs[field_name] = float(val)
    lag_raw = os.getenv("AI_IDE_BACKTEST_SIGNAL_LAG_DAYS", "").strip()
    if lag_raw:
        req_kwargs["signal_lag_days"] = int(lag_raw)
    vec_raw = os.getenv("AI_IDE_BACKTEST_VECTORIZED", "").strip().lower()
    if vec_raw in {"1", "true", "yes", "on"}:
        req_kwargs["use_vectorized"] = True
    elif vec_raw in {"0", "false", "no", "off"}:
        req_kwargs["use_vectorized"] = False

    request = QlibBacktestRequest(**req_kwargs)
    if request.uses_event_predictions():
        pred_file = _resolve_model_pred_file(tenant_id, user_id, model_id)
        if not pred_file:
            print(
                f"[ERROR] Pandas 事件策略关联模型 {model_id}，但未找到 mounted pred.parquet/pred.pkl"
            )
            return 2
        request._trusted_model_prediction_file = pred_file
        print(f"[SYSTEM] 已挂载模型预测文件: {pred_file}")

    print(
        f"[SYSTEM] 优先使用 Pandas 统一引擎执行: protocol={dispatch.protocol}, "
        f"model_id={model_id or '<none>'}"
    )
    try:
        result = asyncio.run(PandasBacktestService(offline=True).run_backtest(request))
    except Exception as e:
        print(f"\n[ERROR] Pandas 回测执行失败: {e}")
        traceback.print_exc()
        return 2

    if getattr(result, "status", "") != "completed":
        print(f"\n[ERROR] 回测未完成: status={getattr(result, 'status', '<unknown>')}")
        if getattr(result, "error_message", None):
            print(f"[ERROR] {result.error_message}")
        return 2

    print(
        f"[SYSTEM] Pandas 回测口径: engine=pandas, price_basis=unadjusted, "
        f"deal_price={getattr(result, 'deal_price', None)}, "
        f"signal_lag_days={getattr(result, 'signal_lag_days', None)}"
    )
    print(f"\n{'='*60}")
    print(f"[RESULT] 回测完成 (耗时: {float(getattr(result, 'execution_time', 0.0) or 0.0):.2f}s)")
    print(f"{'='*60}")
    print(f"[RESULT] annual_return: {float(getattr(result, 'annual_return', 0.0) or 0.0):.4f}")
    print(f"[RESULT] sharpe_ratio: {float(getattr(result, 'sharpe_ratio', 0.0) or 0.0):.4f}")
    print(f"[RESULT] max_drawdown: {float(getattr(result, 'max_drawdown', 0.0) or 0.0):.4f}")
    if getattr(result, "total_return", None) is not None:
        print(f"[RESULT] total_return: {float(result.total_return or 0.0):.4f}")
    if getattr(result, "win_rate", None) is not None:
        print(f"[RESULT] win_rate: {float(result.win_rate or 0.0):.4f}")
    if getattr(result, "total_trades", None) is not None:
        print(f"[RESULT] total_trades: {int(result.total_trades or 0)}")
    print("\n[RESULT] 回测成功")
    return 0


def main():
    source = pathlib.Path(STRATEGY_PATH).read_text(encoding="utf-8")
    info = _analyze(source)

    # 优先走 Pandas 统一引擎（pandas_signal / pandas_event / sandbox_sdk）
    requested_engine = os.getenv("AI_IDE_BACKTEST_ENGINE", "auto").strip().lower() or "auto"
    try:
        from backend.shared.strategy_runtime.dispatch import (
            StrategyDispatchError,
            resolve_strategy_dispatch,
        )

        dispatch = resolve_strategy_dispatch(source, requested_engine=requested_engine)
    except StrategyDispatchError as exc:
        print(f"[WARNING] 策略引擎分流跳过: {exc}")
        dispatch = None
    except Exception:  # noqa: BLE001
        dispatch = None

    if dispatch is not None and dispatch.engine == "pandas":
        return _run_pandas_backtest(source, dispatch)

    has_module = bool(
        info.get("has_strategy_config")
        or info.get("has_get_strategy_config")
        or info.get("has_get_strategy_instance")
    )
    has_script = bool(info.get("has_main_guard") or info.get("has_top_level_exec"))
    has_main_fn = "main" in (info.get("function_names") or []) or "run" in (
        info.get("function_names") or []
    )

    # 混用时优先模块回测：LLM 常同时写出 get_strategy_config + main，
    # 旧逻辑会先 runpy 脚本，从而踩 /data/pred/pred.csv 等错误路径。
    if has_module and (has_script or has_main_fn):
        print(
            "[SYSTEM] 同时检测到配置入口与 main/脚本入口，"
            "优先使用回测中心兼容模式（忽略 main）"
        )
        module = _load_module(STRATEGY_PATH)
        return _run_module_backtest(module)

    # 模式 1: 可执行脚本（有 __main__ 或顶层执行）
    if has_script:
        print("[SYSTEM] 检测到可执行脚本入口，开始运行 strategy.py")
        runpy.run_path(STRATEGY_PATH, run_name="__main__")
        return 0

    # 模式 2: 有 main() 或 run() 函数
    module = _load_module(STRATEGY_PATH)
    if _call_callable(module, "main") or _call_callable(module, "run"):
        return 0

    # 模式 3: 模块型策略（回测中心兼容模式）
    if has_module:
        print("[SYSTEM] 检测到模块型策略，启动回测中心兼容模式")
        return _run_module_backtest(module)

    # 无法执行
    print("[ERROR] 当前策略文件没有可识别的执行入口。")
    print("[ERROR] 支持以下模式:")
    print("  1. Pandas SDK 策略: generate(ctx, data) 或 setup(ctx) + on_bar/on_universe")
    print("  2. get_strategy_config() 或 STRATEGY_CONFIG (Qlib 模块型策略)")
    print("  3. if __name__ == '__main__': 或 main() / run() 脚本入口")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _get_user_id(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return str(user.get("user_id") or user.get("sub"))


@router.post("/start")
@router.post("/run-tmp")
async def start_execution(request: Request, item: StartRequest):
    """
    启动执行。针对云端模式进行了对齐，支持 file_id/path 或直接传 content/code。
    """
    try:
        user_id = _get_user_id(request)

        # 1. 提取代码内容
        code = item.code or item.content
        filename = item.filename or "tmp_code.py"

        # 如果没有代码内容，尝试从存储加载
        actual_id = item.file_id or item.path
        if not code and actual_id:
            svc = get_strategy_storage_service()
            # 移除可能存在的 .py 后缀
            sid = actual_id
            if sid.endswith(".py"):
                sid = sid[:-3]

            strategy = await svc.get(sid, user_id=user_id)
            if not strategy:
                raise HTTPException(status_code=404, detail=f"Strategy {sid} not found")
            code = strategy.get("code", "")
            if not item.filename:
                filename = f"{strategy.get('name', 'unnamed')}.py"

        if not code:
            raise HTTPException(
                status_code=422, detail="No code content or valid file_id provided"
            )

        try:
            entrypoint_info = _analyze_execution_entrypoint(code)
        except SyntaxError as e:
            raise HTTPException(
                status_code=422,
                detail=f"策略代码语法错误，无法执行: {e.msg} (line {e.lineno})",
            )
        except Exception as e:
            logger.exception("Execution entrypoint analysis failed")
            raise HTTPException(
                status_code=500, detail=f"Execution analysis failed: {e}"
            )

        if not entrypoint_info.get("runnable"):
            raise HTTPException(
                status_code=422, detail=_build_runnable_error(entrypoint_info)
            )

        # 2. 准备临时运行环境
        tmp_root = TMP_ROOT
        user_tmp_dir = os.path.join(tmp_root, user_id)
        os.makedirs(user_tmp_dir, exist_ok=True)

        safe_filename = "".join([c for c in filename if c.isalnum() or c in "._-"])
        if not safe_filename:
            safe_filename = "tmp_code.py"
        runner_image = _normalize_image_ref(item.runner_image)

        job_id = str(uuid.uuid4())
        file_path = os.path.join(user_tmp_dir, f"{job_id}_{safe_filename}")
        runner_path = os.path.join(user_tmp_dir, f"{job_id}_runner.py")

        with open(file_path, "w", encoding="utf-8") as f:
            f.write(code)
        with open(runner_path, "w", encoding="utf-8") as f:
            f.write(_build_runner_script())

        jobs[job_id] = {
            "status": "running",
            "queue": asyncio.Queue(),
            "user_id": user_id,
            "tenant_id": str(
                (getattr(request.state, "user", None) or {}).get("tenant_id")
                or os.getenv("TENANT_ID", "default")
            ).strip()
            or "default",
            "file": file_path,
            "runner": runner_path,
            "image": runner_image,
            "request_meta": {
                "strategy_id": item.strategy_id,
                "model_id": item.model_id,
                "run_id": item.run_id,
                "qlib_provider_uri": item.qlib_provider_uri,
                "qlib_region": item.qlib_region,
                "benchmark": item.benchmark,
            },
        }

        # 跳过已知生产镜像的 smoke test，避免误报和延迟
        if "quantmind-oss" in runner_image:
            logger.info(f"[SMOKE] 跳过生产镜像 {runner_image} 的验证")
        else:
            smoke_client = None
            try:
                import docker

                smoke_client = docker.from_env()
                smoke_result = await _run_image_smoke_check(
                    smoke_client,
                    runner_image,
                    jobs[job_id]["queue"],
                    strict=False,
                    mandatory_imports=_SMOKE_IMPORTS,
                    optional_imports=_SMOKE_OPTIONAL_IMPORTS,
                )
                if not smoke_result.get("ok"):
                    jobs[job_id]["status"] = "failed"
                    await jobs[job_id]["queue"].put(
                        "[ERROR] AI-IDE 临时镜像验证未通过，已阻断正式执行"
                    )
                    await jobs[job_id]["queue"].put("[EOF]")
                    return {
                        "job_id": job_id,
                        "status": "blocked",
                        "smoke": smoke_result,
                    }
            finally:
                if smoke_client is not None:
                    try:
                        smoke_client.close()
                    except Exception:
                        pass

        # 启动异步任务执行进程
        asyncio.create_task(run_process(job_id, file_path))

        return {"job_id": job_id, "status": "started", "runner_image": runner_image}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Execution start failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/smoke-image")
async def smoke_image(request: Request, item: SmokeImageRequest):
    """
    独立验证 AI-IDE 运行镜像是否可用。
    适合在切换临时镜像后先执行一次，再决定是否运行真实策略。
    """
    try:
        _get_user_id(request)
        import docker

        client = docker.from_env()
        queue: asyncio.Queue = asyncio.Queue()
        try:
            result = await _run_image_smoke_check(
                client,
                item.image or _DEFAULT_IMAGE,
                queue,
                strict=bool(item.strict),
                mandatory_imports=item.imports or _SMOKE_IMPORTS,
                optional_imports=item.optional_imports or _SMOKE_OPTIONAL_IMPORTS,
                cache_bypass=bool(item.cache_bypass),
                smoke_name_prefix="qm-ide-manual-smoke",
            )
            logs: list[str] = []
            while not queue.empty():
                try:
                    logs.append(queue.get_nowait())
                except Exception:
                    break
            result["queued_logs"] = logs
            return result
        finally:
            try:
                client.close()
            except Exception:
                pass
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Image smoke failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/stop/{job_id}")
async def stop_execution(request: Request, job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    user_id = _get_user_id(request)
    job_info = jobs[job_id]

    if job_info["user_id"] != user_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    cancel_event = job_info.get("cancel_event")
    if cancel_event is not None:
        cancel_event.set()
        await job_info["queue"].put("[ERROR] Process terminated by user")
        return {"status": "stopped"}

    container = job_info.get("container")
    if container:
        try:
            import asyncio

            await asyncio.to_thread(container.stop, timeout=5)
            await job_info["queue"].put("[ERROR] Process terminated by user")
            return {"status": "stopped"}
        except Exception as e:
            logger.error(f"Stop container failed: {e}")
            return {"status": "error", "message": str(e)}

    return {"status": "already_stopped"}


@router.get("/logs/{job_id}")
async def get_logs_stream(request: Request, job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    user_id = _get_user_id(request)
    if jobs[job_id]["user_id"] != user_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    async def log_generator():
        queue = jobs[job_id]["queue"]
        while True:
            try:
                line = await queue.get()
                if line == "[EOF]":
                    yield "data: [PROCESS_FINISHED]\n\n"
                    break

                # 兼容原有 SSE 格式
                yield f"data: {line}\n\n"
            except Exception as e:
                yield f"data: [ERROR] Log stream internal error: {e}\n\n"
                break

        # 清理任务
        if job_id in jobs:
            await _cleanup_job_artifacts(jobs[job_id])
            del jobs[job_id]

    return StreamingResponse(log_generator(), media_type="text/event-stream")


async def run_process(job_id: str, file_path: str):
    if job_id not in jobs:
        return

    import docker

    job_info = jobs[job_id]
    queue = job_info["queue"]
    user_id = job_info["user_id"]
    tenant_id = job_info.get("tenant_id") or os.getenv("TENANT_ID", "default")
    runner_path = job_info.get("runner")
    image_ref = _normalize_image_ref(job_info.get("image"))
    request_meta = job_info.get("request_meta") or {}

    # 参考企业版实现：Pandas 策略统一复用回测中心 PandasBacktestService -> container_runner，
    # 共享单一沙箱生命周期、PG/本地结果落盘与模型预测分透传（OSS 版免配额/免租约）。
    try:
        from pathlib import Path
        import threading

        from backend.shared.strategy_runtime.dispatch import (
            StrategyDispatchError,
            resolve_strategy_dispatch,
        )

        strategy_code = Path(file_path).read_text(encoding="utf-8")
        requested_engine = (
            os.getenv("AI_IDE_BACKTEST_ENGINE", "auto").strip().lower() or "auto"
        )
        try:
            dispatch = resolve_strategy_dispatch(
                strategy_code, requested_engine=requested_engine
            )
        except StrategyDispatchError as exc:
            logger.info("AI-IDE strategy dispatch skipped: %s", exc)
            dispatch = None

        if dispatch is not None and dispatch.engine == "pandas":
            from backend.services.engine.qlib_app.schemas.backtest import (
                QlibBacktestRequest,
            )
            from backend.services.engine.qlib_app.services.pandas_backtest_service import (
                PandasBacktestService,
            )

            cancel_event = threading.Event()
            job_info["cancel_event"] = cancel_event
            await queue.put(
                f"[SYSTEM] 检测到 Pandas 协议 ({dispatch.protocol})，"
                "复用回测中心统一沙箱执行（免配额模式，结果将同步写入回测历史）"
            )
            req_kwargs: dict[str, Any] = {
                "strategy_type": "CustomStrategy",
                "strategy_content": strategy_code,
                "engine": "pandas",
                "user_id": user_id,
                "tenant_id": tenant_id,
                "model_id": request_meta.get("model_id") or None,
                "strategy_id": request_meta.get("strategy_id") or None,
            }
            if request_meta.get("benchmark"):
                req_kwargs["benchmark"] = request_meta["benchmark"]
            vec_env = os.getenv("AI_IDE_BACKTEST_VECTORIZED", "").strip().lower()
            if vec_env in {"1", "true", "yes", "on"}:
                req_kwargs["use_vectorized"] = True
            elif vec_env in {"0", "false", "no", "off"}:
                req_kwargs["use_vectorized"] = False
            bt_req = QlibBacktestRequest(**req_kwargs)
            bt_result = await PandasBacktestService(offline=False).run_backtest(
                bt_req,
                require_lease=False,
                execution_task_id=job_id,
                cancel_event=cancel_event,
            )
            if cancel_event.is_set():
                job_info["status"] = "stopped"
                await queue.put("[ERROR] Process terminated by user")
            elif bt_result.status == "completed":
                job_info["status"] = "completed"
                sig_meta = (bt_result.config or {}).get("signal_meta")
                if isinstance(sig_meta, dict):
                    await queue.put(
                        "[SYSTEM] 信号来源: "
                        f"{sig_meta.get('source')} | "
                        f"date_count={sig_meta.get('date_count')} | "
                        f"rows={sig_meta.get('rows_in_range')} | "
                        f"pit_verified={sig_meta.get('pit_verified')}"
                    )
                await queue.put(
                    f"[SYSTEM] 回测已归档: backtest_id={bt_result.backtest_id}"
                )
                await queue.put(
                    f"[RESULT] 回测完成 (耗时: {float(bt_result.execution_time or 0.0):.2f}s)"
                )
                await queue.put(
                    f"[RESULT] annual_return: {float(bt_result.annual_return or 0.0):.4f}"
                )
                await queue.put(
                    f"[RESULT] sharpe_ratio: {float(bt_result.sharpe_ratio or 0.0):.4f}"
                )
                await queue.put(
                    f"[RESULT] max_drawdown: {float(bt_result.max_drawdown or 0.0):.4f}"
                )
                if bt_result.total_return is not None:
                    await queue.put(
                        f"[RESULT] total_return: {float(bt_result.total_return or 0.0):.4f}"
                    )
                if bt_result.win_rate is not None:
                    await queue.put(
                        f"[RESULT] win_rate: {float(bt_result.win_rate or 0.0):.4f}"
                    )
                if bt_result.total_trades is not None:
                    await queue.put(
                        f"[RESULT] total_trades: {int(bt_result.total_trades or 0)}"
                    )
                await queue.put("[RESULT] 回测成功")
            else:
                job_info["status"] = "failed"
                await queue.put(f"[ERROR] 回测未完成: status={bt_result.status}")
                if bt_result.error_message:
                    await queue.put(f"[ERROR] {bt_result.error_message}")
                await queue.put("[ERROR] 进程异常退出 (ExitCode: 2)")
            await queue.put("[EOF]")
            await _cleanup_job_artifacts(job_info)
            job_info.pop("runner", None)
            job_info.pop("cancel_event", None)
            return
    except Exception as exc:
        logger.error("Pandas unified sandbox execution failed: %s", exc, exc_info=True)
        await queue.put(f"[ERROR] Pandas 统一沙箱执行失败: {exc}")
        await queue.put("[EOF]")
        await _cleanup_job_artifacts(job_info)
        job_info.pop("runner", None)
        job_info.pop("cancel_event", None)
        return

    try:
        client = docker.from_env()

        # 计算宿主机上的文件路径 (用于 Docker 挂载)
        # 假设 API 容器内的 /app 对应 宿主机的 {HOST_PROJECT_PATH}
        rel_path = os.path.relpath(file_path, "/app")
        host_script_path = os.path.join(HOST_PROJECT_PATH, rel_path)
        host_runner_path = os.path.join(HOST_PROJECT_PATH, os.path.relpath(runner_path, "/app"))

        # Docker 挂载文件时，如果宿主机文件不存在或是目录，会挂载空目录，
        # 导致容器内 Python 报 "can't find '__main__' module"
        # 需要确保挂载点存在且是普通文件
        # 注意：由于我们在容器内运行，文件路径检查必须用容器路径（/app/...）
        # 因为 HOST_PROJECT_PATH 路径（如 /opt/quantmind）在容器内不可见
        for container_path, label in [(file_path, "strategy.py"), (runner_path, "runner.py")]:
            if os.path.isdir(container_path):
                logger.warning(
                    "Volume mount target is a directory (expected file): %s, removing and recreating", container_path
                )
                import shutil
                shutil.rmtree(container_path, ignore_errors=True)
            if not os.path.exists(container_path):
                # 清理可能残留的空目录
                parent = os.path.dirname(container_path)
                os.makedirs(parent, exist_ok=True)
            elif not os.path.isfile(container_path):
                logger.error("Unexpected mount target type (not file): %s type=%s", container_path, os.path.basename(container_path))

        # 准备挂载 (策略代码 + Qlib 数据)
        volumes = {
            host_script_path: {"bind": "/app/strategy.py", "mode": "ro"},
            host_runner_path: {
                "bind": "/app/runner.py",
                "mode": "ro",
            },
            # 挂载 Qlib 数据目录以便运行回测脚本
            os.path.join(HOST_PROJECT_PATH, "db/qlib_data"): {
                "bind": "/app/db/qlib_data",
                "mode": "ro",
            },
            # 挂载内置模块以便调用
            os.path.join(HOST_PROJECT_PATH, "backend"): {
                "bind": "/app/backend",
                "mode": "ro",
            },
            # 挂载模型目录，确保通过 model_id 解析到的 pred.pkl 对 AI-IDE 子容器可见
            os.path.join(HOST_PROJECT_PATH, "models"): {
                "bind": "/app/models",
                "mode": "ro",
            },
            # 挂载数据根目录，兼容用户模型或本地存储落在 /data 下的场景（只读）
            os.path.join(HOST_PROJECT_PATH, "data"): {
                "bind": "/data",
                "mode": "ro",
            },
            # 单独挂载回测结果目录为可写，与回测中心共用同一持久化目录
            os.path.join(HOST_PROJECT_PATH, "data/backtest_results"): {
                "bind": "/data/backtest_results",
                "mode": "rw",
            },
        }
        # 补齐与 celery-worker 一致的只读资源目录挂载（按当前容器实际存在目录挂载）
        for rel_dir in ("user_pools_local", "strategy_templates", "config"):
            container_dir = os.path.join("/app", rel_dir)
            if os.path.isdir(container_dir):
                volumes[os.path.join(HOST_PROJECT_PATH, rel_dir)] = {
                    "bind": container_dir,
                    "mode": "ro",
                }
        os.makedirs("/data/backtest_results", exist_ok=True)

        container_name = f"qm-ide-run-{job_id}"

        # 启动容器
        # 启动前验证: 确保 runner.py 和 strategy.py 文件存在
        # 使用容器路径进行验证（文件通过 volume mount 同步）
        if not os.path.isfile(file_path):
            raise RuntimeError(f"策略文件不存在: {file_path}")
        if not os.path.isfile(runner_path):
            raise RuntimeError(f"Runner 文件不存在: {runner_path}")

        container = await asyncio.to_thread(
            client.containers.run,
            image_ref,
            command=["python", "-u", "/app/runner.py"],
            name=container_name,
            detach=True,
            volumes=volumes,
            network=_NETWORK,
            environment=_build_runner_environment(user_id, request_meta),
            mem_limit="16g",
            cpu_quota=100000,  # 1 CPU
        )

        job_info["container"] = container

        # 流式读取日志
        loop = asyncio.get_running_loop()

        def stream_logs():
            logger.info(f"Start streaming logs for container {container_name}")
            try:
                for line in container.logs(stream=True, follow=True):
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    loop.call_soon_threadsafe(queue.put_nowait, text)
            except Exception as le:
                logger.error(f"Log streaming error: {le}")

        log_thread = asyncio.to_thread(stream_logs)
        await log_thread

        # 等待结束
        result = await asyncio.to_thread(container.wait)
        exit_code = result.get("StatusCode", 0)

        if exit_code != 0:
            await queue.put(f"[ERROR] 进程异常退出 (ExitCode: {exit_code})")

    except Exception as e:
        logger.error(f"Docker execution failed: {e}", exc_info=True)
        await queue.put(f"[ERROR] Container isolation failed: {e}")
    finally:
        await queue.put("[EOF]")
        # 销毁容器
        if "container" in job_info:
            try:
                c = job_info["container"]
                await asyncio.to_thread(c.remove, force=True)
            except:
                pass
        await _cleanup_job_artifacts(job_info)
        job_info.pop("runner", None)
        job_info.pop("container", None)
