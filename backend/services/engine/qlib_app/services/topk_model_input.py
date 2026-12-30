"""Admit and freeze point-in-time, owner-scoped model scores for daily TopK."""

from __future__ import annotations

import asyncio
import base64
from datetime import date, datetime
from io import BytesIO
import os

import pandas as pd
from sqlalchemy import text

from backend.services.engine.qlib_app.schemas.backtest import QlibBacktestRequest
from backend.shared.database_manager_v2 import get_session
from backend.shared.model_artifact_paths import (
    inspect_user_model_artifact_dir,
    safe_model_artifact_file,
)
from backend.shared.model_registry import model_registry_service
from backend.shared.quantdb_reader import QDB
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.strategy_runtime.quantdb_topk import (
    MAX_FROZEN_PRED_BYTES,
    FrozenTopKScores,
    decode_frozen_topk_parquet,
    load_model_pred_scores,
)

MAX_OFFLINE_PRED_ROWS = 1_500_000


def pandas_model_topk_pilot_enabled() -> bool:
    return os.getenv("PANDAS_MODEL_TOPK_PILOT_ENABLED", "false").strip().lower() in {
        "true",
        "1",
        "yes",
        "on",
    }


async def _historical_scores(request, days, *, pool_id, model_created_at):
    # The per-run table retains the original score cross-section when later
    # predictions replace the daily table. Join both tables by run and owner.
    sql = text("""
        WITH sessions AS (
            SELECT * FROM unnest(CAST(:execution_days AS date[]), CAST(:signal_days AS date[]))
                AS d(execution_day, signal_day)
        ), selected AS (
            SELECT DISTINCT ON (d.execution_day)
                d.execution_day, d.signal_day, r.run_id,
                r.tenant_id, r.user_id, r.updated_at AS available_at
            FROM sessions d
            JOIN qm_model_inference_runs r
              ON r.prediction_trade_date = d.execution_day
             AND r.data_trade_date = d.signal_day
            WHERE r.tenant_id = :tenant_id AND r.user_id = :user_id
              AND r.model_id = :model_id AND r.effective_model_id = :model_id
              AND r.fallback_used IS FALSE AND r.status = 'completed' AND r.signals_count > 0
              AND COALESCE(NULLIF(r.pool_id, ''), r.request_json->>'pool_id', '') = :pool_id
              AND r.updated_at >= :model_created_at
              AND r.updated_at >= ((d.signal_day + TIME '15:00') AT TIME ZONE 'Asia/Shanghai')
              AND r.updated_at < ((d.execution_day + TIME '09:30') AT TIME ZONE 'Asia/Shanghai')
            ORDER BY d.execution_day, r.updated_at DESC, r.run_id DESC
        )
        SELECT r.signal_day AS trade_date, r.execution_day, r.run_id, r.available_at,
               s.symbol, s.fusion_score AS pred
        FROM selected r
        JOIN engine_signal_scores_by_run s
          ON s.run_id = r.run_id AND s.tenant_id = r.tenant_id AND s.user_id = r.user_id
         AND s.trade_date = r.execution_day
        WHERE s.symbol = ANY(CAST(:symbols AS text[]))
          AND s.created_at >= :model_created_at AND s.created_at <= r.available_at
          AND s.created_at >= ((r.signal_day + TIME '15:00') AT TIME ZONE 'Asia/Shanghai')
        ORDER BY r.signal_day, s.symbol
        LIMIT :row_limit
    """)
    async with get_session(read_only=True) as session:
        rows = await session.execute(
            sql,
            {
                "tenant_id": request.tenant_id,
                "user_id": request.user_id,
                "model_id": request.quantdb_topk.model_id,
                "pool_id": pool_id,
                "model_created_at": model_created_at,
                "execution_days": days[1:],
                "signal_days": days[:-1],
                "symbols": request.quantdb_topk.symbols,
                "row_limit": 500_001,
            },
        )
        return rows.mappings().all()


