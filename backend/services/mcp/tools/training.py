"""Model training tools."""

from ..config import config
from ..errors import McpError
from ..registry import arg, build_input_schema, register_tool
from ..shaper import to_bool
from ._helpers import ensure_capacity, first_str, submitted, to_int

_TRAIN_FIELDS = (
    "model_type",
    "features",
    "train_start",
    "train_end",
    "valid_start",
    "valid_end",
    "test_start",
    "test_end",
    "target_horizon_days",
    "target_mode",
    "display_name",
    "node_id",
    "ensemble",
    "num_boost_round",
    "early_stopping_rounds",
    "lgb_params",
    "xgb_params",
    "wfa",
    "optuna",
    "factor_filter",
    "factor_source",
    "pool_id",
    "market",
    "context",
)


@register_tool(
    name="qm_training_context",
    description=(
        "训练前只读获取当前因子目录、训练数据源与 Qlib 数据区间。"
        "先看这里再决定 features、日期和模型类型，不要凭空猜因子名。"
    ),
    input_schema=build_input_schema({}),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_training_context(ctx, args):
    data = await ctx.gather(
        [
            (
                "feature_catalog",
                ctx.fetch(
                    "feature_catalog",
                    "api",
                    "/api/v1/models/feature-catalog",
                    critical=True,
                ),
            ),
            (
                "training_sources",
                ctx.fetch(
                    "training_sources",
                    "api",
                    "/api/v1/models/training-sources",
                    critical=False,
                    default=None,
                ),
            ),
            (
                "data_range",
                ctx.fetch(
                    "data_range",
                    "api",
                    "/api/v1/models/qlib-data-range",
                    critical=False,
                    default=None,
                ),
            ),
        ]
    )
    return data


@register_tool(
    name="qm_train_model",
    description=(
        "提交模型训练任务，异步执行，立即返回 task_id。"
        "提交前先用 qm_training_context 确认可用因子和数据区间；"
        "features 不传时由服务端使用默认因子集。训练任务可用 qm_task_cancel 取消。"
    ),
    input_schema=build_input_schema(
        {
            "payload": arg(
                "完整训练请求体",
                type="object",
                description="与前端训练页一致；也可用顶层字段覆盖。",
            ),
            "model_type": arg("模型类型", description="如 lightgbm / xgboost / gru"),
            "features": arg("因子列表", type="array", items={"type": "string"}),
            "train_start": arg("训练开始日期", description="YYYY-MM-DD"),
            "train_end": arg("训练结束日期", description="YYYY-MM-DD"),
            "valid_start": arg("验证开始日期", description="YYYY-MM-DD"),
            "valid_end": arg("验证结束日期", description="YYYY-MM-DD"),
            "test_start": arg("测试开始日期", description="YYYY-MM-DD"),
            "test_end": arg("测试结束日期", description="YYYY-MM-DD"),
            "target_horizon_days": arg("预测周期", type="integer", minimum=1, maximum=30, default=1),
            "target_mode": arg("标签模式", enum=["return", "classification"], default="return"),
            "display_name": arg("模型显示名"),
            "node_id": arg("训练节点", default="local"),
            "market": arg("市场", default="CN"),
        }
    ),
    scopes=["quant.read", "task.run"],
    annotations={"readOnlyHint": False, "openWorldHint": False},
    task_type=True,
)
async def qm_train_model(ctx, args):
    body = dict(args.get("payload") or {}) if isinstance(args.get("payload"), dict) else {}
    for key in _TRAIN_FIELDS:
        value = args.get(key)
        if value not in (None, "", []):
            body[key] = value
    market = str(args.get("market") or "").strip()
    if market:
        # The training service resolves the market from payload.context.market
        # (falling back to the benchmark), so a top-level market alone is silently
        # ignored; mirror it into context so the argument actually takes effect.
        context = body.get("context")
        context = dict(context) if isinstance(context, dict) else {}
        context["market"] = market
        body["context"] = context
    if not body:
        raise McpError("INVALID_ARGUMENT", "至少提供 payload 或一个训练参数")
    ensure_capacity(ctx)
    data = await ctx.fetch(
        "training.submit",
        "api",
        "/api/v1/models/run-training",
        method="POST",
        json_body=body,
        timeout_ms=config.submit_timeout_ms,
        raw=True,
    )
    run_id = first_str(data, "runId", "run_id")
    if not run_id:
        raise McpError("UPSTREAM_ERROR", "训练提交成功但未返回 runId")
    return submitted(
        ctx,
        kind="model_training",
        upstream_id=run_id,
        tool="qm_train_model",
        data=data if isinstance(data, dict) else {},
    )


@register_tool(
    name="qm_model_registry",
    description=(
        "查询当前用户的模型库：模型列表、单个模型详情、可选质量指标。"
        "带 model_id 时上游会按当前用户过滤，不会返回别人的模型。"
    ),
    input_schema=build_input_schema(
        {
            "model_id": arg("模型 ID", description="省略时返回模型列表"),
            "include_archived": arg("包含已归档", type="boolean", default=False),
            "market": arg("市场过滤", default="CN"),
            "quality_window": arg("质量窗口（天）", type="integer", minimum=5, maximum=500, default=60),
            "include_quality": arg("附带质量指标", type="boolean", default=True),
        }
    ),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_model_registry(ctx, args):
    model_id = str(args.get("model_id") or "").strip()
    if not model_id:
        data = await ctx.fetch(
            "models.list",
            "api",
            "/api/v1/models",
            params={
                "include_archived": to_bool(args.get("include_archived"), False),
                "market": args.get("market") or "CN",
            },
        )
        return {"models": data}

    model = await ctx.fetch(
        "model.detail",
        "api",
        f"/api/v1/models/{model_id}",
    )
    payload = {"model": model}
    if to_bool(args.get("include_quality"), True):
        window = to_int(args.get("quality_window"), 60, minimum=5, maximum=500)
        payload["quality"] = await ctx.fetch(
            "model.quality",
            "api",
            f"/api/v1/models/{model_id}/quality",
            params={"window": window},
            critical=False,
            default=None,
        )
    return payload
