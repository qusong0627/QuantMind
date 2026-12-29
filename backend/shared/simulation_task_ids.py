"""模拟实盘任务身份常量（纯标准库，沙箱/键规范可共用）。"""

from __future__ import annotations

LEGACY_TASK_ID = "legacy"
MAX_SIM_TASKS_PER_USER = 10
TASK_ID_PREFIX = "simtask_"


def normalize_task_id(task_id: object | None) -> str:
    raw = str(task_id or "").strip()
    return raw or LEGACY_TASK_ID


def is_legacy_task(task_id: object | None) -> bool:
    return normalize_task_id(task_id) == LEGACY_TASK_ID


def new_task_id() -> str:
    import uuid

    return f"{TASK_ID_PREFIX}{uuid.uuid4().hex}"
