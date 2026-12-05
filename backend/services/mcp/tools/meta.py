"""Meta tools: qm_guide and qm_whoami."""

from ..registry import arg, build_input_schema, registry, register_tool

CONVENTIONS = {
    "symbol": {
        "canonical": "后缀式 600519.SH（.SH 沪 / .SZ 深 / .BJ 北）",
        "accepted_inputs": ["600519.SH", "SH600519", "600519"],
        "rule": "入参三种写法都接受，出参一律后缀式；不要按工具猜格式或自行切片。",
    },
    "async": {
        "submit": "任务型工具提交后立即返回 task_id，不等待完成。",
        "poll": "用 qm_task_status 轮询；按 meta.poll_after_ms 控制节奏。",
        "cancel": "cancelled=true 只表示上游已受理取消请求，不等于已停止；必须继续用 qm_task_status 轮询到 cancelled 终态。",
        "idempotency": "重试请复用同一个 idempotency_key；结果未确认时会返回 CONFLICT，先用 qm_task_list 核对是否已创建。",
    },
    "scope": "查询类工具需要 quant.read；提交、轮询与取消需要 quant.read + task.run。tools/list 只返回当前 Key 可见的工具。",
    "envelope": "所有工具返回 {ok, data, meta}；meta.degraded=true 表示部分数据源缺失，meta.truncated=true 表示出参已采样截断。",
}

TOPICS = {
    "training": {
        "label": "模型训练",
        "tools": [
            "qm_training_context",
            "qm_factor_dictionary",
            "qm_train_model",
            "qm_model_registry",
            "qm_model_attribution",
            "qm_task_status",
            "qm_task_cancel",
        ],
        "steps": [
            "qm_training_context 读取可用因子、训练源与数据区间（默认前 50 个因子，用 category/keyword/offset 翻页）。",
            "需要逐个因子核对中文名/释义/公式时用 qm_factor_dictionary 检索。",
            "确定 model_type、features、train/valid/test 日期和超参。",
            "qm_train_model 提交，保存返回的 task_id。",
            "qm_task_status 轮询；succeeded 后读取 result 指标。",
            "用 qm_model_attribution 看 SHAP 归因，据此调整 features 或超参后重新训练。",
        ],
        "notes": [
            "features 不传时由服务端使用默认因子集；建议先用 training_context 查目录。",
            "valid_start/valid_end 或 test_start/test_end 应成对提供。",
            "训练任务支持取消；取消前先确认当前状态。",
            "归因不可用时 shap.status 会给出 missing/disabled/failed，不要编造贡献度。",
        ],
    },
    "inference": {
        "label": "模型推理",
        "tools": [
            "qm_run_inference",
            "qm_inference_signals",
            "qm_model_registry",
            "qm_task_status",
        ],
        "steps": [
            "qm_model_registry 确认 model_id；未指定时使用默认模型。",
            "批量推理用 qm_run_inference（默认 mode=batch），保存 task_id。",
            "qm_task_status 轮询 batch_id；完成后用 qm_inference_signals 读取分数。",
        ],
        "notes": [
            "分数是模型预测值，不是买卖信号，不含方向或委托语义。",
            "单次推理是同步执行，耗时可能较长；大范围请使用 batch。",
        ],
    },
    "factor": {
        "label": "因子挖掘",
        "tools": [
            "qm_run_factor_mining",
            "qm_factor_library",
            "qm_factor_dictionary",
            "qm_factor_job_submit",
            "qm_factor_job_get",
            "qm_factor_job_cancel",
            "qm_task_status",
        ],
        "steps": [
            "先确认 universe、方向和 loop_n，并向用户说明 LLM token 费用。",
            "qm_factor_dictionary 查可用因子、分类与释义；挖掘结果也按字典核对口径。",
            "qm_run_factor_mining 提交，保存 task_id。",
            "qm_task_status 轮询；完成后用 qm_factor_library 查看已落库因子。",
            "对单个因子做回测/验证时用 qm_factor_job_submit。",
        ],
        "notes": [
            "MCP 将 loop_n 限制在 1–3，默认 1；上游全站共用队列。",
            "因子挖掘可能消耗 LLM token；提交前必须取得用户明确同意。",
            "qm_factor_dictionary 默认读已发布训练目录；未发布时回退到 L1 类别（仅分类与样本因子名）。",
        ],
    },
    "backtest": {
        "label": "策略回测",
        "tools": [
            "qm_run_backtest",
            "qm_backtest_report",
            "qm_backtest_history",
            "qm_task_status",
            "qm_task_cancel",
        ],
        "steps": [
            "准备策略参数、模型或策略源码之一；不要传空参数。",
            "qm_run_backtest 提交（固定 async_mode=true），保存 task_id。",
            "qm_task_status 轮询；完成后用 qm_backtest_report 查看报告。",
        ],
        "notes": [
            "必须至少给出 strategy_type / strategy_params / model_id / strategy_id / strategy_content 之一。",
            "标准前视口径是 signal_lag_days=1、deal_price=open。",
            "收益率为小数口径（0.153 表示 15.3%）。",
        ],
    },
}


def _overview() -> dict:
    return {
        "service": "quantmind-mcp",
        "phase": 1,
        "topics": [
            {"topic": key, "label": value["label"], "tools": value["tools"]}
            for key, value in TOPICS.items()
        ],
        "conventions": CONVENTIONS,
        "hint": "先调用 qm_whoami 确认 scope，再按 topic 下钻；任务型工具提交后轮询 qm_task_status。",
    }


def _topic(topic: str) -> dict:
    if topic == "overview":
        return _overview()
    value = TOPICS.get(topic)
    if value is None:
        return {**_overview(), "error": f"未知 topic: {topic}"}
    return {"topic": topic, **value, "conventions": CONVENTIONS}


@register_tool(
    name="qm_guide",
    description="MCP 第一阶段向导：模型训练、推理、因子挖掘、策略回测的步骤、工具与口径。",
    input_schema=build_input_schema(
        {
            "topic": arg(
                "主题",
                enum=["overview", "training", "inference", "factor", "backtest"],
                default="overview",
            )
        }
    ),
    scopes=[],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_guide(ctx, args):
    return _topic(str(args.get("topic") or "overview"))


@register_tool(
    name="qm_whoami",
    description="返回当前身份、租户、授权 scope 与 Key 过期时间。收到 SCOPE_DENIED 时先用本工具自查。",
    input_schema=build_input_schema({}),
    scopes=[],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_whoami(ctx, args):
    return {
        "user_id": ctx.identity.user_id,
        "tenant_id": ctx.identity.tenant_id,
        "access_key": ctx.identity.access_key,
        "scopes": list(ctx.identity.scopes),
        "key_expires_at": ctx.identity.expires_at,
        "tools_visible": len(registry.visible(ctx.identity.scopes)),
    }
