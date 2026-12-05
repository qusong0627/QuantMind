"""Model training tools."""

from typing import Any

from ..config import config
from ..errors import McpError
from ..registry import TOOL_META_KEY, arg, build_input_schema, register_tool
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


_CATALOG_MATCH_FIELDS = ("key", "feature_name", "explanation", "source_column")


def _flatten_catalog(catalog: dict) -> list[dict[str, Any]]:
    """Flatten nested training catalog categories into feature rows.

    Accepts both shapes the upstream may return: the QuantDB published catalog
    and the legacy DB/file catalog. Category id/name are backfilled onto each
    row so a flat page can be regrouped without losing context.
    """
    rows: list[dict[str, Any]] = []
    for category in catalog.get("categories") or []:
        if not isinstance(category, dict):
            continue
        category_id = str(category.get("id") or "")
        category_name = str(category.get("name") or "")
        for feature in category.get("features") or []:
            if not isinstance(feature, dict):
                continue
            row = dict(feature)
            row["category_id"] = row.get("category_id") or category_id
            row["category_name"] = row.get("category_name") or category_name
            rows.append(row)
    return rows


def _matches_filters(
    row: dict[str, Any], category: str | None, keyword: str | None
) -> bool:
    if category:
        names = {
            str(row.get("category_id") or "").lower(),
            str(row.get("category_name") or "").lower(),
        }
        if category.lower() not in names:
            return False
    if keyword:
        haystack = " ".join(
            str(row.get(field) or "") for field in _CATALOG_MATCH_FIELDS
        ).lower()
        if keyword.lower() not in haystack:
            return False
    return True


def _paginate_catalog(
    catalog: dict,
    *,
    category: str | None,
    keyword: str | None,
    limit: int,
    offset: int,
) -> tuple[dict, bool]:
    """Filter + slice the catalog while keeping its nested shape.

    The training page consumes the whole catalog at once, which can be hundreds
    of features with explanations. MCP clients only need a bounded slice, so the
    page is rebuilt per category and the caller is told when rows were dropped.
    """
    rows = [
        row
        for row in _flatten_catalog(catalog)
        if _matches_filters(row, category, keyword)
    ]
    total = len(rows)
    page = rows[offset : offset + limit]

    groups: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(page):
        group_id = str(row.get("category_id") or "other")
        group = groups.setdefault(
            group_id,
            {
                "id": group_id,
                "name": str(row.get("category_name") or group_id),
                "order": index,
                "features": [],
            },
        )
        group["features"].append(row)
    for group in groups.values():
        group["feature_count"] = len(group["features"])

    page_catalog = dict(catalog)
    page_catalog["categories"] = list(groups.values())
    page_catalog["feature_count"] = total
    page_catalog["total"] = total
    page_catalog["returned"] = len(page)
    page_catalog["offset"] = offset
    page_catalog["limit"] = limit
    return page_catalog, total > offset + len(page)


