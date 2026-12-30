"""Load the Qlib service only when a caller requests it."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .backtest_service import QlibBacktestService

__all__ = ["QlibBacktestService"]


def __getattr__(name: str):
    if name == "QlibBacktestService":
        from .backtest_service import QlibBacktestService

        return QlibBacktestService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
