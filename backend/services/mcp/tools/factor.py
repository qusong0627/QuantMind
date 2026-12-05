"""Factor mining and durable factor-job tools."""

from ..config import config
from ..errors import McpError
from ..registry import TOOL_META_KEY, arg, build_input_schema, register_tool
from ..shaper import to_bool
from ._helpers import ensure_capacity, first_str, submitted, to_int


def _query(args, keys: tuple[str, ...]) -> dict:
    return {key: args.get(key) for key in keys if args.get(key) not in (None, "", [])}


@register_tool(
    name="qm_run_factor_mining",
    description=(
        "启动 AI 因子挖掘（自主演化）。异步执行，立即返回 task_id，不等待完成。"
        "loop_n 被限制为 1–3，默认 1；每轮都会消耗 LLM token，提交前必须取得用户明确同意。"
        "任务完成后用 qm_factor_library 查看已落库因子。"
    ),
    input_schema=build_input_schema(
        {
            "market": arg("市场", default="a_share"),
            "universe": arg("股票池", default="csi300"),
            "loop_n": arg("演化轮数", type="integer", minimum=1, maximum=3, default=1),
            "direction": arg("挖掘方向", description="留空表示自动"),
            "directions": arg("候选方向列表", type="array", items={"type": "string"}),
            "direction_mode": arg("方向选择", enum=["selected", "random"], default="selected"),
            "data_source": arg("数据源", description="qlib_bin / parquet / pg；留空使用默认"),
        }
    ),
    scopes=["quant.read", "task.run"],
    annotations={"readOnlyHint": False, "openWorldHint": False},
    task_type=True,
)
async def qm_run_factor_mining(ctx, args):
    ensure_capacity(ctx)
    params = {
        "market": args.get("market") or "a_share",
        "universe": args.get("universe") or "csi300",
        "loop_n": to_int(args.get("loop_n"), 1, minimum=1, maximum=3),
        "direction": args.get("direction") or "",
        "directions": args.get("directions") or [],
        "direction_mode": args.get("direction_mode") or "selected",
        "data_source": args.get("data_source") or "",
    }
    data = await ctx.fetch(
        "factor.mining.submit",
        "engine",
        "/api/v1/alpha-agent/evolve",
        method="POST",
        params=params,
        timeout_ms=config.submit_timeout_ms,
        raw=False,
    )
    task_id_value = first_str(data, "task_id", "taskId", "id")
    if not task_id_value:
        raise McpError("UPSTREAM_ERROR", "因子挖掘提交成功但未返回 task_id")
    return submitted(
        ctx,
        kind="alpha_factor_mining",
        upstream_id=task_id_value,
        tool="qm_run_factor_mining",
        data=data if isinstance(data, dict) else {},
    )


