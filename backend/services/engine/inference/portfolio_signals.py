"""Owner-scoped portfolio inputs from completed inference snapshots."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import date, timedelta
from math import isfinite
from typing import Any

from sqlalchemy import text

from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub
from backend.services.engine.inference.score_snapshot import same_run_scores_sql
from backend.services.engine.services.model_inference_persistence import (
    model_inference_persistence,
)
from backend.shared.database_manager_v2 import get_session
from backend.shared.portfolio_construction import Candidate
from backend.shared.stock_utils import StockCodeUtil

_FEATURES = "6_ml_datasets/features_daily"
UNKNOWN_INDUSTRY = "未知"


class PortfolioBatchNotFound(ValueError):
    pass


def batch_pool(run: dict[str, Any]) -> str:
    return run.get("pool_id") or (run.get("request_json") or {}).get("pool_id") or ""


async def completed_batch(run_id: str, tenant_id: str, user_id: str) -> dict[str, Any]:
    if not tenant_id or not user_id:
        raise PortfolioBatchNotFound("推理批次不存在")
    run = await model_inference_persistence.get_run(
        run_id=run_id, tenant_id=tenant_id, user_id=user_id
    )
    if run is None:
        raise PortfolioBatchNotFound("推理批次不存在")
    if run["status"] != "completed":
        raise ValueError("请选择已完成的推理批次")
    return run


def _industries(dates: list[str]) -> dict[tuple[str, str], str]:
    hub = QuantDBDataHub()
    partitions = [date.fromisoformat(day).strftime("%Y%m%d") for day in dates]
    valid = [
        day
        for day in partitions
        if {"symbol", "industry_name"} <= hub.partition_columns(_FEATURES, day)
    ]
    frame = hub._read_partitioned(
        _FEATURES, valid, cols="symbol, industry_name"
    ).dropna()
    result = {}
    for row in frame.itertuples(index=False):
        day = str(row.dt).replace("-", "")[:8]
        symbol = StockCodeUtil.to_suffix(row.symbol)
        industry = str(row.industry_name).strip()
        if industry and industry.lower() not in {"nan", "none", "null"}:
            result[day, symbol] = industry
    return result


def _st_flags(dates: list[str]) -> dict[tuple[str, str], bool]:
    hub = QuantDBDataHub()
    partitions = [date.fromisoformat(day).strftime("%Y%m%d") for day in dates]
    valid = [
        day
        for day in partitions
        if {"symbol", "is_st"} <= hub.partition_columns(_FEATURES, day)
    ]
    if not valid:
        return {}
    frame = hub._read_partitioned(_FEATURES, valid, cols="symbol, is_st").dropna()
    result: dict[tuple[str, str], bool] = {}
    for row in frame.itertuples(index=False):
        day = str(row.dt).replace("-", "")[:8]
        symbol = StockCodeUtil.to_suffix(row.symbol)
        value = str(row.is_st).strip().lower()
        if value in {"0", "0.0", "false", "1", "1.0", "true"}:
            result[day, symbol] = value in {"1", "1.0", "true"}
    return result


def _volatilities(dates: list[str]) -> dict[tuple[str, str], float]:
    hub = QuantDBDataHub()
    partitions = [date.fromisoformat(day).strftime("%Y%m%d") for day in dates]
    valid = [
        day
        for day in partitions
        if {"symbol", "vol_std_20"} <= hub.partition_columns(_FEATURES, day)
    ]
    if not valid:
        return {}
    frame = hub._read_partitioned(_FEATURES, valid, cols="symbol, vol_std_20").dropna()
    result: dict[tuple[str, str], float] = {}
    for row in frame.itertuples(index=False):
        day = str(row.dt).replace("-", "")[:8]
        symbol = StockCodeUtil.to_suffix(row.symbol)
        try:
            vol = float(row.vol_std_20)
        except (TypeError, ValueError):
            continue
        if isfinite(vol) and vol > 0:
            result[day, symbol] = vol
    return result


def _candidates(
    rows,
    industries: dict[tuple[str, str], str],
    st_flags: dict[tuple[str, str], bool] | None = None,
    volatilities: dict[tuple[str, str], float] | None = None,
) -> list[Candidate]:
    result = []
    for row in rows:
        symbol = StockCodeUtil.to_suffix(row["symbol"])
        score = float(row["fusion_score"])
        if StockCodeUtil.exchange(symbol) and isfinite(score):
            day = row["data_trade_date"].strftime("%Y%m%d")
            stock_name = row.get("stock_name") or symbol
            flagged = st_flags.get((day, symbol)) if st_flags else None
            is_st = flagged if flagged is not None else ("ST" in str(stock_name).upper())
            vol = volatilities.get((day, symbol)) if volatilities else None
            result.append(
                Candidate(
                    symbol,
                    score,
                    industries.get((day, symbol), UNKNOWN_INDUSTRY),
                    stock_name,
                    is_st=is_st,
                    volatility=vol,
                )
            )
    return result


async def batch_candidates(
    run_id: str,
    tenant_id: str,
    user_id: str,
    *,
    exclude_st: bool = False,
    include_volatility: bool = False,
) -> tuple[dict[str, Any], list[Candidate]]:
    run = await completed_batch(run_id, tenant_id, user_id)
    source = same_run_scores_sql(run_predicate="run_id = :run_id")
    data_day = date.fromisoformat(run["data_trade_date"])
    async with get_session(read_only=True) as session:
        rows = (
            (
                await session.execute(
                    text(f"""
            SELECT score.symbol, score.fusion_score, stocks.name AS stock_name,
                   CAST(:data_day AS date) AS data_trade_date
            FROM {source} score
            LEFT JOIN stocks ON stocks.symbol = score.symbol
            WHERE score.fusion_score IS NOT NULL
        """),
                    {
                        "run_id": run_id,
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "data_day": data_day,
                    },
                )
            )
            .mappings()
            .all()
        )
    industries = await asyncio.to_thread(_industries, [data_day.isoformat()])
    st_flags = (
        await asyncio.to_thread(_st_flags, [data_day.isoformat()])
        if exclude_st
        else None
    )
    volatilities = (
        await asyncio.to_thread(_volatilities, [data_day.isoformat()])
        if include_volatility
        else None
    )
    return run, _candidates(rows, industries, st_flags, volatilities)


async def historical_candidates(
    run_id: str,
    tenant_id: str,
    user_id: str,
    start: date,
    end: date,
    candidate_count: int,
    *,
    exclude_st: bool = False,
    include_volatility: bool = False,
    keep_held_scores: bool = False,
) -> dict[date, list[Candidate]]:
    anchor = await completed_batch(run_id, tenant_id, user_id)
    source = same_run_scores_sql(
        run_predicate="run_id IN (SELECT selected_runs.run_id FROM selected_runs)"
    )
    fetch_limit = candidate_count * 2 if exclude_st else candidate_count
    params = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "model_id": anchor["model_id"],
        "effective_model_id": anchor.get("effective_model_id") or anchor["model_id"],
        "pool_id": batch_pool(anchor),
        "start": start,
        "end": end,
        "candidate_count": fetch_limit,
        "keep_held_scores": keep_held_scores,
    }
    async with get_session(read_only=True) as session:
        rows = (
            (
                await session.execute(
                    text(f"""
            WITH selected_runs AS (
                SELECT DISTINCT ON (prediction_trade_date)
                    run_id, prediction_trade_date, data_trade_date
                FROM qm_model_inference_runs
                WHERE tenant_id = :tenant_id AND user_id = :user_id
                  AND model_id = :model_id
                  AND COALESCE(NULLIF(pool_id, ''), request_json->>'pool_id', '') = :pool_id
                  AND COALESCE(NULLIF(effective_model_id, ''), model_id) = :effective_model_id
                  AND status = 'completed' AND signals_count > 0
                  AND prediction_trade_date BETWEEN :start AND :end
                  AND data_trade_date < prediction_trade_date
                  AND updated_at < ((prediction_trade_date + TIME '09:30') AT TIME ZONE 'Asia/Shanghai')
                ORDER BY prediction_trade_date, updated_at DESC, run_id DESC
            ), ranked AS (
                SELECT r.prediction_trade_date, r.data_trade_date, s.symbol, s.fusion_score,
                    ROW_NUMBER() OVER (
                        PARTITION BY r.prediction_trade_date
                        ORDER BY s.fusion_score DESC, s.symbol
                    ) AS rank
                FROM {source} s
                JOIN selected_runs r ON s.run_id = r.run_id
                WHERE s.fusion_score IS NOT NULL
                  AND s.fusion_score > '-Infinity'::float8
                  AND s.fusion_score < 'Infinity'::float8
            ), ever_candidate AS (
                SELECT DISTINCT symbol
                FROM ranked
                WHERE rank <= :candidate_count
            )
            SELECT prediction_trade_date, data_trade_date, symbol, fusion_score
            FROM ranked
            WHERE rank <= :candidate_count
               OR (:keep_held_scores AND symbol IN (SELECT symbol FROM ever_candidate))
            ORDER BY prediction_trade_date, rank
        """),
                    params,
                )
            )
            .mappings()
            .all()
        )
    if len({row["prediction_trade_date"] for row in rows}) < 2:
        raise ValueError("区间内同模型、同股票池的开盘前有效信号不足两个批次")
    dates = sorted({row["data_trade_date"].isoformat() for row in rows})
    industries = await asyncio.to_thread(_industries, dates)
    st_flags = await asyncio.to_thread(_st_flags, dates) if exclude_st else None
    volatilities = (
        await asyncio.to_thread(_volatilities, dates) if include_volatility else None
    )
    by_day = defaultdict(list)
    for row in rows:
        by_day[row["prediction_trade_date"]].append(row)
    return {
        day: _candidates(day_rows, industries, st_flags, volatilities)
        for day, day_rows in by_day.items()
    }


async def historical_batch_summary(
    run_id: str, tenant_id: str, user_id: str
) -> dict[str, Any]:
    anchor = await completed_batch(run_id, tenant_id, user_id)
    params = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "model_id": anchor["model_id"],
        "effective_model_id": anchor.get("effective_model_id") or anchor["model_id"],
        "pool_id": batch_pool(anchor),
    }
    async with get_session(read_only=True) as session:
        rows = (
            await session.execute(
                text("""
                    SELECT DISTINCT prediction_trade_date
                    FROM qm_model_inference_runs
                    WHERE tenant_id = :tenant_id AND user_id = :user_id
                      AND model_id = :model_id
                      AND COALESCE(NULLIF(pool_id, ''), request_json->>'pool_id', '') = :pool_id
                      AND COALESCE(NULLIF(effective_model_id, ''), model_id) = :effective_model_id
                      AND status = 'completed' AND signals_count > 0
                      AND data_trade_date < prediction_trade_date
                      AND updated_at < ((prediction_trade_date + TIME '09:30') AT TIME ZONE 'Asia/Shanghai')
                    ORDER BY prediction_trade_date ASC
                """),
                params,
            )
        ).scalars().all()
    dates = [
        day if isinstance(day, date) else date.fromisoformat(str(day)[:10])
        for day in rows
    ]
    if not dates:
        return {
            "count": 0,
            "earliest_date": None,
            "latest_date": None,
            "recommended_start": None,
            "recommended_end": None,
        }
    earliest = dates[0]
    latest = dates[-1]
    window_start = latest - timedelta(days=366)
    in_window = [day for day in dates if day >= window_start]
    can_backtest = len(in_window) >= 2
    return {
        "count": len(dates),
        "earliest_date": earliest.isoformat(),
        "latest_date": latest.isoformat(),
        "recommended_start": in_window[0].isoformat() if can_backtest else None,
        "recommended_end": latest.isoformat() if can_backtest else None,
    }