def _read_offline_pred_frame(model: dict, request: QlibBacktestRequest, days: list[date]) -> tuple[pd.DataFrame, str]:
    """Read an owner-authorized offline ``pred.parquet`` or ``pred.pkl`` artifact.

    This path serves historical backtests where daily pre-open inference logs
    do not exist. Callers must label outputs as ``offline_model_pred`` with
    ``pit_verified=False`` and must never fabricate inference timestamps.
    """
    model_dir, reason = inspect_user_model_artifact_dir(
        model,
        tenant_id=request.tenant_id,
        user_id=request.user_id,
        allow_system_read=True,
    )
    if model_dir is None:
        raise ValueError(f"模型预测文件不可访问：{reason}")

    signal_days = days[:-1]
    min_day, max_day = min(signal_days), max(signal_days)
    signal_day_set = set(signal_days)
    symbol_set = set(request.quantdb_topk.symbols)

    candidate = None
    for fname in ("pred.parquet", "pred.pkl"):
        found = safe_model_artifact_file(model_dir, fname)
        if found is not None and found.exists():
            candidate = found
            break
    if candidate is None:
        raise ValueError("模型目录下未找到可用的 pred.parquet 或 pred.pkl 预测文件")

    if candidate.suffix == ".parquet":
        try:
            raw = pd.read_parquet(
                candidate,
                columns=["trade_date", "symbol", "pred"],
                filters=[
                    ("trade_date", ">=", pd.Timestamp(min_day)),
                    ("trade_date", "<=", pd.Timestamp(max_day)),
                ],
            )
        except Exception:
            raw = pd.read_parquet(candidate, columns=["trade_date", "symbol", "pred"])
    else:
        from backend.services.engine.qlib_app.utils.qlib_utils import np_patch

        with np_patch():
            pkl = pd.read_pickle(candidate)
        if isinstance(pkl, pd.Series):
            pkl = pkl.to_frame("pred")
        if not isinstance(pkl, pd.DataFrame):
            raise ValueError("pred.pkl 格式不支持，请提供 DataFrame/Series")
        if "datetime" not in pkl.index.names or "instrument" not in pkl.index.names:
            raise ValueError("pred.pkl 索引必须包含 datetime 和 instrument")
        score_col = "score" if "score" in pkl.columns else pkl.columns[-1]
        raw = (
            pkl[[score_col]]
            .rename(columns={score_col: "pred"})
            .reset_index()
            .rename(columns={"datetime": "trade_date", "instrument": "symbol"})
        )

    if raw.empty:
        raise ValueError("模型离线预测文件在回测区间内没有记录")
    raw = raw[["trade_date", "symbol", "pred"]].copy()
    raw["trade_date"] = pd.to_datetime(raw["trade_date"]).dt.date
    raw = raw[raw["trade_date"].isin(signal_day_set)]
    if raw.empty:
        raise ValueError("模型离线预测文件未覆盖所选回测交易日")
    raw["symbol"] = raw["symbol"].astype(str).map(StockCodeUtil.to_suffix)
    raw = raw[raw["symbol"].isin(symbol_set)]
    if raw.empty:
        raise ValueError("模型离线预测文件未覆盖所选股票池")
    if len(raw) > MAX_OFFLINE_PRED_ROWS:
        raise ValueError("离线模型预测超过 150 万行，请缩短回测区间或缩小股票池")
    return raw, candidate.name


