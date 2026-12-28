"""Strategy backtest tools."""

from typing import Any

from ..config import config
from ..errors import McpError
from ..registry import TOOL_META_KEY, arg, build_input_schema, register_tool
from ..shaper import sample_points, to_bool
from ._helpers import ensure_capacity, first_str, submitted, to_int

_BACKTEST_FIELDS = (
    "engine",
    "quantdb_topk",
    "expected_data_digest",
    "strategy_type",
    "strategy_params",
    "strategy_content",
    "template_mode",
    "template_params",
    "model_id",
    "strategy_id",
    "is_third_party",
    "start_date",
    "end_date",
    "initial_capital",
    "benchmark",
    "universe",
    "pool_id",
    "signal_lag_days",
    "deal_price",
    "dynamic_position",
    "style",
    "market_state_symbol",
    "commission",
    "stamp_duty",
    "min_commission",
    "transfer_fee",
    "min_transfer_fee",
    "transfer_fee_all_markets",
    "impact_cost_coefficient",
    "execution_slippage_bps",
)


@register_tool(
    name="qm_run_backtest",
    description=(
        "提交策略回测，异步执行并立即返回 task_id。"
        "必须至少给出 strategy_type / strategy_params / model_id / strategy_id / strategy_content 之一，"
        "不要用空参数触发默认回测。MCP 会固定 async_mode=true 并回填当前用户身份。"
    ),
    input_schema=build_input_schema(
        {
            "payload": arg(
                "完整回测请求体",
                type="object",
                description="与前端回测页一致；也可用顶层字段覆盖。",
            ),
            "strategy_type": arg("策略类型", description="如 TopkDropout / standard_topk"),
            "strategy_params": arg("策略参数", type="object"),
            "strategy_content": arg("策略源码", description="自定义策略源码"),
            "model_id": arg("模型 ID", description="使用该模型的 pred 信号"),
            "strategy_id": arg("已保存策略 ID"),
            "start_date": arg("开始日期", description="YYYY-MM-DD"),
            "end_date": arg("结束日期", description="YYYY-MM-DD"),
            "initial_capital": arg("初始资金", type="number", default=100000000),
            "benchmark": arg("基准", default="SH000300"),
            "universe": arg("股票池", default="all"),
            "pool_id": arg("全局股票池", description="如 pool:csi300 / csi300"),
            "engine": arg(
                "回测执行引擎",
                enum=["auto", "pandas", "qlib"],
                description="默认 auto（按服务端开关与策略协议自动路由至 Pandas/Qlib）",
            ),
            "quantdb_topk": {
                **arg(
                    "固定池 TopK",
                    type="object",
                    description="指定 symbols 或 universe，factor 和 model_id 二选一。离线预测不核验历史可用时点。",
                ),
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"}},
                    "universe": arg("指数或授权固定池"),
                    "model_id": arg("预测模型"),
                    "factor": arg("历史 L1 因子"),
                    "prediction_source": arg("预测来源", enum=["pit", "offline"]),
                    "expected_signal_digest": arg("冻结信号摘要"),
                    "require_full_coverage": arg("要求完整覆盖", type="boolean"),
                },
                "additionalProperties": False,
            },
            "expected_data_digest": arg("期望的 QuantDB 数据版本摘要"),
            "template_params": arg("模板专属参数", type="object"),
            "commission": arg("佣金费率", type="number", minimum=0),
            "stamp_duty": arg("印花税率", type="number", minimum=0),
            "min_commission": arg("最低佣金", type="number", minimum=0),
            "transfer_fee": arg("过户费率", type="number", minimum=0),
            "min_transfer_fee": arg("最低过户费", type="number", minimum=0),
            "transfer_fee_all_markets": arg("沪深统一过户费", type="boolean"),
            "impact_cost_coefficient": arg("冲击系数", type="number", minimum=0),
            "execution_slippage_bps": arg("固定滑点（基点）", type="number", minimum=0),
            "signal_lag_days": arg("信号滞后天数", type="integer", minimum=0, maximum=10),
            "deal_price": arg("成交价", enum=["open", "close", "vwap"]),
        }
    ),
    scopes=["quant.read", "task.run"],
    annotations={"readOnlyHint": False, "openWorldHint": False},
    task_type=True,
)
async def qm_run_backtest(ctx, args):
    body = dict(args.get("payload") or {}) if isinstance(args.get("payload"), dict) else {}
    for key in _BACKTEST_FIELDS:
        value = args.get(key)
        if value not in (None, "", []):
            body[key] = value

    if (
        body.get("engine") == "pandas"
        and body.get("model_id")
        and not body.get("strategy_content")
        and body.get("strategy_type") != "CustomStrategy"
        and "quantdb_topk" not in body
    ):
        body["quantdb_topk"] = {"model_id": body.pop("model_id")}
    if "quantdb_topk" in body:
        spec = body["quantdb_topk"]
        if not isinstance(spec, dict) or bool(spec.get("model_id")) == bool(spec.get("factor")):
            raise McpError("INVALID_ARGUMENT", "固定池 quantdb_topk 要求 model_id 与 factor 二选一")
        spec = dict(spec)
        if not spec.get("symbols") and not spec.get("universe"):
            spec["universe"] = body.pop("pool_id", None) or body.get("universe", "all")
            body["universe"] = "all"
        body["quantdb_topk"] = spec
        body.setdefault("strategy_type", "TopkDropout")
        for key, value in {
            "initial_capital": 1_000_000,
            "deal_price": "open",
            "commission": 0.0003,
            "min_commission": 5,
            "stamp_duty": 0.0005,
            "transfer_fee": 0.00001,
            "min_transfer_fee": 0,
            "transfer_fee_all_markets": True,
            "impact_cost_coefficient": 0,
            "execution_slippage_bps": 5,
        }.items():
            body.setdefault(key, value)

    has_strategy = any(
        body.get(key) not in (None, "", [], {})
        for key in (
            "strategy_type",
            "strategy_params",
            "strategy_content",
            "model_id",
            "strategy_id",
            "quantdb_topk",
        )
    )
    if not has_strategy:
        raise McpError(
            "INVALID_ARGUMENT",
            "回测必须至少提供 strategy_type / strategy_params / model_id / strategy_id / strategy_content 之一",
        )
    if body.get("strategy_params") in ("", {}):
        body.pop("strategy_params", None)

    # QlibBacktestRequest rejects the placeholder "default" user id, so always
    # stamp the authenticated identity.
    body["user_id"] = ctx.identity.user_id
    body["tenant_id"] = ctx.identity.tenant_id

    ensure_capacity(ctx)
    data = await ctx.fetch(
        "backtest.submit",
        "engine",
        "/api/v1/qlib/backtest",
        method="POST",
        params={"async_mode": "true"},
        json_body=body,
        timeout_ms=config.submit_timeout_ms,
        raw=True,
    )
    backtest_id = first_str(data, "backtest_id", "task_id")
    if not backtest_id:
        raise McpError("UPSTREAM_ERROR", "回测提交成功但未返回 backtest_id")
    return submitted(
        ctx,
        kind="qlib_backtest",
        upstream_id=backtest_id,
        tool="qm_run_backtest",
        data=data if isinstance(data, dict) else {},
    )


