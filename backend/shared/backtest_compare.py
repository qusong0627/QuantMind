"""回测可比性。MCP 与门户共用这一份，不在前端另写一套规则。"""

from __future__ import annotations

import math
from typing import Any

COMPARE_METRICS = [
    "annual_return",
    "total_return",
    "sharpe_ratio",
    "max_drawdown",
    "volatility",
    "alpha",
    "beta",
    "information_ratio",
    "benchmark_return",
]

COMPARE_CONFIG = {
    "engine": ("engine",),
    "price_basis": ("price_basis",),
    "start_date": ("start_date",),
    "end_date": ("end_date",),
    "universe": ("universe",),
    "pool_id": ("pool_id",),
    "pool_checksum": ("pool_checksum",),
    "benchmark": ("benchmark", "benchmark_symbol"),
    "initial_capital": ("initial_capital",),
    "commission": ("commission",),
    "min_commission": ("min_commission",),
    "stamp_duty": ("stamp_duty",),
    "transfer_fee": ("transfer_fee",),
    "min_transfer_fee": ("min_transfer_fee",),
    "impact_cost_coefficient": ("impact_cost_coefficient",),
    "buy_cost": ("buy_cost", "open_cost"),
    "sell_cost": ("sell_cost", "close_cost"),
    "deal_price": ("deal_price",),
    "signal_lag_days": ("signal_lag_days",),
    "long_short_is_theoretical": ("long_short_is_theoretical",),
    "risk_free_rate": ("risk_free_rate",),
}

_REQUIRED = {
    "start_date",
    "end_date",
    "benchmark",
    "initial_capital",
    "deal_price",
    "signal_lag_days",
    "risk_free_rate",
    "long_short_is_theoretical",
}

_DETAILED_COST = (
    "commission",
    "min_commission",
    "stamp_duty",
    "transfer_fee",
    "min_transfer_fee",
    "impact_cost_coefficient",
)


def _lookup(raw: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    config = raw.get("config") if isinstance(raw.get("config"), dict) else {}
    caliber = raw.get("caliber") if isinstance(raw.get("caliber"), dict) else {}
    for source in (caliber, config, raw):
        if not isinstance(source, dict):
            continue
        for alias in aliases:
            if source.get(alias) is not None:
                return source[alias]
    return None


def _finite(number: Any) -> float | None:
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        return None
    if not math.isfinite(number):
        return None
    return float(number)


def compare_backtest_results(
    records: list[dict[str, Any]],
    metrics: list[str] | None = None,
) -> dict[str, Any]:
    """比较已经读出的回测结果。缺少口径时 comparable 为 false，不按指标排名。"""
    selected_metrics = list(dict.fromkeys(metrics or COMPARE_METRICS))
    pandas_default = not metrics and all(
        _lookup(record, COMPARE_CONFIG["engine"]) == "pandas" for record in records
    )
    unknown = [name for name in selected_metrics if name not in COMPARE_METRICS]
    if unknown:
        raise ValueError("未知比较指标：" + ", ".join(unknown))

    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    for raw in records:
        sid = str(raw.get("backtest_id") or "")
        selected = {metric: _finite(raw.get(metric)) for metric in selected_metrics}
        status = raw.get("status")
        if str(status).lower() not in {"completed", "succeeded", "success"}:
            warnings.append(f"{sid} 尚未确认完成，不能直接比较")
        missing_metrics = [
            metric
            for metric, number in selected.items()
            if number is None and not (pandas_default and metric in {"alpha", "beta"})
        ]
        if missing_metrics:
            warnings.append(f"{sid} 缺少指标：{', '.join(missing_metrics)}")
        config = {key: _lookup(raw, aliases) for key, aliases in COMPARE_CONFIG.items()}
        items.append(
            {
                "backtest_id": sid,
                "status": status,
                "metrics": selected,
                "config": config,
                "basis": _basis(config),
            }
        )

    differences = []
    for key in COMPARE_CONFIG:
        values = {item["backtest_id"]: item["config"][key] for item in items}
        if any(val != next(iter(values.values())) for val in values.values()):
            differences.append({"field": key, "values": values})

    for item in items:
        missing = _missing_basis(item["config"])
        if missing:
            warnings.append(f"{item['backtest_id']} 缺少比较口径：{', '.join(missing)}")
    if differences:
        warnings.append("回测口径存在差异，请核对引擎、价格口径和运行配置")

    return {
        "items": items,
        "differences": differences,
        "comparable": not warnings,
        "warnings": warnings,
        "units": {
            metric: (
                "ratio"
                if metric in {"sharpe_ratio", "beta", "information_ratio"}
                else "fraction"
            )
            for metric in selected_metrics
        },
    }


def _missing_basis(conf: dict[str, Any]) -> list[str]:
    missing = sorted(key for key in _REQUIRED if conf.get(key) is None)
    if not conf.get("pool_id") and not conf.get("universe"):
        missing.append("股票池")
    if conf.get("pool_id") and not conf.get("pool_checksum"):
        missing.append("pool_checksum")
    detailed_cost = all(conf.get(key) is not None for key in _DETAILED_COST)
    if not detailed_cost and (
        conf.get("buy_cost") is None or conf.get("sell_cost") is None
    ):
        missing.append("交易成本")
    return missing


def _basis(conf: dict[str, Any]) -> dict[str, Any]:
    """门户直接展示的区间、股票池、成本和缺失口径。"""
    missing = _missing_basis(conf)
    return {
        "range": {
            "start_date": conf.get("start_date"),
            "end_date": conf.get("end_date"),
        },
        "pool": {
            "pool_id": conf.get("pool_id"),
            "universe": conf.get("universe"),
            "pool_checksum": conf.get("pool_checksum"),
        },
        "cost": {
            "commission": conf.get("commission"),
            "min_commission": conf.get("min_commission"),
            "stamp_duty": conf.get("stamp_duty"),
            "transfer_fee": conf.get("transfer_fee"),
            "buy_cost": conf.get("buy_cost"),
            "sell_cost": conf.get("sell_cost"),
            "deal_price": conf.get("deal_price"),
        },
        "missing": missing,
    }
