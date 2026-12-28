"""Order intent shared by Strategy Lab and the unified strategy protocol.

Strategy Lab re-exports this class. Recording an intent does not submit an
order; launch paths still own execution.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class OrderIntent:
    symbol: str
    side: str  # "buy" / "sell" / "set_position" / "set_target_holdings"
    weight: float | None = None
    qty: int | None = None
    all: bool = False
    targets: list[str] = field(default_factory=list)
    target_weight_mode: str = "equal"
    reason: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
