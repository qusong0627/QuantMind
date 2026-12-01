"""策略评分卡（T-P4-05b-2，设计 §2.3）：回测产物 → 收益/风险/稳定性三维修订 + 诚实缺省维。

数据源：`qlib_backtest_runs.result_file_path`（实测结果 JSON 含 equity_curve /
drawdown_curve / trades[]）；基准 = 同窗口指数（index_daily，默认沪深300）；
容量维的持仓日成交额取 `daily_forward.amount`（万元）。
覆盖：收益 20 ✅ / 风险 20 ✅ / 稳定性 15 ✅（月度胜率+连续三月负红线）/
成本 15 ✅（成交换手 + 成本占比，红线「成本吃掉 >50% 毛利」）/
容量 10 ✅（假设模型，假设说明随卡带出）/ 一致性 20 🟡（回测↔模拟盘曲线对照未接评估侧）；
缺失维度权重归一（如实）。
长序列：逐日净值 + 逐日回撤 + 逐月收益 → `data/eval_series/strategy/<backtest_id>.json`（§1.6，
详情页「一图一问」的曲线；标量取卡上已算好的维度 detail，不重算）。

用法：python backend/scripts/eval/strategy_card.py [--backtest-id ID | --file PATH] [--save] [--json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.shared.benchmark import BENCHMARK_SYMBOL  # noqa: E402
from backend.scripts.eval.impact import (  # noqa: E402
    capacity_with_impact,
    implementation_shortfall,
)
from backend.scripts.eval.strategy_realized import (  # noqa: E402
    capacity_dim,
    cost_dim,
    consistency_dim,
    trade_stats,
)
from backend.scripts.eval.strategy_series import (  # noqa: E402
    parse_drawdown_entries,
    strategy_series_payload,
)
from backend.shared.eval_scoring import (  # noqa: E402
    DimensionScore,
    combine_dimension_scores,
    score_from_thresholds,
)
from backend.shared.eval_series import is_series_id, save_series  # noqa: E402

WEIGHTS = {
    "return": 20.0,
    "risk": 20.0,
    "stability": 15.0,
    "cost": 15.0,
    "consistency": 20.0,
    "capacity": 10.0,
}
TRADING_DAYS = 252
BENCHMARK = BENCHMARK_SYMBOL

# 成本模型不可用时的兜底双边成本率（metrics_core 的 BRAIN 默认 20bp）
FALLBACK_ROUND_TRIP_COST = 0.002
MAX_CAPACITY_SYMBOLS = 1200  # 实测单个回测最多 933 只成交标的
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9.]+$")


# ── 纯计算（可单测）────────────────────────────────────────────────


def curve_to_returns(values: list[float]) -> np.ndarray:
    arr = np.asarray([float(v) for v in values if v is not None], dtype=float)
    if len(arr) < 2:
        return np.empty(0)
    with np.errstate(divide="ignore", invalid="ignore"):
        rets = arr[1:] / arr[:-1] - 1.0
    return rets[np.isfinite(rets)]


def annualized_return(returns: np.ndarray) -> float | None:
    if len(returns) < 20:
        return None
    total = float(np.prod(1.0 + returns) - 1.0)
    years = len(returns) / TRADING_DAYS
    if years <= 0 or total <= -1.0:
        return None
    return float((1.0 + total) ** (1.0 / years) - 1.0)


def monthly_returns(dates: list[str], values: list[float]) -> list[tuple[str, float]]:
    """按自然月聚合收益（上一个可用净值 → 当月末净值）。"""
    out: list[tuple[str, float]] = []
    month_first: dict[str, float] = {}
    month_last: dict[str, float] = {}
    order: list[str] = []
    for d, v in zip(dates, values, strict=False):
        month = str(d)[:7]
        if month not in month_first:
            month_first[month] = float(v)
            order.append(month)
        month_last[month] = float(v)
    for i, month in enumerate(order):
        start = month_first[month] if i == 0 else month_last[order[i - 1]]
        if start > 0:
            out.append((month, month_last[month] / start - 1.0))
    return out


def score_return_dim(ann: float | None, bench_ann: float | None) -> DimensionScore:
    if ann is None:
        return DimensionScore(
            "return",
            "收益",
            WEIGHTS["return"],
            None,
            False,
            {"insufficient": True, "note": "曲线样本不足"},
        )
    excess = ann - bench_ann if bench_ann is not None else None
    excess_score = score_from_thresholds(
        excess, [(-0.15, 0.0), (-0.03, 30.0), (0.0, 50.0), (0.08, 80.0), (0.20, 100.0)]
    )
    ann_score = score_from_thresholds(
        ann, [(-0.10, 0.0), (0.0, 45.0), (0.10, 70.0), (0.25, 90.0), (0.50, 100.0)]
    )
    total = round(
        0.6 * (excess_score if excess_score is not None else 50.0)
        + 0.4 * (ann_score if ann_score is not None else 50.0),
        2,
    )
    return DimensionScore(
        "return",
        "收益",
        WEIGHTS["return"],
        total,
        False,
        {
            "annual_return": round(ann, 6),
            "benchmark_annual": round(bench_ann, 6) if bench_ann is not None else None,
            "excess_annual": round(excess, 6) if excess is not None else None,
            "excess_score": excess_score,
            "ann_score": ann_score,
        },
    )


def score_risk_dim(
    returns: np.ndarray, drawdowns: list[float] | None, ann: float | None
) -> DimensionScore:
    if len(returns) < 20:
        return DimensionScore(
            "risk",
            "风险",
            WEIGHTS["risk"],
            None,
            False,
            {"insufficient": True, "note": "曲线样本不足"},
        )
    equity = np.cumprod(1.0 + returns)
    peak = np.maximum.accumulate(equity)
    mdd = float(np.min(equity / peak - 1.0))
    if drawdowns:
        mdd = min(mdd, float(min(drawdowns)))
    vol = float(np.std(returns, ddof=1)) * np.sqrt(TRADING_DAYS)
    calmar = (ann / abs(mdd)) if (ann is not None and mdd < 0) else None
    mdd_score = score_from_thresholds(
        abs(mdd), [(0.05, 100.0), (0.15, 85.0), (0.30, 65.0), (0.50, 35.0), (0.80, 0.0)]
    )
    calmar_score = score_from_thresholds(
        calmar, [(0.0, 0.0), (0.5, 40.0), (1.0, 65.0), (2.0, 90.0), (4.0, 100.0)]
    )
    total = round(
        0.6 * (mdd_score if mdd_score is not None else 50.0)
        + 0.4 * (calmar_score if calmar_score is not None else 50.0),
        2,
    )
    red = bool(mdd <= -0.50)
    return DimensionScore(
        "risk",
        "风险",
        WEIGHTS["risk"],
        total,
        red,
        {
            "max_drawdown": round(mdd, 6),
            "annual_vol": round(vol, 6),
            "calmar": round(calmar, 4) if calmar is not None else None,
            "red_line": "MDD ≤ -50%" if red else None,
        },
    )


def score_stability_dim(monthly: list[tuple[str, float]]) -> DimensionScore:
    if len(monthly) < 6:
        return DimensionScore(
            "stability",
            "稳定性",
            WEIGHTS["stability"],
            None,
            False,
            {"insufficient": True, "note": "月度样本 < 6"},
        )
    rets = [r for _, r in monthly]
    win_rate = float(np.mean([r > 0 for r in rets]))
    # 连续 3 月负（尾部）红线
    tail_neg = len(rets) >= 3 and all(r < 0 for r in rets[-3:])
    win_score = score_from_thresholds(
        win_rate, [(0.3, 0.0), (0.45, 45.0), (0.55, 65.0), (0.7, 85.0), (1.0, 100.0)]
    )
    return DimensionScore(
        "stability",
        "稳定性",
        WEIGHTS["stability"],
        win_score,
        tail_neg,
        {
            "months": len(rets),
            "monthly_win_rate": round(win_rate, 4),
            "tail_3m_negative": tail_neg,
            "red_line": "连续 3 月负" if tail_neg else None,
        },
    )


def strategy_dims(
    loaded: dict[str, Any],
    *,
    bench_ann: float | None,
    amount_stats: dict[str, Any] | None,
    round_trip_cost: float | None,
    ledger: dict[str, Any] | None = None,
    impact: dict[str, Any] | None = None,
) -> tuple[list[DimensionScore], dict[str, Any]]:
    """已加载的回测产物 → 六维（不读库；基准年化、成交额、业主台账由调用方取好传入）。"""
    equity = [float(v) for v in loaded["equity_curve"]]
    returns = curve_to_returns(equity)
    ann = annualized_return(returns)
    monthly = monthly_returns(loaded["dates"], equity)
    stats = trade_stats(loaded.get("trades") or [], equity)
    gross_pnl = (equity[-1] - equity[0]) if len(equity) >= 2 else None
    amount = amount_stats or {}
    dims = [
        score_return_dim(ann, bench_ann),
        score_risk_dim(returns, loaded.get("drawdown_curve"), ann),
        score_stability_dim(monthly),
        cost_dim(
            stats, gross_pnl=gross_pnl, ann_return=ann, round_trip_cost=round_trip_cost
        ),
        consistency_dim(
            backtest_dates=loaded.get("dates"),
            backtest_equity=equity,
            ledger_rows=(ledger or {}).get("rows"),
            ledger_note=(ledger or {}).get("note"),
        ),
        capacity_dim(
            stats,
            median_amount_wan=amount.get("median_amount_wan"),
            n_positions=stats.get("median_holdings"),
            amount_note=amount.get("note"),
            impact=impact,
        ),
    ]
    return dims, {
        "trades": stats,
        "amount": amount,
        "annual_return": ann,
        # 月度收益与稳定性维**同一次**计算：图上柱子与卡上「月度胜率」必须对得上
        "monthly": monthly,
    }


# ── IO / 编排 ───────────────────────────────────────────────────────


def _benchmark_returns(start: str, end: str) -> np.ndarray:
    from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

    hub = QuantDBDataHub.get_instance()
    df = hub.fetch_series(
        "qdb_index_daily",
        BENCHMARK,
        int(start.replace("-", "").replace("/", "")[:8]),
        int(end.replace("-", "").replace("/", "")[:8]),
        columns=["close"],
    )
    if df is None or len(df) == 0:
        return np.empty(0)
    return curve_to_returns(df.sort_values("dt")["close"].astype(float).tolist())


def normalize_symbols(symbols: list[str]) -> list[str]:
    """成交代码 → QuantDB 后缀式（``sh600007``／``SH600007``／``600007`` → ``600007.SH``）。

    口径必须分层（CLAUDE.md）：回测 trades 里的小写 Qlib 形 ``sh600007`` 直接拿去查
    ``daily_forward`` 会**一行都匹配不上**，而 ``median()`` 对空集返回 NULL——
    静默变成 NaN，容量维看起来「算了」其实没数据。
    """
    from backend.shared.stock_utils import StockCodeUtil

    out: list[str] = []
    for raw in symbols:
        code = str(raw or "").strip()
        if not code or not _SYMBOL_RE.match(code):
            continue
        suffix = StockCodeUtil.to_suffix(code)
        if suffix:
            out.append(suffix)
    return sorted(set(out))


def _as_float(raw: Any) -> float | None:
    """数值或 None（NaN/Inf 一律当「没有值」——`median()` 对空集给的就是 NaN）。"""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _sample_evenly(items: list[str], cap: int) -> list[str]:
    """超上限时**等距抽样**（不取前 N 只）：按代码序截断会系统性偏向某个交易所。"""
    idx = np.linspace(0, len(items) - 1, num=cap).round().astype(int)
    return [items[i] for i in sorted(set(idx.tolist()))]


def _median_amount_wan(symbols: list[str], start: str, end: str) -> dict[str, Any]:
    """窗口内成交标的的 ``daily_forward.amount`` 中位（**万元**）→ 容量维输入。

    取不到就返回 ``{"note": …}``（调用方据此把容量维标缺省）——不抛、也不填 0；
    匹配到 0 行与 ``amount`` 全空是**两种不同的失败**，note 要分清。
    """
    clean = normalize_symbols(symbols)
    if not clean:
        return {"note": "无成交标的（symbol 缺失或不可归一），日成交额无从取数"}
    note = None
    if len(clean) > MAX_CAPACITY_SYMBOLS:
        note = f"成交标的 {len(clean)} 只超上限，等距抽 {MAX_CAPACITY_SYMBOLS} 只取中位"
        clean = _sample_evenly(clean, MAX_CAPACITY_SYMBOLS)
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        start_dt = int(str(start).replace("-", "").replace("/", "")[:8] or 0)
        end_dt = int(str(end).replace("-", "").replace("/", "")[:8] or 0)
        if not start_dt or not end_dt:
            return {"note": f"回测窗口不可解析（{start} ~ {end}）"}
        in_list = ", ".join(f"'{s}'" for s in clean)
        df = QuantDBDataHub.get_instance().query(
            "SELECT median(amount) AS m, count(*) AS n, count(amount) AS n_amount "
            "FROM qdb_daily_forward "
            f"WHERE symbol IN ({in_list}) AND dt BETWEEN {start_dt} AND {end_dt}"
        )
        row = df.iloc[0] if df is not None and len(df) else None
        matched = int(row["n"]) if row is not None else 0
        valued = int(row["n_amount"]) if row is not None else 0
        if matched == 0:
            return {
                "note": (
                    f"daily_forward 在 {start_dt}~{end_dt} 无匹配行"
                    f"（{len(clean)} 只归一后代码如 {clean[:3]}）——成交额取不到"
                )
            }
        median_wan = _as_float(row["m"]) if row is not None else None
        if median_wan is None:
            return {
                "note": (
                    f"匹配到 {matched} 行但 amount 全为空（{valued} 行有值）"
                    "——成交额取不到"
                )
            }
        return {
            "median_amount_wan": median_wan,
            "n_amount_rows": valued,
            "n_matched_rows": matched,
            "n_symbols_queried": len(clean),
            "amount_unit": "万元",
            **({"note": note} if note else {}),
        }
    except Exception as exc:  # noqa: BLE001 — 取数失败只影响容量维，如实带出原因
        return {"note": f"daily_forward.amount 取数失败：{type(exc).__name__}: {exc}"}


def _round_trip_cost() -> tuple[float, str]:
    """双边成本率：优先 CostModel 口径，取不到退回 BRAIN 默认 20bp 并写明降级。"""
    try:
        from backend.services.engine.inference.trading_cost import CostModel

        model = CostModel()
        return model.round_trip_cost(), "CostModel 默认（佣金+印花税+过户费+滑点）"
    except Exception as exc:  # noqa: BLE001 — 缺依赖时按文档默认值兜底
        return (
            FALLBACK_ROUND_TRIP_COST,
            f"CostModel 不可用（{type(exc).__name__}），退回 BRAIN 默认 20bp 双边",
        )


def parse_equity_curve(curve: list[Any]) -> tuple[list[str], list[float], int]:
    """``equity_curve`` → ``(dates, values, 丢弃点数)``。

    日期与净值**成对**取（丢点也丢日期）——两个列表必须始终等长，否则
    `zip(dates, values)` 的调用方（health_recheck）会静默错位。
    值为空/非数/NaN 的点剔除并计数：旧写法 ``float(row.get("value") or 0.0)``
    会把缺测读成 0，净值瞬间归零意味着 −100% 的假收益。
    """
    dates: list[str] = []
    values: list[float] = []
    dropped = 0
    for row in curve:
        value = _as_float(row.get("value")) if isinstance(row, dict) else None
        if value is None:
            dropped += 1
            continue
        dates.append(str(row.get("date") or ""))
        values.append(value)
    return dates, values, dropped


async def load_backtest_curve(
    backtest_id: str | None, file_path: str | None
) -> dict[str, Any]:
    """结果 JSON → {equity_curve, drawdown_curve, drawdown_entries, trades, …}。

    ``drawdown_curve`` 只给风险维算分用（值列表）；``drawdown_entries`` 是带日期的
    点对，给长序列侧车用（回撤曲线要与净值曲线共用 x 轴，没日期对不上）。
    """
    path = file_path
    if not path:
        from sqlalchemy import text as _text

        from backend.shared.database_manager_v2 import get_session

        def _resolve_existing(raw: str) -> str | None:
            for candidate in (raw, raw + ".json"):
                if Path(candidate).exists():
                    return candidate
            return None

        async def _query() -> str | None:
            async with get_session(read_only=True) as session:
                if backtest_id:
                    rows = (
                        await session.execute(
                            _text(
                                "SELECT result_file_path FROM qlib_backtest_runs "
                                "WHERE backtest_id = :b"
                            ),
                            {"b": backtest_id},
                        )
                    ).fetchall()
                else:
                    # 近期结果文件可能被清理：向下探测直至找到在盘的文件（最多 20 条）
                    rows = (
                        await session.execute(
                            _text(
                                "SELECT result_file_path FROM qlib_backtest_runs "
                                "WHERE status='completed' AND result_file_path IS NOT NULL "
                                "ORDER BY created_at DESC LIMIT 20"
                            )
                        )
                    ).fetchall()
            for row in rows:
                if row and row[0]:
                    hit = _resolve_existing(str(row[0]))
                    if hit:
                        return hit
            return None

        path = await _query()
        if not path:
            return {"error": "未找到回测结果（result_file_path 空）"}
    p = Path(str(path))
    if not p.exists() and Path(str(path) + ".json").exists():
        p = Path(str(path) + ".json")
    if not p.exists():
        return {"error": f"结果文件不存在: {path}"}
    data = json.loads(p.read_text(encoding="utf-8"))
    curve = data.get("equity_curve") or []
    if not curve:
        return {"error": "结果缺 equity_curve"}
    dates, values, equity_dropped = parse_equity_curve(curve)
    if not values:
        return {"error": "结果 equity_curve 无有效净值点"}
    # 回撤键名实测有两派（`drawdown` 51 份 / 兼带 `value` 10 份，另 2 份无回撤曲线）：
    # 只认 `value` 会把 51 份读成一条 0 线——「没证据」被当成「没回撤」
    dd_entries, dd_dropped = parse_drawdown_entries(data.get("drawdown_curve"))
    return {
        "equity_curve": values,
        "equity_dropped": equity_dropped,
        "drawdown_curve": [v for _d, v in dd_entries] or None,
        "drawdown_entries": dd_entries,
        "drawdown_dropped": dd_dropped,
        "trades": data.get("trades") or [],
        "performance_matrix": (
            data.get("performance_matrix")
            or data.get("param_matrix")
            or data.get("objective_curve")
        ),
        "start": dates[0] if dates else "",
        "end": dates[-1] if dates else "",
        "dates": dates,
        "path": str(p),
    }


async def _load_owner_ledger(backtest_id: str | None) -> dict[str, Any]:
    """一致性维输入：回测业主的模拟盘台账行（F2 接线，2026-10-15）。

    业主映射直接取 ``qlib_backtest_runs.user_id/tenant_id``（与取结果文件同一张
    表，不旁路猜业主）；qlib 回测为 A 股口径 → 快照按 CN 取行。回看窗口 90 天
    （与账户卡同款）；覆盖不到的天数在共同日对齐里自然缺省，不补不造。
    返回 ``{rows, note}``——任何取不到的形态都带 note 说明，绝不静默空集。
    """
    if not backtest_id:
        return {"rows": [], "note": "无 backtest_id（按文件路径评分），业主无从映射"}
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    async with get_session(read_only=True) as session:
        row = (
            await session.execute(
                _text(
                    "SELECT user_id, tenant_id FROM qlib_backtest_runs "
                    "WHERE backtest_id = :b LIMIT 1"
                ),
                {"b": str(backtest_id)},
            )
        ).fetchone()
    if not row or not str(row[0] or "").strip():
        return {"rows": [], "note": f"qlib_backtest_runs 无 {backtest_id} 的业主行"}
    tenant = str(row[1] or "default")
    user = str(row[0])
    from backend.scripts.eval.account_card import load_fund_snapshot_rows

    rows = await load_fund_snapshot_rows(tenant, user, market="CN", days=90)
    if not rows:
        return {
            "rows": [],
            "note": f"业主 {user} 的模拟盘快照表 90 天窗口内无行（账户未运行或无快照）",
        }
    return {"rows": rows, "note": None}


async def candidate_backtest_ids(*, limit: int = 20) -> list[str]:
    """近期 completed 且登记了结果文件路径的回测 ID（新→旧；文件仍在由 scored 时兜底）。"""
    from sqlalchemy import text as _text

    from backend.shared.database_manager_v2 import get_session

    async with get_session(read_only=True) as session:
        rows = (
            await session.execute(
                _text(
                    "SELECT backtest_id FROM qlib_backtest_runs "
                    "WHERE status='completed' AND result_file_path IS NOT NULL "
                    "AND result_file_path <> '' "
                    "ORDER BY created_at DESC LIMIT :n"
                ),
                {"n": max(1, int(limit))},
            )
        ).fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


async def save_result(result: dict[str, Any], *, snapshot_date: Any = None) -> bool:
    """策略卡结果 → eval_scores（run_all/CLI 共用同一条落表路径）。"""
    from backend.shared.eval_contract import save_eval_score

    return await save_eval_score(
        object_type="strategy",
        object_id=str(result["object_id"]),
        snapshot_date=snapshot_date or date.today(),
        score=result.get("score"),
        grade=result.get("grade"),
        low_confidence=bool(result.get("low_confidence")),
        red_line_failed=result.get("red_line_failed") or [],
        dimensions=result.get("dimensions") or {},
        inputs_version=result.get("inputs_version") or {},
        gate=result,
    )


def curve_scalars(combined: dict[str, Any]) -> dict[str, Any]:
    """图上的标量一律取自**卡上已算好的**维度 detail（同源，不重算）。

    重算会出现「图上年化 18.2%、卡上写 17.9%」这种两套数——用户只会怀疑整页。
    """
    dims = combined.get("dimensions") or {}
    ret = (dims.get("return") or {}).get("detail") or {}
    risk = (dims.get("risk") or {}).get("detail") or {}
    stab = (dims.get("stability") or {}).get("detail") or {}
    return {
        "score": combined.get("score"),
        "grade": combined.get("grade"),
        "annual_return": ret.get("annual_return"),
        "benchmark_annual": ret.get("benchmark_annual"),
        "excess_annual": ret.get("excess_annual"),
        "max_drawdown": risk.get("max_drawdown"),
        "annual_vol": risk.get("annual_vol"),
        "n_months": stab.get("months"),
        "monthly_win_rate": stab.get("monthly_win_rate"),
    }


def save_curve_sidecar(
    loaded: dict[str, Any],
    evidence: dict[str, Any],
    combined: dict[str, Any],
    *,
    object_id: str,
    backtest_id: str | None = None,
) -> dict[str, Any]:
    """回测曲线 → 长序列侧车（``data/eval_series/strategy/<id>.json``，设计 §1.6）。

    侧车文件名用回测 ID（CLI ``--file`` 直跑时退回结果文件主名——盘上文件名即 ID）。
    写不成不算失败，但**必须留痕**：``note`` 会随卡进 ``inputs_version``，前端缺图时
    能查到是没写还是没数据。
    """
    sidecar_id = (
        str(backtest_id or "").strip() or Path(str(loaded.get("path") or "")).stem
    )
    if not is_series_id(sidecar_id):
        return {
            "object_id": sidecar_id,
            "written": False,
            "bytes": 0,
            "note": f"object_id 不能作为侧车文件名（{sidecar_id!r}），未写长序列",
        }
    payload = strategy_series_payload(
        dates=loaded.get("dates") or [],
        equity=loaded.get("equity_curve") or [],
        drawdown_entries=loaded.get("drawdown_entries"),
        drawdown_dropped=int(loaded.get("drawdown_dropped") or 0),
        equity_dropped=int(loaded.get("equity_dropped") or 0),
        monthly=evidence.get("monthly"),
        scalars=curve_scalars(combined),
    )
    sidecar = save_series("strategy", sidecar_id, payload)
    parts: list[str] = []
    if sidecar_id != str(object_id):
        parts.append(
            f"侧车 id {sidecar_id} 与卡片 object_id {object_id} 不同（CLI 直跑），"
            "详情页按 object_id 取不到这张图"
        )
    if sidecar["note"]:
        parts.append(str(sidecar["note"]))
    return {
        "object_id": sidecar_id,
        "written": sidecar["written"],
        "bytes": sidecar["bytes"],
        "note": "；".join(parts) or None,
    }


def _index_closes_window(symbol: str, start: str, end: str) -> list[float]:
    """指数收盘窗口（YYYYMMDD 整形）；失败返回空表。"""
    from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

    try:
        df = QuantDBDataHub.get_instance().fetch_series(
            "qdb_index_daily",
            symbol,
            int(str(start).replace("-", "")[:8]),
            int(str(end).replace("-", "")[:8]),
            columns=["close"],
        )
    except Exception:  # noqa: BLE001 — 体检缺 regime 只影响该块
        return []
    if df is None or len(df) == 0:
        return []
    return df.sort_values("dt")["close"].astype(float).tolist()


def _load_close_map(
    trades: list[dict[str, Any]], start: str, end: str, *, max_symbols: int = 300
) -> dict[tuple[str, str], float]:
    """成交标的的日收盘映射 ``(symbol, YYYYMMDD) → close``（TCA 基准）。"""
    symbols = normalize_symbols([str(t.get("symbol") or "") for t in trades or []])
    if not symbols or not start or not end:
        return {}
    if len(symbols) > max_symbols:
        symbols = _sample_evenly(symbols, max_symbols)
    in_list = ", ".join(f"'{s}'" for s in symbols)
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        df = QuantDBDataHub.get_instance().query(
            "SELECT symbol, dt, close FROM qdb_daily_forward "
            f"WHERE symbol IN ({in_list}) "
            f"AND dt BETWEEN {int(start.replace('-', '')[:8])} "
            f"AND {int(end.replace('-', '')[:8])}"
        )
    except Exception:  # noqa: BLE001 — TCA 缺省，不拖垮策略卡
        return {}
    if df is None or len(df) == 0:
        return {}
    return {
        (str(r["symbol"]), str(int(r["dt"]))): float(r["close"])
        for r in df.to_dict("records")
        if r.get("close") is not None and float(r["close"]) > 0
    }


def _strategy_health(
    returns: np.ndarray,
    *,
    bench: np.ndarray,
    regime_closes: list[float],
    daily_turnover: float | None,
    performance_matrix: Any | None,
) -> dict[str, Any]:
    """策略收益 → 九项体检（严格口径；PBO 缺失最高 B）。"""
    from backend.scripts.eval.health_check import run_health_check

    n = len(returns)
    turnover_series = (
        [float(daily_turnover)] * n if daily_turnover is not None else None
    )
    return run_health_check(
        returns,
        benchmark_returns=bench if len(bench) else None,
        index_closes=regime_closes if regime_closes else None,
        daily_turnover=turnover_series,
        performance_matrix=performance_matrix,
        strict=True,
    )


def _impact_estimate(
    stats: dict[str, Any],
    amount_stats: dict[str, Any],
    *,
    returns: np.ndarray,
    round_trip_cost: float | None,
) -> dict[str, Any]:
    """冲击成本下的容量上限（P1-3）。"""
    if stats.get("insufficient"):
        return {"sufficient": False, "reason": stats.get("note") or "成交流水不可用"}
    median_wan = amount_stats.get("median_amount_wan")
    if median_wan is None:
        return {
            "sufficient": False,
            "reason": amount_stats.get("note") or "中位日成交额未取到",
        }
    daily_vol_bps = float(np.std(returns, ddof=1)) * 1e4 if len(returns) > 1 else None
    gross_annual = float(np.mean(returns)) * TRADING_DAYS if len(returns) else None
    return capacity_with_impact(
        daily_turnover=stats.get("daily_turnover"),
        median_amount_yuan=float(median_wan) * 1e4,
        n_positions=stats.get("median_holdings"),
        daily_vol_bps=daily_vol_bps,
        gross_annual=gross_annual,
        round_trip_cost=float(round_trip_cost or FALLBACK_ROUND_TRIP_COST),
    )


async def score_strategy(
    backtest_id: str | None = None, file_path: str | None = None
) -> dict[str, Any]:
    loaded = await load_backtest_curve(backtest_id, file_path)
    if loaded.get("error"):
        # 结果文件已被清理的历史行 → skipped（正常状态）；调用方据此与真异常区分
        return {
            "object_type": "strategy",
            "object_id": backtest_id or file_path or "",
            "error": loaded["error"],
            "skipped": True,
        }
    bench = (
        _benchmark_returns(loaded["start"], loaded["end"])
        if loaded.get("start") and loaded.get("end")
        else np.empty(0)
    )
    bench_ann = annualized_return(bench) if len(bench) else None
    round_trip_cost, cost_source = _round_trip_cost()
    symbols = [str(t.get("symbol") or "") for t in (loaded.get("trades") or [])]
    amount_stats = _median_amount_wan(
        symbols, loaded.get("start", ""), loaded.get("end", "")
    )
    returns = curve_to_returns(loaded["equity_curve"])
    impact = _impact_estimate(
        trade_stats(loaded.get("trades") or [], loaded["equity_curve"]),
        amount_stats,
        returns=returns,
        round_trip_cost=round_trip_cost,
    )
    ledger = await _load_owner_ledger(backtest_id)
    dims, evidence = strategy_dims(
        loaded,
        bench_ann=bench_ann,
        amount_stats=amount_stats,
        round_trip_cost=round_trip_cost,
        ledger=ledger,
        impact=impact,
    )
    regime_closes = (
        _index_closes_window(
            BENCHMARK, loaded.get("start", ""), loaded.get("end", "")
        )
        if loaded.get("start") and loaded.get("end")
        else []
    )
    health = _strategy_health(
        returns,
        bench=bench,
        regime_closes=regime_closes,
        daily_turnover=evidence.get("trades", {}).get("daily_turnover"),
        performance_matrix=loaded.get("performance_matrix"),
    )
    close_map = _load_close_map(
        loaded.get("trades") or [], loaded.get("start", ""), loaded.get("end", "")
    )
    tca = implementation_shortfall(loaded.get("trades") or [], close_map)
    grade_cap: float | None = None
    cap_reasons: list[str] = []
    verdict = str(health.get("verdict") or "").upper()
    if verdict in {"L", "E"}:
        grade_cap = 59.0
        cap_reasons.append(
            f"回测体检结论 {verdict}（{health.get('verdict_label')}）：封顶 D"
            + (
                "；" + "；".join((health.get("reasons") or [])[:2])
                if health.get("reasons")
                else ""
            )
        )
    elif verdict == "B":
        grade_cap = 84.0
        cap_reasons.append(
            "回测体检结论 B（beta 主导/PBO 缺失）：最高 B"
        )
    if tca.get("sufficient") and float(tca.get("slippage_bps_median") or 0) > 30:
        grade_cap = min(grade_cap or 84.0, 84.0)
        cap_reasons.append(
            f"TCA 滑点中位 {tca.get('slippage_bps_median')}bp > 30bp：执行成本偏高，最高 B"
        )
    combined = combine_dimension_scores(
        dims,
        core_dims=("return", "risk"),
        grade_cap=grade_cap,
        cap_reasons=cap_reasons,
    )
    try:
        from backend.scripts.eval.risk_profile import risk_profile

        daily_pairs = list(
            zip((loaded.get("dates") or [])[1:], returns, strict=False)
        )
        beta = (health.get("tests", {}).get("factor_regression") or {}).get("beta")
        risk = risk_profile(daily_pairs, beta=beta, ff5=True)
    except Exception as exc:  # noqa: BLE001 — 风险画像缺省，不拖垮策略卡
        risk = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
    object_id = backtest_id or loaded.get("path") or str(file_path)
    sidecar = save_curve_sidecar(
        loaded, evidence, combined, object_id=object_id, backtest_id=backtest_id
    )
    return {
        "object_type": "strategy",
        "object_id": object_id,
        "window": [loaded["start"], loaded["end"]],
        "n_days": len(curve_to_returns(loaded["equity_curve"])),
        "inputs_version": {
            "backtest_id": backtest_id,
            "file": str(file_path),
            "weights": WEIGHTS,
            "benchmark": BENCHMARK,
            "round_trip_cost": round_trip_cost,
            "cost_source": cost_source,
            "health": health,
            "impact": impact,
            "tca": tca,
            "risk_profile": risk,
            "evidence": {
                **evidence,
                "monthly": [
                    [month, round(float(ret), 6)]
                    for month, ret in evidence.get("monthly") or []
                ],
                "annual_return": (
                    round(evidence["annual_return"], 6)
                    if evidence.get("annual_return") is not None
                    else None
                ),
            },
            # 长序列走 `data/eval_series/strategy/<id>.json`（§1.6）：列表接口只带
            # 标量，曲线按需取——写失败在这里如实留痕，不静默丢图
            "series_sidecar": sidecar,
        },
        **combined,
    }


def render_card(result: dict[str, Any]) -> str:
    if result.get("error"):
        return f"策略卡 {result.get('object_id')}：{result['error']}"
    lines = [
        f"策略评分卡 {result['object_id']}：{result.get('score')} 分 ｜评级 {result.get('grade')}"
        f"（{result.get('window', ['', ''])[0]} ~ {result.get('window', ['', ''])[1]}）",
        "─" * 46,
    ]
    for key, dim in (result.get("dimensions") or {}).items():
        score = dim.get("score")
        lines.append(
            f"{dim.get('label')}({key}): {score if score is not None else '缺省'} × {dim.get('weight')}"
            + ("  ⚠红线" if dim.get("red_line_failed") else "")
        )
    if result.get("missing_dims"):
        lines.append(f"缺省维度（权重归一）: {result['missing_dims']}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="策略评分卡（T-P4-05b）")
    parser.add_argument("--backtest-id", default=None)
    parser.add_argument("--file", default=None, help="直接指定结果 JSON 路径")
    parser.add_argument("--save", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = asyncio.run(score_strategy(args.backtest_id, args.file))
    if args.save and not result.get("error"):

        async def _run():
            from backend.shared.database_manager_v2 import close_database

            try:
                return await save_result(result)
            finally:
                await close_database()

        asyncio.run(_run())
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(render_card(result))
    return 0 if not result.get("error") else 2


if __name__ == "__main__":
    raise SystemExit(main())