def _freeze(
    request,
    days,
    rows,
    source_run_id,
    pool_id,
    *,
    prediction_source: str = "pit_inference_snapshot",
    pit_verified: bool = True,
    artifact_file: str | None = None,
    max_rows: int = 500_000,
):
    if isinstance(rows, pd.DataFrame):
        frame = rows
        empty = frame.empty
    else:
        empty = not rows
        frame = pd.DataFrame.from_records(rows) if not empty else pd.DataFrame()
    if empty:
        raise ValueError("区间内没有同属主、同模型和股票池的开盘前预测快照")
    if len(frame) > max_rows:
        raise ValueError(f"真实模型 TopK 分数超过 {max_rows} 行，请缩短回测区间或缩小股票池")
    snapshot = load_model_pred_scores(request.quantdb_topk, None, days, frame=frame)
    if any(
        len(scores) < request.strategy_params.topk
        for scores in snapshot.scores.values()
    ):
        raise ValueError("至少一个信号日的有效预测数量小于 TopK")
    parquet = pd.DataFrame(
        [
            (pd.Timestamp(day), symbol, score)
            for day, scores in snapshot.scores.items()
            for symbol, score in scores.items()
        ],
        columns=["trade_date", "symbol", "pred"],
    ).to_parquet(index=False, compression="zstd")
    if len(parquet) > MAX_FROZEN_PRED_BYTES:
        raise ValueError(
            f"冻结的模型预测超过 {MAX_FROZEN_PRED_BYTES // (1024 * 1024)} MiB，请缩短回测区间或缩小股票池"
        )
    meta: dict = {
        "model_id": request.quantdb_topk.model_id,
        "training_run_id": source_run_id,
        "pool_id": pool_id or None,
        "signal_digest": snapshot.digest,
        "prediction_source": prediction_source,
        "pit_verified": pit_verified,
    }
    if artifact_file is not None:
        meta["artifact_file"] = artifact_file
    if pit_verified:
        meta["prediction_batches"] = [
            {
                "signal_date": row.trade_date.isoformat(),
                "execution_date": row.execution_day.isoformat(),
                "run_id": row.run_id,
                "available_at": row.available_at.isoformat(),
            }
            for row in frame.drop_duplicates("trade_date").itertuples(index=False)
        ]
    return {
        "parquet": base64.b64encode(parquet).decode("ascii"),
        "meta": meta,
    }


async def admit_topk_prediction(
    request: QlibBacktestRequest, *, pool_id: str = ""
) -> None:
    spec = request.quantdb_topk
    if spec is None or spec.model_id is None:
        return
    model = await model_registry_service.get_model(
        tenant_id=request.tenant_id,
        user_id=request.user_id,
        model_id=spec.model_id,
    )
    if model is None and spec.prediction_source == "offline":
        resolved = await model_registry_service.resolve_effective_model(
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            model_id=spec.model_id,
        )
        if (
            resolved.model_source == "explicit_system_model"
            and resolved.effective_model_id == spec.model_id
        ):
            model = {
                "storage_path": resolved.storage_path,
                "status": resolved.status,
                "metadata_json": {"system_default": True},
            }
    if not model or model.get("status") not in {"ready", "active"}:
        raise ValueError("模型不可用或不属于当前用户")
    days = await asyncio.to_thread(
        QDB.trading_days,
        date.fromisoformat(request.start_date),
        date.fromisoformat(request.end_date),
    )
    if len(days) < 2:
        raise ValueError("真实模型 TopK 至少需要两个交易日")

    if spec.prediction_source == "offline":
        frame, artifact_file = await asyncio.to_thread(
            _read_offline_pred_frame, model, request, days
        )
        snapshot = await asyncio.to_thread(
            _freeze,
            request,
            days,
            frame,
            model.get("source_run_id"),
            pool_id,
            prediction_source="offline_model_pred",
            pit_verified=False,
            artifact_file=artifact_file,
            max_rows=MAX_OFFLINE_PRED_ROWS,
        )
    else:
        if not model.get("source_run_id") or not model.get("created_at"):
            raise ValueError("模型不可用，或缺少当前用户可用的训练来源记录")
        created_at = datetime.fromisoformat(model["created_at"].replace("Z", "+00:00"))
        if created_at.utcoffset() is None:
            raise ValueError("模型注册时间缺少时区")
        rows = await _historical_scores(
            request, days, pool_id=pool_id, model_created_at=created_at
        )
        snapshot = await asyncio.to_thread(
            _freeze, request, days, rows, model["source_run_id"], pool_id
        )
    spec.expected_signal_digest = snapshot["meta"]["signal_digest"]
    request._trusted_topk_prediction = snapshot


def read_topk_prediction(request: QlibBacktestRequest) -> FrozenTopKScores:
    spec = request.quantdb_topk
    snapshot = request._trusted_topk_prediction
    if spec is None or not spec.expected_signal_digest or not snapshot:
        raise ValueError("真实模型 TopK 缺少提交时验证的预测快照，请重新提交")
    days = QDB.trading_days(
        date.fromisoformat(request.start_date), date.fromisoformat(request.end_date)
    )
    frame = pd.read_parquet(BytesIO(decode_frozen_topk_parquet(snapshot["parquet"])))
    return load_model_pred_scores(spec, None, days, frame=frame)