def _shape_curves(report: Any, points: int) -> tuple[Any, bool]:
    """Apply ``equity_curve_points`` to the curves returned by the engine.

    The upstream has no sampling parameter, so the client control is honoured
    here (evenly sampled, first/last preserved). ``points=0`` drops the curves.
    """
    if not isinstance(report, dict):
        return report, False
    out = dict(report)
    truncated = False
    for key in ("equity_curve", "drawdown_curve"):
        curve = out.get(key)
        if not isinstance(curve, list) or not curve:
            continue
        if points <= 0:
            out.pop(key, None)
            truncated = True
        elif len(curve) > points:
            out[key] = sample_points(curve, points)
            truncated = True
    return out, truncated


@register_tool(
    name="qm_backtest_report",
    description=(
        "读取回测报告：业绩指标、成交统计、资金曲线、风险等。"
        "默认不返回全量成交明细；需要时传 include_trades=true。"
        "equity_curve_points 控制资金/回撤曲线采样点数（0 表示不返回曲线）。"
        "收益率一律为小数口径。"
    ),
    input_schema=build_input_schema(
        {
            "backtest_id": arg("回测 ID"),
            "include_trades": arg("包含成交明细", type="boolean", default=False),
            "equity_curve_points": arg(
                "资金曲线采样点数", type="integer", minimum=0, maximum=5000, default=250
            ),
        },
        required=["backtest_id"],
    ),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_backtest_report(ctx, args):
    backtest_id = str(args.get("backtest_id") or "").strip()
    if not backtest_id:
        raise McpError("INVALID_ARGUMENT", "backtest_id 必填")
    include_trades = to_bool(args.get("include_trades"), False)
    points = to_int(args.get("equity_curve_points"), 250, minimum=0, maximum=5000)
    report = await ctx.fetch(
        "backtest.report",
        "engine",
        f"/api/v1/qlib/results/{backtest_id}",
        params={"exclude_trades": not include_trades},
        heavy=True,
        timeout_ms=config.report_timeout_ms,
    )
    report, truncated = _shape_curves(report, points)
    payload: dict[str, Any] = {"backtest_id": backtest_id, "report": report}
    if include_trades:
        payload["trades"] = await ctx.fetch(
            "backtest.trades",
            "engine",
            f"/api/v1/qlib/results/{backtest_id}/trades",
            critical=False,
            default=None,
            heavy=True,
            timeout_ms=config.report_timeout_ms,
        )
    if truncated:
        payload[TOOL_META_KEY] = {"truncated": True}
        ctx.note(f"资金/回撤曲线按 equity_curve_points={points} 采样，已截断")
    return payload


@register_tool(
    name="qm_backtest_history",
    description="分页查询当前用户的回测历史，可按状态过滤。",
    input_schema=build_input_schema(
        {
            "status": arg("状态过滤"),
            "page": arg("页码", type="integer", minimum=1, default=1),
            "page_size": arg("每页条数", type="integer", minimum=1, maximum=100, default=10),
        }
    ),
    scopes=["quant.read"],
    annotations={"readOnlyHint": True, "openWorldHint": False},
)
async def qm_backtest_history(ctx, args):
    return await ctx.fetch(
        "backtest.history",
        "engine",
        "/api/v1/qlib/history/me",
        params={
            "status": args.get("status"),
            "page": to_int(args.get("page"), 1, minimum=1, maximum=100000),
            "page_size": to_int(args.get("page_size"), 10, minimum=1, maximum=100),
        },
    )
