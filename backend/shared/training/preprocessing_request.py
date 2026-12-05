"""训练请求 preprocessing 字段白名单（API 层）。

前端训练页已经暴露 winsor_quantiles / standardize / fill，但旧版
``_normalize_payload`` 只保留 enabled/winsor，导致 rank 标准化、2.5% 缩尾、
zero fill 在提交后静默失效。本模块是唯一解析点，训练端
``build_preprocessing_plan`` 再读这些键。
"""

from __future__ import annotations

from typing import Any

_ALLOWED_STANDARDIZE = {"zscore", "rank", "robust"}
_ALLOWED_FILL = {"median", "zero"}


def normalize_preprocessing_cfg(raw: Any) -> dict[str, Any] | None:
    """校验并保留 preprocessing 可执行字段；非法值回退默认/丢弃。"""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {
        "enabled": bool(raw.get("enabled", False)),
        "winsor": bool(raw.get("winsor", True)),
    }
    q = raw.get("winsor_quantiles")
    if isinstance(q, (list, tuple)) and len(q) == 2:
        try:
            lo, hi = float(q[0]), float(q[1])
            if 0.0 <= lo < hi <= 1.0:
                out["winsor_quantiles"] = [lo, hi]
        except (TypeError, ValueError):
            pass
    std = str(raw.get("standardize") or "").strip().lower()
    if std in _ALLOWED_STANDARDIZE:
        out["standardize"] = std
    fill = str(raw.get("fill") or "").strip().lower()
    if fill in _ALLOWED_FILL:
        out["fill"] = fill
    raw_sentinels = raw.get("missing_sentinels")
    if isinstance(raw_sentinels, (list, tuple)):
        sentinels: list[float] = []
        for value in raw_sentinels[:10]:
            try:
                num = float(value)
            except (TypeError, ValueError):
                continue
            if num == num and abs(num) < 1e300 and num not in sentinels:
                sentinels.append(num)
        if sentinels:
            out["missing_sentinels"] = sentinels
    return out
