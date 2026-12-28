"""One sandbox image setting for AI-IDE, Strategy Lab, and paper trading.

``STRATEGY_RUNTIME_IMAGE`` wins. The older variables remain read-only aliases.
If both aliases are configured differently, fail closed until the shared image
is selected explicitly; otherwise one service could run different dependencies.
"""

from __future__ import annotations

import os

# 版本号约定：生产/测试环境由 compose 注入 STRATEGY_RUNTIME_IMAGE（完整 SWR 地址
# + 版本号），代码优先读它，绝不自行拼 tag。此处兜底值仅用于「开发环境本地
# build 出的 latest 镜像 / 漏配 env」场景，故保持裸镜像名，不硬编码版本号——
# 硬编码版本号会导致升级时拉旧镜像。
DEFAULT_SANDBOX_IMAGE = "quantmind-sandbox:latest"
RDAGENT_IMAGE = "quantmind-rdagent:latest"
UNIFIED_IMAGE_ENV = "STRATEGY_RUNTIME_IMAGE"
AI_IDE_IMAGE_ENV = "AI_IDE_RUNNER_IMAGE"
STRATEGY_LAB_IMAGE_ENV = "STRATEGY_LAB_RUNNER_IMAGE"


def strategy_runtime_image(*, prefer: str = "strategy_lab") -> str:
    """Resolve one sandbox image tag shared by AI-IDE, Strategy Lab and simulation."""

    unified = os.getenv(UNIFIED_IMAGE_ENV, "").strip()
    if unified:
        return unified
    ide = os.getenv(AI_IDE_IMAGE_ENV, "").strip()
    lab = os.getenv(STRATEGY_LAB_IMAGE_ENV, "").strip()
    if ide and lab and ide != lab:
        raise ValueError(
            "AI_IDE_RUNNER_IMAGE and STRATEGY_LAB_RUNNER_IMAGE differ; "
            "set STRATEGY_RUNTIME_IMAGE to one shared sandbox image"
        )
    return ide or lab or DEFAULT_SANDBOX_IMAGE
