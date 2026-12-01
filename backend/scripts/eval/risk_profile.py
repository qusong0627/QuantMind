"""风险画像（P2-1）：FF5 暴露、VaR/CVaR、压力测试。

- **FF5**：复用 ``ff_factors.build_or_load_factors`` 的月度 A 股五因子；
  策略/账户日收益先聚成月度，再回归 MKT/SMB/HML/RMW/CMA，给 HAC t 与 R²。
- **VaR/CVaR**：历史法 95%/99%（复用 ``performance_stats.var_cvar``）。
- **压力测试**：内置情景按 beta 映射（无 beta → 缺省，不拿 1.0 冒充）。
- **Barra 简化暴露**：持仓加权 log(流通市值)、BP、20 日动量、60 日波动、换手；
  仅账户卡有持仓时调用，缺数据逐项缺省。

全部为**证据区块**，不直接改评分；调用方把 VaR/压力损失接入 performance 维红线。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np

from backend.scripts.eval.performance_stats import var_cvar

STRESS_SCENARIOS = (
    {"name": "沪深300 −5%", "index": "000300.SH", "shock": -0.05},
    {"name": "沪深300 −8%", "index": "000300.SH", "shock": -0.08},
    {"name": "创业板 −10%", "index": "399006.SZ", "shock": -0.10},
    {"name": "2015 股灾（单月 −15%）", "index": "000300.SH", "shock": -0.15},
    {"name": "2020-02 疫情（单月 −8%）", "index": "000300.SH", "shock": -0.08},
    {"name": "2024-01 小盘流动性冲击（中证1000 −15%）", "index": "000852.SH", "shock": -0.15},
)


def monthly_returns_from_daily(
    pairs: Sequence[tuple[str, float]],
) -> list[tuple[str, float]]:
    """日收益 ``[(date, ret)]`` → 自然月复利收益 ``[(YYYY-MM, ret)]``。"""
    by_month: dict[str, list[float]] = {}
    for day, ret in pairs or []:
        if day is None or ret is None:
            continue
        try:
            value = float(ret)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        by_month.setdefault(str(day)[:7], []).append(value)
    out: list[tuple[str, float]] = []
    for month in sorted(by_month):
        values = np.asarray(by_month[month], dtype=float)
        out.append((month, float(np.prod(1.0 + values) - 1.0)))
    return out


def _month_key(raw: Any) -> str:
    text = str(raw)
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}"
    return text[:7]


def ff5_exposures(
    daily_pairs: Sequence[tuple[str, float]],
    *,
    start: str | None = None,
    end: str | None = None,
) -> dict[str, Any]:
    """策略/账户日收益 → 月度 FF5 回归（HAC t）。"""
    monthly = monthly_returns_from_daily(daily_pairs)
    if len(monthly) < 12:
        return {
            "available": False,
            "reason": f"月度样本不足（{len(monthly)} < 12）",
        }
    start = start or monthly[0][0].replace("-", "")
    end = end or monthly[-1][0].replace("-", "")
    try:
        from backend.scripts.eval.ff_factors import build_or_load_factors

        factors = build_or_load_factors(start, end)
    except Exception as exc:  # noqa: BLE001 — 因子构建失败只缺省本区块
        return {
            "available": False,
            "reason": f"FF5 因子不可用：{type(exc).__name__}: {exc}",
        }
    if factors is None or len(factors) == 0:
        return {"available": False, "reason": "FF5 因子为空"}
    fmap: dict[str, dict[str, float]] = {}
    for row in factors.to_dict("records"):
        month = _month_key(row.get("date") or row.get("month") or row.get("trade_date"))
        fmap[month] = {
            k: float(row[k])
            for k in ("MKT", "SMB", "HML", "RMW", "CMA")
            if row.get(k) is not None and math.isfinite(float(row[k]))
        }
    months = [m for m, _r in monthly if m in fmap and len(fmap[m]) >= 5]
    if len(months) < 12:
        return {
            "available": False,
            "reason": f"与 FF5 因子的共同月份不足（{len(months)} < 12）",
        }
    r = np.asarray([dict(monthly)[m] for m in months], dtype=float)
    cols = ["MKT", "SMB", "HML", "RMW", "CMA"]
    x = np.column_stack(
        [np.ones(len(months)), *[np.asarray([fmap[m][c] for m in months]) for c in cols]]
    )
    coef, *_ = np.linalg.lstsq(x, r, rcond=None)
    resid = r - x @ coef
    n, k = x.shape
    # HAC（月度，lag 2）：与日频体检同一 Newey-West 口径
    from backend.scripts.eval.stat_tools import newey_west_cov, newey_west_lag

    lag = newey_west_lag(n, 2)
    cov = newey_west_cov(x, resid, lag)
    se = np.sqrt(np.maximum(0.0, np.diag(cov)))
    t = np.divide(coef, se, out=np.zeros_like(coef), where=se > 0)
    ss_tot = float(((r - r.mean()) ** 2).sum())
    r2 = 1.0 - float(resid @ resid) / ss_tot if ss_tot > 0 else 0.0
    return {
        "available": True,
        "n_months": len(months),
        "window": [months[0], months[-1]],
        "alpha_monthly": round(float(coef[0]), 6),
        "alpha_annual": round(float(coef[0]) * 12.0, 6),
        "alpha_t_hac": round(float(t[0]), 4),
        "alpha_significant": bool(abs(float(t[0])) > 2.0),
        "betas": {cols[i]: round(float(coef[i + 1]), 4) for i in range(len(cols))},
        "beta_t": {cols[i]: round(float(t[i + 1]), 4) for i in range(len(cols))},
        "r2": round(r2, 4),
        "hac_lag": lag,
        "note": "月度 FF5（MKT/SMB/HML/RMW/CMA），alpha 为月度回归截距×12；HAC t",
    }


def stress_tests(beta: float | None) -> dict[str, Any]:
    """内置情景按 beta 线性映射（无 beta → 缺省）。"""
    if beta is None or not math.isfinite(float(beta)):
        return {
            "available": False,
            "reason": "无 beta（先跑基准回归/FF5）——不拿 1.0 冒充",
        }
    rows = [
        {
            **scenario,
            "estimated_loss": round(float(beta) * float(scenario["shock"]), 6),
        }
        for scenario in STRESS_SCENARIOS
    ]
    worst = min(rows, key=lambda r: r["estimated_loss"])
    return {
        "available": True,
        "beta": round(float(beta), 4),
        "scenarios": rows,
        "worst": worst,
        "note": "线性 beta 映射，未计非线性/流动性；仅作压力排序，不是损失承诺",
    }


def risk_profile(
    daily_pairs: Sequence[tuple[str, float]],
    *,
    beta: float | None = None,
    ff5: bool = True,
) -> dict[str, Any]:
    """日收益 → ``{var, cvar, ff5, stress}`` 证据区块。"""
    r = np.asarray([ret for _d, ret in daily_pairs or []], dtype=float)
    r = r[np.isfinite(r)]
    block: dict[str, Any] = {
        "var95": var_cvar(r, 0.95),
        "var99": var_cvar(r, 0.99),
        "stress": stress_tests(beta),
    }
    block["ff5"] = ff5_exposures(daily_pairs) if ff5 else {
        "available": False,
        "reason": "按调用方要求跳过 FF5",
    }
    levels = [block["var95"], block["var99"]]
    worst_var = max(
        (float(x["var"]) for x in levels if x.get("sufficient")),
        default=None,
    )
    block["var_breach"] = bool(worst_var is not None and worst_var > 0.10)
    pressure = None
    if block["stress"].get("available"):
        pressure = abs(float(block["stress"]["worst"]["estimated_loss"]))
    block["stress_breach"] = bool(pressure is not None and pressure > 0.20)
    return block


def barra_holdings(
    positions: dict[str, dict[str, float]] | None,
    *,
    asof: str | None = None,
) -> dict[str, Any]:
    """持仓加权简化 Barra 暴露：规模/价值/动量/波动/流动性。

    数据：valuation（float_mv、pb）+ daily_forward（60 日收益/换手）。
    任一数据取不到 → 对应暴露缺省；全部取不到 → ``available=False``。
    """
    weights: dict[str, float] = {}
    try:
        from backend.shared.stock_utils import StockCodeUtil
    except Exception:  # noqa: BLE001 — 代码归一不可用则按原键
        StockCodeUtil = None  # type: ignore[assignment]
    for symbol, pos in (positions or {}).items():
        mv = float((pos or {}).get("market_value") or 0.0)
        if mv > 0:
            key = str(symbol)
            if StockCodeUtil is not None:
                key = StockCodeUtil.to_suffix(key) or key
            weights[key] = weights.get(key, 0.0) + mv
    if not weights:
        return {"available": False, "reason": "无持仓（空仓不评风格暴露）"}
    total = sum(weights.values())
    try:
        from datetime import date, timedelta

        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
        from backend.shared.quantdb_paths import resolve_quantdb_subdir
        import pandas as pd
        from pathlib import Path

        val_base = Path(resolve_quantdb_subdir("5_technical_derived", "valuation"))
        val_parts = sorted(
            p for p in val_base.glob("dt=*") if (p / "data.parquet").is_file()
        )
        if not val_parts:
            return {"available": False, "reason": "valuation 无分区"}
        val_part = val_parts[-1]
        val = pd.read_parquet(
            val_part / "data.parquet", columns=["symbol", "float_mv", "pb"]
        )
        val["symbol"] = val["symbol"].astype(str)
        vmap = {
            str(r["symbol"]): (
                float(r["float_mv"]) if r.get("float_mv") is not None else None,
                float(r["pb"]) if r.get("pb") is not None else None,
            )
            for r in val.to_dict("records")
        }
        end = date.today()
        start = end - timedelta(days=150)
        frame = QuantDBDataHub.get_instance().fetch_daily_close_batch(
            list(weights), start, end
        )
    except Exception as exc:  # noqa: BLE001 — 风格暴露缺省
        return {"available": False, "reason": f"行情/估值取数失败：{type(exc).__name__}: {exc}"}
    if frame is None or len(frame) == 0:
        return {"available": False, "reason": "daily_forward 无持仓行情"}
    mom: dict[str, float] = {}
    vol: dict[str, float] = {}
    for symbol, chunk in frame.groupby("symbol"):
        closes = pd.to_numeric(chunk.sort_values("trade_date")["close"], errors="coerce")
        closes = closes[closes > 0]
        if len(closes) >= 21:
            mom[str(symbol)] = float(closes.iloc[-1] / closes.iloc[-21] - 1.0)
        rets = closes.pct_change().dropna()
        if len(rets) >= 20:
            vol[str(symbol)] = float(rets.std(ddof=1))
    exposures = {
        "size": 0.0,
        "value": 0.0,
        "momentum_20": 0.0,
        "volatility_60": 0.0,
    }
    covered = 0.0
    for symbol, mv in weights.items():
        float_mv, pb = vmap.get(symbol, (None, None))
        if float_mv is None or pb is None or pb <= 0:
            continue
        w = mv / total
        exposures["size"] += w * math.log(max(float_mv, 1.0))
        exposures["value"] += w * (1.0 / pb)
        if symbol in mom:
            exposures["momentum_20"] += w * mom[symbol]
        if symbol in vol:
            exposures["volatility_60"] += w * vol[symbol]
        covered += mv
    if covered <= 0:
        return {"available": False, "reason": "持仓均无 valuation 映射"}
    scale = covered / total
    return {
        "available": True,
        "asof": val_part.name[3:],
        "coverage": round(scale, 4),
        "exposures": {k: round(v / scale, 4) for k, v in exposures.items()},
        "note": "持仓加权；规模=log(float_mv)，价值=1/PB，动量=20 日，波动=60 日；不替代 Barra 模型",
    }
