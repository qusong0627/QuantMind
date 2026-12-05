"""FinBERT-zh 中文金融情感小模型（懒加载，CPU 推理）。

依赖：transformers + torch + 已离线下载好的中文 FinBERT 权重。
实际选用：bardsai/finance-sentiment-zh-base  (≈100MB, RoBERTa-zh)
回退：模型不可用时返回 (None, None)，调用方使用字典法 sentiment_score。

行为：
- 首次调用触发后台线程加载（不阻塞 enrich 主流程）
- 加载失败不永久锁死：冷却后允许重试（如依赖补齐/网络恢复后自动生效）
- 之后每次 score(text) 返回 (label, confidence)
- label ∈ {"bullish", "bearish", "neutral"}
- 全局单例，线程安全
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Tuple

from backend.shared.news_text import build_finbert_input  # noqa: F401  (re-export)

logger = logging.getLogger("news.sentiment")

# 优先离线，不下载就跳过
DEFAULT_MODEL = os.getenv(
    "FINBERT_ZH_MODEL",
    "bardsai/finance-sentiment-zh-base",
)
# 推理设备：-1=CPU。镜像内 torch 换成 CUDA 构建后，设 FINBERT_DEVICE=0 即走 GPU
DEVICE = int(os.getenv("FINBERT_DEVICE", "-1"))


def cpu_inference_threads() -> int:
    """CPU 环境下 FinBERT 推理线程上限（FINBERT_CPU_THREADS，默认 2）。

    单条标题前向极短，torch 默认按核全开时线程池同步开销远超计算本身，
    服务多进程叠加会把 CPU 打满；2 线程对每分钟几十篇的量级足够。
    仅 DEVICE<0（CPU）生效，GPU 环境不受影响。
    """
    try:
        return max(1, int(os.getenv("FINBERT_CPU_THREADS", "2")))
    except ValueError:
        return 2
# 仅 GPU 环境默认启用 FinBERT；CPU 环境默认关闭，避免 CPU 推理打满。
# 显式设置 NEWS_USE_FINBERT=true/false 可覆盖默认行为。
_USE_FINBERT_ENV = os.getenv("NEWS_USE_FINBERT", "").strip().lower()
USE_FINBERT = _USE_FINBERT_ENV == "true" if _USE_FINBERT_ENV else DEVICE >= 0

# 运行时开关持久化：/data/finbert/enabled（bind 到宿主 /opt/quantmind/data，重启不丢）
_RUNTIME_TOGGLE_PATH = os.getenv("FINBERT_TOGGLE_PATH", "/data/finbert/enabled")
_RUNTIME_OVERRIDE: bool | None = None  # 内存缓存，API 写入后即时生效，无需重启
_RUNTIME_MTIME: float = 0.0
# 加载失败后的重试冷却（秒）：transformers 依赖补齐 / 网络恢复后能自动生效，
# 而不是一次失败永久锁死到下次进程重启
_RETRY_AFTER = float(os.getenv("FINBERT_RETRY_AFTER", "300"))
# 运行时开关持久化辅助
def _read_runtime_toggle() -> bool | None:
    """从持久化文件读取开关，缺失或非法返回 None（回退到环境变量）。"""
    global _RUNTIME_MTIME
    try:
        from pathlib import Path

        p = Path(_RUNTIME_TOGGLE_PATH)
        if not p.is_file():
            return None
        # 轻量 mtime 缓存：同秒内不重复读
        try:
            mtime = p.stat().st_mtime
            if mtime == _RUNTIME_MTIME and _RUNTIME_OVERRIDE is not None:
                return _RUNTIME_OVERRIDE
        except Exception:
            pass
        raw = p.read_text(encoding="utf-8").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            try:
                _RUNTIME_MTIME = p.stat().st_mtime
            except Exception:
                pass
            return True
        if raw in ("0", "false", "no", "off"):
            try:
                _RUNTIME_MTIME = p.stat().st_mtime
            except Exception:
                pass
            return False
        return None
    except Exception:
        return None


def is_model_installed() -> bool:
    """模型是否已离线安装（目录存在且含权重）。未安装时直接关闭，不做后台扫描。"""
    try:
        from pathlib import Path

        p = Path(DEFAULT_MODEL)
        if not p.is_dir():
            return False
        if not (p / "config.json").is_file():
            return False
        for name in ("model.safetensors", "pytorch_model.bin", "model.bin", "model.onnx"):
            if (p / name).is_file():
                return True
        return False
    except Exception:
        return False


_framework_ok: bool | None = None


def is_framework_available() -> bool:
    """推理框架（torch/transformers）是否可用。离线镜像默认 TORCH_DEVICE=skip
    不含 PyTorch——此时即便权重齐全 FinBERT 也无法运行，结果缓存避免重复导入。"""
    global _framework_ok
    if _framework_ok is None:
        try:
            import torch  # noqa: F401
            import transformers  # noqa: F401

            _framework_ok = True
        except Exception:
            _framework_ok = False
    return _framework_ok


def is_ready_for_use() -> bool:
    """完整可运行态：权重已安装 且 推理框架可用。"""
    return is_model_installed() and is_framework_available()


def is_finbert_enabled() -> bool:
    """当前是否启用 FinBERT（含运行时文件开关，优先于环境变量）。
    未安装或缺推理框架时一律视为关闭（默认关闭，杜绝半残状态空转）。"""
    if not is_ready_for_use():
        return False
    if _RUNTIME_OVERRIDE is not None:
        return _RUNTIME_OVERRIDE
    file_val = _read_runtime_toggle()
    if file_val is not None:
        return file_val
    return USE_FINBERT


def set_finbert_enabled(enabled: bool) -> bool:
    """设置运行时开关并持久化到文件，即时生效，无需重启。
    未就绪（权重缺失或无 torch 框架）时拒绝开启。

    开启成功后在后台等待模型就绪，并自动触发一次全量历史回填
    （force=False，断点续跑、幂等），使存量纯词典法文章自动升级为融合打分。
    """
    global _RUNTIME_OVERRIDE, _RUNTIME_MTIME, _AUTO_REWRITE_THREAD
    if enabled and not is_ready_for_use():
        if not is_model_installed():
            logger.warning("FinBERT 模型未安装（%s 缺失），拒绝开启", DEFAULT_MODEL)
        elif not is_framework_available():
            logger.warning("镜像缺少 torch/transformers，拒绝开启 FinBERT")
        return False
    _RUNTIME_OVERRIDE = bool(enabled)
    try:
        from pathlib import Path

        p = Path(_RUNTIME_TOGGLE_PATH)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("true" if enabled else "false", encoding="utf-8")
        try:
            _RUNTIME_MTIME = p.stat().st_mtime
        except Exception:
            pass
        logger.info("FinBERT 运行时开关已%s", "开启" if enabled else "关闭")
        # 开启时若模型未加载则触发后台加载；就绪后自动历史重写
        if enabled:
            _ensure_loading()
            if _AUTO_REWRITE_THREAD is None or not _AUTO_REWRITE_THREAD.is_alive():
                _AUTO_REWRITE_THREAD = threading.Thread(
                    target=_auto_rewrite_worker,
                    daemon=True,
                    name="finbert-auto-rewrite",
                )
                _AUTO_REWRITE_THREAD.start()
        return True
    except Exception as exc:
        logger.warning("FinBERT 开关持久化失败: %s", exc)
        return False


_AUTO_REWRITE_THREAD: threading.Thread | None = None


def _auto_rewrite_worker() -> None:
    """等模型就绪后自动启动全量历史回填（force=False）。

    回填逐批 commit、以 enrichment 表为准幂等续跑：中断后重跑自动跳过
    已完成行（数据库即断点）。仅在通过 set_finbert_enabled 开启的进程
    （api 服务）触发；celery 侧懒加载路径不会重复拉起重建。
    """
    deadline = time.monotonic() + 120.0
    while time.monotonic() < deadline:
        with _model_lock:
            if _model_ready:
                break
        time.sleep(0.5)
    with _model_lock:
        ready = _model_ready
    if not ready or not is_finbert_enabled():
        logger.info("FinBERT 自动历史重写取消：模型未就绪或开关已关闭")
        return
    try:
        # 延迟导入避免模块环：enricher 顶层已 import 本模块，
        # 此处的反向引用只发生在调用链运行时
        from backend.services.api.news import start_full_rebuild_async

        # 只重算已有 enrichment 行：FinBERT 开关不应把 Huntly 全库
        # （百万级、从未 enrich 的历史页）拉进重建。
        res = start_full_rebuild_async(force=False, only_existing=True)
        logger.info("FinBERT 就绪，自动历史重写已触发: started=%s", res.get("started"))
    except Exception as e:
        logger.warning("FinBERT 自动历史重写触发失败: %s", str(e)[:200])


def get_finbert_status() -> dict:
    """供管理后台查询的完整状态。"""
    return {
        "enabled": is_finbert_enabled(),
        "env_enabled": USE_FINBERT,
        "device": _ACTIVE_DEVICE,
        "model": DEFAULT_MODEL,
        "installed": is_model_installed(),
        "framework_ok": is_framework_available(),
        "ready_for_use": is_ready_for_use(),
        "model_ready": _model_ready,
        "model_failed": _model_failed,
        "override": _RUNTIME_OVERRIDE,
        "toggle_path": _RUNTIME_TOGGLE_PATH,
        "cpu_threads": cpu_inference_threads() if DEVICE < 0 else None,
    }


# 模型加载在后台线程进行，避免阻塞第一个 enrich 任务几十秒
_MODEL_LOAD_THREAD = None

_model_lock = threading.Lock()
_model_ready = False
_model_failed = False
_last_fail_at = 0.0
_pipeline = None  # transformers Pipeline 实例
_ACTIVE_DEVICE: int = DEVICE  # 实际生效设备（GPU 配置不可用时回退 -1）

# label 映射（不同模型 label 命名不一样）
_LABEL_MAP = {
    "positive": "bullish",
    "bullish": "bullish",
    "neutral": "neutral",
    "negative": "bearish",
    "bearish": "bearish",
    "POSITIVE": "bullish",
    "NEUTRAL": "neutral",
    "NEGATIVE": "bearish",
    "LABEL_0": "bearish",   # 大多数 transformer 默认 0=neg
    "LABEL_1": "neutral",
    "LABEL_2": "bullish",
}


def _try_load() -> None:
    """同步加载模型（仅 _load_worker 线程内调用，持有 _model_lock）。"""
    global _pipeline, _model_ready, _model_failed, _last_fail_at, _ACTIVE_DEVICE
    try:
        from transformers import pipeline  # type: ignore
        device = DEVICE
        if device >= 0:
            # GPU 配置但镜像/驱动不可用（CPU 版 torch 或 NVML 不匹配）时回退 CPU，
            # 不让一次配置错误把 FinBERT 永久锁在失败态。
            try:
                import torch  # type: ignore

                if not torch.cuda.is_available():
                    logger.warning(
                        "FINBERT_DEVICE=%s 但 CUDA 不可用，回退 CPU", DEVICE
                    )
                    device = -1
            except Exception:
                device = -1
        if device < 0:
            # 限制 CPU 推理线程数：pipeline 创建会触发 torch 初始化，
            # 必须在此之前设置，否则线程池按全核创建
            try:
                import torch  # type: ignore

                torch.set_num_threads(cpu_inference_threads())
            except Exception:
                pass
        logger.info("加载 FinBERT 模型: %s (device=%s) ...", DEFAULT_MODEL, device)
        _pipeline = pipeline(
            "sentiment-analysis",
            model=DEFAULT_MODEL,
            tokenizer=DEFAULT_MODEL,
            device=device,
            truncation=True,
            max_length=256,
        )
        _ACTIVE_DEVICE = device
        _model_ready = True
        _model_failed = False
        logger.info("FinBERT 加载完成")
    except Exception as e:
        _model_ready = False
        _model_failed = True
        _last_fail_at = time.monotonic()
        logger.warning(
            "FinBERT 加载失败（将仅使用字典法情感，%ss 后重试）：%s；"
            "修复方法：python3 backend/scripts/download_finbert.py",
            _RETRY_AFTER, e,
        )


def _ensure_loading() -> None:
    """确保模型在后台线程加载中（幂等，并发安全）。"""
    global _MODEL_LOAD_THREAD, _model_failed
    if _model_ready or not is_finbert_enabled():
        return
    with _model_lock:
        if _model_ready or not is_finbert_enabled():
            return
        # 失败后冷却期内不重试
        if _model_failed and time.monotonic() - _last_fail_at < _RETRY_AFTER:
            return
        if _MODEL_LOAD_THREAD is not None and _MODEL_LOAD_THREAD.is_alive():
            return  # 已有加载线程在跑
        _model_failed = False  # 重置失败标记，允许重试
        _MODEL_LOAD_THREAD = threading.Thread(target=_load_worker, daemon=True)
        _MODEL_LOAD_THREAD.start()


def _load_worker() -> None:
    with _model_lock:
        _try_load()


def score(text: str) -> tuple[str | None, float | None]:
    """返回 (label, confidence)。模型未就绪/失败返回 (None, None)。"""
    if not is_finbert_enabled():
        return None, None
    if not _model_ready:
        _ensure_loading()  # 后台启动加载，本次先返回 None（用字典法兜底）
        if not _model_ready:
            return None, None
    if not text or not text.strip():
        return None, None
    try:
        # 截断到 256 token 已在 pipeline 处设置
        res = _pipeline(text[:1000])
        if not res:
            return None, None
        item = res[0]
        raw_label = str(item.get("label") or "").strip()
        conf = float(item.get("score") or 0.0)
        label = _LABEL_MAP.get(raw_label, "neutral")
        return label, conf
    except Exception as e:
        logger.warning("FinBERT 推理失败: %s", str(e)[:120])
        return None, None


def score_batch(texts: list[str]) -> list[tuple[str | None, float | None]]:
    """批量打分（全量重建等离线场景用）。

    输入顺序与输出一一对应；空文本及模型未就绪/失败时对应位置返回 (None, None)。
    """
    if not is_finbert_enabled() or not texts:
        return [(None, None)] * len(texts)
    if not _model_ready:
        _ensure_loading()
        if not _model_ready:
            return [(None, None)] * len(texts)
    clean = [(t or "")[:1000] for t in texts]
    try:
        res = _pipeline(clean)
    except Exception as e:
        logger.warning("FinBERT 批量推理失败: %s", str(e)[:160])
        return [(None, None)] * len(texts)
    out: list[tuple[str | None, float | None]] = []
    for t, item in zip(clean, res, strict=True):
        if not t.strip():
            out.append((None, None))
            continue
        raw_label = str(item.get("label") or "").strip()
        conf = float(item.get("score") or 0.0)
        out.append((_LABEL_MAP.get(raw_label, "neutral"), conf))
    return out


def is_available() -> bool:
    return _model_ready and not _model_failed
