"""Inference tools."""

from datetime import datetime
from zoneinfo import ZoneInfo

from ..config import config
from ..errors import McpError
from ..registry import arg, build_input_schema, register_tool
from ..shaper import normalize_symbol_arg, to_bool
from ._helpers import ensure_capacity, first_str, submitted, to_int

BUSINESS_TZ = ZoneInfo("Asia/Shanghai")
BATCH_MODES = {"lookback", "range"}


async def _resolve_model_id(ctx, model_id) -> str:
    value = str(model_id or "").strip()
    if value:
        return value
    try:
        default = await ctx.fetch(
            "model.default", "api", "/api/v1/models/default", raw=True
        )
    except McpError as exc:
        if exc.code == "NOT_FOUND":
            raise McpError(
                "INVALID_ARGUMENT",
                "未提供 model_id，且当前用户还没有默认模型",
            ) from exc
        raise
    if isinstance(default, dict):
        resolved = first_str(default, "model_id", "id", "modelId")
        if resolved:
            return resolved
    raise McpError(
        "INVALID_ARGUMENT", "未提供 model_id，且无法解析当前用户默认模型"
    )


@register_tool(
    name="qm_run_inference",
    description=(
        "运行模型推理。默认 batch（批量异步，返回 task_id）；"
        "mode=single 时同步执行并直接返回结果，适合小范围单日推理。"
        "模型分数不是买卖信号。"
    ),
    input_schema=build_input_schema(
        {
            "mode": arg("执行方式", enum=["batch", "single"], default="batch"),
            "model_id": arg("模型 ID", description="省略时使用当前用户默认模型"),
            "inference_date": arg("单次推理日期", description="mode=single 使用，YYYY-MM-DD"),
            "pool_id": arg("股票池", description="如 pool:csi300 / csi300 / all"),
            "batch_mode": arg("批量模式", enum=["lookback", "range"], default="lookback"),
            "anchor_date": arg(
                "锚定日期", description="lookback 模式使用，YYYY-MM-DD；省略时取今天"
            ),
            "window_days": arg("回溯交易日", type="integer", minimum=1, maximum=60),
            "start_date": arg("区间开始", description="range 模式使用，YYYY-MM-DD"),
            "end_date": arg("区间结束", description="range 模式使用，YYYY-MM-DD"),
            "top_k": arg("Top-K", type="integer", minimum=1, maximum=500, default=20),
            "side": arg("方向", enum=["long", "short", "both"], default="both"),
            "reuse_existing": arg("复用已有结果", type="boolean", default=True),
            "concurrency": arg("并发度", type="integer", minimum=1, maximum=5, default=1),
        }
    ),
    scopes=["quant.read", "task.run"],
    annotations={"readOnlyHint": False, "openWorldHint": False},
    task_type=True,
)
async def qm_run_inference(ctx, args):
    run_mode = str(args.get("mode") or "batch").lower()
    model_id = await _resolve_model_id(ctx, args.get("model_id"))
    if run_mode == "single":
        if not args.get("inference_date"):
            raise McpError("INVALID_ARGUMENT", "mode=single 需要 inference_date")
        body = {
            "model_id": model_id,
            "inference_date": args.get("inference_date"),
            "pool_id": args.get("pool_id"),
        }
        body = {key: value for key, value in body.items() if value not in (None, "")}
        data = await ctx.fetch(
            "inference.run",
            "api",
            "/api/v1/models/inference/run",
            method="POST",
            json_body=body,
            timeout_ms=config.inference_sync_timeout_ms,
        )
        return {
            "mode": "single",
            "status": "succeeded",
            "result": data,
        }

    batch_mode = str(args.get("batch_mode") or "lookback").lower()
    if batch_mode not in BATCH_MODES:
        raise McpError(
            "INVALID_ARGUMENT", f"batch_mode 只支持 {'/'.join(sorted(BATCH_MODES))}"
        )

    anchor_date = str(args.get("anchor_date") or "").strip()
    if batch_mode == "range":
        if not (args.get("start_date") and args.get("end_date")):
            raise McpError(
                "INVALID_ARGUMENT", "batch_mode=range 需要 start_date 与 end_date"
            )
    elif not anchor_date:
        # The upstream rejects lookback without an anchor date (400). Defaulting
        # to today turns the most common call into a working one instead of a
        # guaranteed failure.
        anchor_date = datetime.now(BUSINESS_TZ).date().isoformat()
        ctx.note(f"未提供 anchor_date，已使用今天 {anchor_date} 作为锚定日")

    body = {
        "model_id": model_id,
        "mode": batch_mode,
        "anchor_date": anchor_date,
        "start_date": args.get("start_date"),
        "end_date": args.get("end_date"),
        "window_days": args.get("window_days"),
        "top_k": to_int(args.get("top_k"), 20, minimum=1, maximum=500),
        "side": args.get("side") or "both",
        "reuse_existing": to_bool(args.get("reuse_existing"), True),
        "concurrency": to_int(args.get("concurrency"), 1, minimum=1, maximum=5),
    }
    body = {key: value for key, value in body.items() if value not in (None, "")}

    ensure_capacity(ctx)
    data = await ctx.fetch(
        "inference.batch.submit",
        "api",
        "/api/v1/models/inference/batch",
        method="POST",
        json_body=body,
        timeout_ms=config.submit_timeout_ms,
    )
    batch_id = first_str(data, "batch_id", "batchId")
    if not batch_id:
        raise McpError("UPSTREAM_ERROR", "批量推理提交成功但未返回 batch_id")
    return submitted(
        ctx,
        kind="inference_batch",
        upstream_id=batch_id,
        tool="qm_run_inference",
        data=data if isinstance(data, dict) else {},
    )