@register_tool(
    name="qm_factor_library",
    description=(
        "查询当前用户的因子库：因子列表、单个因子详情、因子类别与股票池。"
        "ic/icir/sharpe 为 null 表示尚未回测或未产出，不等于 0。"
    ),
    input_schema=build_input_schema(
        {
            "factor_id": arg("因子 ID", description="指定时返回单个因子"),
            "market": arg("市场过滤"),
            "universe": arg("股票池过滤"),
            "status": arg("状态过滤", description="如 pending / backtesting / completed / failed"),
            "limit": arg("返回条数", type="integer", minimum=1, maximum=200, default=50),
            "include": arg(
                "附加内容",
                type="array",
                items={"type": "string", "enum": ["categories", "universes"]},
            ),
        }
    ),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_factor_library(ctx, args):
    factor_id = str(args.get("factor_id") or "").strip()
    if factor_id:
        return await ctx.fetch(
            "factor.detail",
            "engine",
            f"/api/v1/alpha-agent/factors/{factor_id}",
        )

    include = args.get("include") or []
    if isinstance(include, str):
        include = [part.strip() for part in include.split(",") if part.strip()]
    unknown = [item for item in include if item not in ("categories", "universes")]
    if unknown:
        ctx.note(f"忽略不支持的 include 值: {', '.join(map(str, unknown))}")
    calls = [
        (
            "factors",
            ctx.fetch(
                "factor.list",
                "engine",
                "/api/v1/alpha-agent/factors",
                params={
                    "market": args.get("market"),
                    "universe": args.get("universe"),
                    "status": args.get("status"),
                    "limit": to_int(args.get("limit"), 50, minimum=1, maximum=200),
                },
            ),
        )
    ]
    if "categories" in include:
        calls.append(
            (
                "categories",
                ctx.fetch(
                    "factor.categories",
                    "engine",
                    "/api/v1/alpha-agent/factor-categories",
                    critical=False,
                    default=None,
                ),
            )
        )
    if "universes" in include:
        calls.append(
            (
                "universes",
                ctx.fetch(
                    "factor.universes",
                    "engine",
                    "/api/v1/alpha-agent/universes",
                    critical=False,
                    default=None,
                ),
            )
        )
    return await ctx.gather(calls)


def _dictionary_params(args: dict) -> dict:
    params: dict = {
        "market": args.get("market") or "CN",
        "limit": to_int(args.get("limit"), 50, minimum=1, maximum=200),
        "offset": to_int(args.get("offset"), 0, minimum=0, maximum=100000),
        "include_categories": to_bool(args.get("include_categories"), True),
    }
    for key in ("source_dataset", "category", "keyword"):
        value = str(args.get(key) or "").strip()
        if value:
            params[key] = value
    return params


async def _dictionary_categories(ctx, market: str, note: str = "") -> dict:
    """L1 类别视图（alpha-agent 本地 feature catalog 口径）。

    只在训练目录未发布时兜底：它没有释义和公式，每类仅 5 个样本因子名，
    必须让调用方知道这是降级结果，不能当成完整字典。
    """
    data = await ctx.fetch(
        "factor.categories",
        "engine",
        "/api/v1/alpha-agent/factor-categories",
        critical=False,
        default=None,
    )
    if isinstance(data, dict):
        categories = data.get("categories") or []
    elif isinstance(data, list):
        categories = data
    else:
        categories = []
    if note:
        ctx.note(note)
    return {
        "catalog_status": "categories_only",
        "market": market,
        "source": "alpha_factor_categories",
        "categories": categories,
        "factors": [],
        "note": note or None,
    }


@register_tool(
    name="qm_factor_dictionary",
    description=(
        "查询平台因子字典：可用因子的 key、中文名、分类、释义、公式与方向。"
        "训练前先查字典再填 features，不要凭记忆猜字段名。"
        "默认读已发布训练因子目录；该市场尚未发布目录时自动回退到 L1 因子类别"
        "（只有分类与每类 5 个样本因子名，无释义）。"
    ),
    input_schema=build_input_schema(
        {
            "market": arg("市场", default="CN"),
            "mode": arg(
                "数据源",
                enum=["auto", "catalog", "categories"],
                default="auto",
                description="auto=已发布目录优先、未发布回退类别；catalog=只读已发布目录；categories=只读 L1 类别",
            ),
            "source_dataset": arg(
                "因子源",
                description="如 l1_factors / l1_l2_factors / factor_dictionary；留空用市场默认",
            ),
            "category": arg("分类过滤", description="分类 ID 或中文名，精确匹配"),
            "keyword": arg("关键词", description="匹配因子 key / 中文名 / 源列名"),
            "limit": arg(
                "返回条数", type="integer", minimum=1, maximum=200, default=50
            ),
            "offset": arg("跳过条数（翻页）", type="integer", minimum=0, default=0),
            "include_categories": arg("附带分类汇总", type="boolean", default=True),
        }
    ),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_factor_dictionary(ctx, args):
    market = str(args.get("market") or "CN").strip() or "CN"
    mode = str(args.get("mode") or "auto").strip().lower()
    if mode not in {"auto", "catalog", "categories"}:
        raise McpError("INVALID_ARGUMENT", f"未知字典模式: {mode}")
    if mode == "categories":
        return await _dictionary_categories(ctx, market)

    data = await ctx.fetch(
        "factor.dictionary",
        "api",
        "/api/v1/models/factor-dictionary",
        params=_dictionary_params(args),
        heavy=True,
    )
    if not isinstance(data, dict):
        return {"market": market, "factors": [], "categories": [], "result": data}

    if mode == "auto" and data.get("catalog_status") == "unpublished":
        return await _dictionary_categories(
            ctx,
            market,
            note=(
                "该市场/因子源尚未发布训练因子目录，已回退到 L1 因子类别"
                "（仅分类与样本因子名，无释义和公式）。"
            ),
        )

    total = int(data.get("total") or 0)
    returned = int(data.get("returned") or 0)
    offset = int(data.get("offset") or 0)
    if total > offset + returned:
        data[TOOL_META_KEY] = {"truncated": True}
        ctx.note(
            f"仅返回第 {offset + 1}-{offset + returned} 个因子（共 {total} 个），用 offset 翻页。"
        )
    return data


@register_tool(
    name="qm_factor_job_submit",
    description=(
        "提交持久化因子作业：backtest（回测）、validate（样本外验证）、"
        "materialize（物化）、batch（批量回测）。异步执行，返回 task_id/job_id。"
    ),
    input_schema=build_input_schema(
        {
            "kind": arg(
                "作业类型",
                enum=["backtest", "validate", "materialize", "batch"],
                default="backtest",
            ),
            "factor_id": arg("单个因子 ID"),
            "factor_ids": arg("批量因子 ID", type="array", items={"type": "string"}),
            "universe": arg("股票池", default="csi300"),
            "start_date": arg("开始日期", description="YYYY-MM-DD"),
            "end_date": arg("结束日期", description="YYYY-MM-DD"),
            "data_source": arg("数据源", enum=["qlib_bin"], default="qlib_bin"),
        }
    ),
    scopes=["quant.read", "task.run"],
    annotations={"readOnlyHint": False, "openWorldHint": False},
    task_type=True,
)
async def qm_factor_job_submit(ctx, args):
    kind = str(args.get("kind") or "backtest").lower()
    if kind not in {"backtest", "validate", "materialize", "batch"}:
        raise McpError("INVALID_ARGUMENT", f"未知作业类型: {kind}")
    payload = {
        "kind": "validate" if kind == "validate" else "backtest",
        "universe": args.get("universe") or "csi300",
        "start_date": args.get("start_date"),
        "end_date": args.get("end_date"),
        "data_source": args.get("data_source") or "qlib_bin",
    }
    if kind == "batch":
        factor_ids = args.get("factor_ids") or []
        if isinstance(factor_ids, str):
            factor_ids = [part.strip() for part in factor_ids.split(",") if part.strip()]
        if len(factor_ids) < 2:
            raise McpError("INVALID_ARGUMENT", "batch 模式需要至少 2 个 factor_ids")
        payload["factor_ids"] = factor_ids
        path = "/api/v1/alpha-agent/factor-jobs/batch"
    elif kind == "materialize":
        if not args.get("factor_id"):
            raise McpError("INVALID_ARGUMENT", "materialize 需要 factor_id")
        # FactorMaterializeRequest forbids extra fields and has no data_source;
        # sending it fails the whole request with 422.
        payload.pop("kind", None)
        payload.pop("data_source", None)
        payload["factor_id"] = args["factor_id"]
        path = "/api/v1/alpha-agent/factor-jobs/materialize"
    else:
        if not args.get("factor_id"):
            raise McpError("INVALID_ARGUMENT", f"{kind} 需要 factor_id")
        payload["factor_id"] = args["factor_id"]
        path = "/api/v1/alpha-agent/factor-jobs"

    ensure_capacity(ctx)
    data = await ctx.fetch(
        "factor.job.submit",
        "engine",
        path,
        method="POST",
        json_body=payload,
        timeout_ms=config.submit_timeout_ms,
        raw=False,
    )
    job_id = first_str(data, "job_id", "jobId", "id")
    if not job_id:
        raise McpError("UPSTREAM_ERROR", "因子作业提交成功但未返回 job_id")
    return submitted(
        ctx,
        kind="factor_job",
        upstream_id=job_id,
        tool="qm_factor_job_submit",
        data=data if isinstance(data, dict) else {},
    )


@register_tool(
    name="qm_factor_job_get",
    description="查询单个因子作业的状态与产物引用；是 qm_factor_job_submit 的标准轮询工具。",
    input_schema=build_input_schema(
        {"job_id": arg("因子作业 ID")}, required=["job_id"]
    ),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_factor_job_get(ctx, args):
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        raise McpError("INVALID_ARGUMENT", "job_id 必填")
    return await ctx.fetch(
        "factor.job.get",
        "engine",
        f"/api/v1/alpha-agent/factor-jobs/{job_id}",
    )


@register_tool(
    name="qm_factor_job_cancel",
    description="取消排队中或运行中的因子作业；终态作业返回现状，不报假成功。",
    input_schema=build_input_schema(
        {"job_id": arg("因子作业 ID")}, required=["job_id"]
    ),
    scopes=["quant.read", "task.run"],
    annotations={"readOnlyHint": False, "openWorldHint": False},
)
async def qm_factor_job_cancel(ctx, args):
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        raise McpError("INVALID_ARGUMENT", "job_id 必填")
    return await ctx.fetch(
        "factor.job.cancel",
        "engine",
        f"/api/v1/alpha-agent/factor-jobs/{job_id}/cancel",
        method="POST",
    )