@register_tool(
    name="qm_training_context",
    description=(
        "训练前只读获取当前因子目录、训练数据源与 Qlib 数据区间。"
        "先看这里再决定 features、日期和模型类型，不要凭空猜因子名。"
        "因子目录默认只返回前 50 条；用 category / keyword / offset 翻页，"
        "meta.truncated=true 表示还有更多（也可用 qm_factor_dictionary 精确检索）。"
    ),
    input_schema=build_input_schema(
        {
            "market": arg("市场", default="CN"),
            "category": arg("分类过滤", description="分类 ID 或中文名，精确匹配"),
            "keyword": arg("关键词", description="匹配因子 key / 中文名 / 释义"),
            "limit": arg(
                "返回条数", type="integer", minimum=1, maximum=200, default=50
            ),
            "offset": arg("跳过条数（翻页）", type="integer", minimum=0, default=0),
        }
    ),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_training_context(ctx, args):
    market = str(args.get("market") or "CN").strip() or "CN"
    category = str(args.get("category") or "").strip() or None
    keyword = str(args.get("keyword") or "").strip() or None
    limit = to_int(args.get("limit"), 50, minimum=1, maximum=200)
    offset = to_int(args.get("offset"), 0, minimum=0, maximum=100000)

    data = await ctx.gather(
        [
            (
                "feature_catalog",
                ctx.fetch(
                    "feature_catalog",
                    "api",
                    "/api/v1/models/feature-catalog",
                    params={"market": market},
                    critical=True,
                ),
            ),
            (
                "training_sources",
                ctx.fetch(
                    "training_sources",
                    "api",
                    "/api/v1/models/training-sources",
                    params={"market": market},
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
    catalog = data.get("feature_catalog")
    if isinstance(catalog, dict):
        page, truncated = _paginate_catalog(
            catalog, category=category, keyword=keyword, limit=limit, offset=offset
        )
        data["feature_catalog"] = page
        if page.get("catalog_status") == "unpublished":
            ctx.note(f"市场 {market} 尚未发布训练因子目录。")
        elif truncated:
            total = int(page.get("total") or 0)
            data[TOOL_META_KEY] = {"truncated": True}
            ctx.note(
                f"因子目录仅返回第 {offset + 1}-{offset + page['returned']} 条（共 {total} 条），"
                "用 offset 翻页或加 category / keyword 缩小范围。"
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


_ATTRIBUTION_HINT = (
    "mean_abs_shap 越大对预测影响越强；positive_ratio 接近 1 或 0 表示方向稳定，"
    "接近 0.5 表示方向不稳定。优先保留高贡献且方向稳定的因子，"
    "对低贡献或方向漂移的因子考虑剔除/替换后重新训练。"
)


@register_tool(
    name="qm_model_attribution",
    description=(
        "读取训练完成后的 SHAP 因子归因（归因分析）：哪些因子主导预测、方向是否稳定、"
        "模型指标与训练因子规模。先用 qm_model_registry 拿 model_id，"
        "训练结束后用它判断调整 features 还是超参，再重新提交训练。"
    ),
    input_schema=build_input_schema(
        {
            "model_id": arg("模型 ID"),
            "top_n": arg(
                "返回前 N 个因子", type="integer", minimum=1, maximum=200, default=30
            ),
            "include_dictionary": arg(
                "附带因子中文名与释义", type="boolean", default=True
            ),
        },
        required=["model_id"],
    ),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_model_attribution(ctx, args):
    model_id = str(args.get("model_id") or "").strip()
    if not model_id:
        raise McpError("INVALID_ARGUMENT", "model_id 必填")
    top_n = to_int(args.get("top_n"), 30, minimum=1, maximum=200)
    include_dictionary = to_bool(args.get("include_dictionary"), True)

    data = await ctx.gather(
        [
            (
                "model",
                ctx.fetch("model.detail", "api", f"/api/v1/models/{model_id}"),
            ),
            (
                "shap",
                ctx.fetch(
                    "model.shap",
                    "api",
                    f"/api/v1/models/{model_id}/shap-summary",
                    params={"include_dictionary": include_dictionary},
                    heavy=True,
                    critical=False,
                    default=None,
                ),
            ),
        ]
    )

    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    metadata = model.get("metadata_json") if isinstance(model.get("metadata_json"), dict) else {}
    metrics = model.get("metrics_json") if isinstance(model.get("metrics_json"), dict) else {}
    features = metadata.get("features") if isinstance(metadata.get("features"), list) else []

    shap = data.get("shap") if isinstance(data.get("shap"), dict) else {}
    raw_items = shap.get("items") if isinstance(shap.get("items"), list) else []
    items = raw_items[:top_n]
    status = str(shap.get("status") or "missing").lower()
    if not shap:
        ctx.note("未能读取 SHAP 归因接口，只返回模型信息。")
    elif status != "completed":
        ctx.note(
            f"SHAP 归因不可用（status={status}）："
            f"{shap.get('error') or '训练时未产出 shap_summary.csv'}"
        )

    if len(raw_items) > len(items):
        ctx.note(
            f"仅返回贡献度前 {len(items)} 个因子（共 {len(raw_items)} 个），"
            "需要更多时增大 top_n。"
        )

    payload = {
        "model_id": model_id,
        "model": {
            "status": model.get("status"),
            "is_default": bool(model.get("is_default")),
            "market": metadata.get("market"),
            "model_type": metadata.get("model_type"),
            "display_name": metadata.get("display_name"),
            "feature_count": len(features) or metadata.get("feature_count"),
            "target_horizon_days": metadata.get("target_horizon_days"),
            "created_at": model.get("created_at"),
            "activated_at": model.get("activated_at"),
            "metrics": metrics,
        },
        "shap": {
            "status": status,
            "split": shap.get("split"),
            "rows_requested": shap.get("rows_requested"),
            "rows_used": shap.get("rows_used"),
            "file_exists": shap.get("file_exists"),
            "error": shap.get("error"),
            "total": len(raw_items),
            "items": items,
        },
        "hint": _ATTRIBUTION_HINT,
    }
    if len(raw_items) > len(items):
        payload[TOOL_META_KEY] = {"truncated": True}
    return payload