@register_tool(
    name="qm_inference_signals",
    description=(
        "读取模型推理结果：最新批次、批次历史或单个批次详情。"
        "返回的是预测分数，不是买卖信号；data_trade_date 与 prediction_trade_date 不可混用。"
    ),
    input_schema=build_input_schema(
        {
            "model_id": arg("模型 ID", description="省略时使用默认模型"),
            "run_id": arg("推理批次 ID", description="指定时返回该批次明细"),
            "symbol": arg("标的代码", description="指定时返回该标的历史分数"),
            "days": arg("回溯天数", type="integer", minimum=7, maximum=7300, default=180),
            "page": arg("页码", type="integer", minimum=1, default=1),
            "page_size": arg("每页条数", type="integer", minimum=1, maximum=200, default=20),
        }
    ),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_inference_signals(ctx, args):
    run_id = str(args.get("run_id") or "").strip()
    if run_id:
        return await ctx.fetch(
            "inference.run.detail",
            "api",
            f"/api/v1/models/inference/runs/{run_id}",
        )
    if args.get("symbol"):
        try:
            symbol = normalize_symbol_arg(args["symbol"])
        except ValueError as exc:
            raise McpError("INVALID_ARGUMENT", str(exc)) from exc
        return await ctx.fetch(
            "inference.stock.history",
            "api",
            f"/api/v1/models/inference/stock/{symbol}/history",
            params={
                "days": to_int(args.get("days"), 180, minimum=7, maximum=7300),
            },
        )
    if args.get("model_id") or args.get("page") or args.get("page_size"):
        return await ctx.fetch(
            "inference.runs",
            "api",
            "/api/v1/models/inference/runs",
            params={
                "model_id": args.get("model_id"),
                "page": to_int(args.get("page"), 1, minimum=1, maximum=100000),
                "page_size": to_int(args.get("page_size"), 20, minimum=1, maximum=200),
            },
        )
    return await ctx.fetch(
        "inference.latest",
        "api",
        "/api/v1/models/inference/latest",
        params={"model_id": args.get("model_id")},
    )
