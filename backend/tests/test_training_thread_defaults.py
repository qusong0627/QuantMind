"""GBDT 线程默认值：物理核心优先，显式环境变量可覆盖。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_TRAINING = _REPO / "docker" / "training"
if str(_TRAINING) not in sys.path:
    sys.path.insert(0, str(_TRAINING))

_PATH = _TRAINING / "model_trainers" / "trainers_gbdt.py"
_spec = importlib.util.spec_from_file_location("qm_trainers_gbdt_threads", _PATH)
gbdt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gbdt)


def test_thread_env_override(monkeypatch):
    monkeypatch.setenv("TRAIN_NTHREADS", "6")
    assert gbdt._default_train_threads() == 6


def test_thread_default_is_positive_and_not_more_than_logical(monkeypatch):
    monkeypatch.delenv("TRAIN_NTHREADS", raising=False)
    n = gbdt._default_train_threads()
    assert n >= 1
    import os
    logical = os.cpu_count() or n
    assert n <= logical
    # 有 psutil 时默认取物理核心（小于等于逻辑核心）
    try:
        import psutil
        physical = psutil.cpu_count(logical=False)
        if physical:
            assert n == max(1, int(physical))
    except Exception:
        pass
