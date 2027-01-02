"""Qlib 回测请求和响应 Schema"""

from datetime import date, datetime
from math import isfinite
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from backend.shared.portfolio_construction import STRATEGY_TYPE, PortfolioBacktestSpec
from backend.shared.strategy_runtime.quantdb_topk import QuantDBTopKSpec


GRID_SEARCH_MAX_COMBINATIONS = 100


def count_param_values(param_min: float, param_max: float, param_step: float) -> int:
    """计算参数范围内的取值数量，避免浮点数精度问题"""
    if param_step <= 0:
        return 0
    # 使用 round 避免浮点数误差，例如 (0.3-0.1)/0.1 = 1.9999999
    return int(round((param_max - param_min) / param_step)) + 1


class QlibStrategyParams(BaseModel):
    """Qlib 策略参数

    extra="allow"：官方模板声明的专有参数（momentum_weight / target_vol 等）
    不在固定字段内，需原样透传到 builder，才能覆盖模板 kwargs。
    """

    model_config = ConfigDict(extra="allow")

    topk: int = Field(10, description="选股数量", ge=5, le=200)
    short_topk: int = Field(10, description="做空选股数量", ge=0, le=200)
    n_drop: int = Field(2, description="每期最大替换数，0 时只替换出榜股", ge=0, le=200)
    n_drop_ratio: float | None = Field(None, description="多空 TopK 每侧常规持仓轮换比例", ge=0.0, le=1.0)
    signal: str = Field("<PRED>", description="信号列名或文件路径")
    min_score: float = Field(0.0, description="权重策略最小分数阈值", ge=0.0)
    max_weight: float = Field(1.0, description="权重策略单标的最大权重", ge=0.0, le=1.0)
    long_exposure: float = Field(1.0, description="多头敞口", ge=0.0, le=3.0)
    short_exposure: float = Field(1.0, description="空头敞口", ge=0.0, le=3.0)

    # 扩展参数
    momentum_period: int = Field(20, description="动量计算周期", ge=5, le=60)
    riskmodel_root: str | None = Field(None, description="风险模型根目录")
    market: str = Field("all", description="基准权重市场代码")
    topk_sectors: int = Field(5, description="行业轮动选择行业数量", ge=2, le=15)
    lookback_days: int = Field(20, description="回看周期", ge=5, le=252)
    vol_lookback: int = Field(20, description="波动率估计回看天数", ge=5, le=120)
    stop_loss: float | None = Field(-0.08, description="止损线（None 表示禁用）", le=-0.01, ge=-0.5)
    take_profit: float | None = Field(0.15, description="止盈线（None 表示禁用）", ge=0.01, le=1.0)
    rebalance_days: int = Field(1, description="调仓周期(天)", ge=1, le=60)
    enable_short_selling: bool = Field(False, description="是否启用双向交易/做空")
    margin_stock_pool: str | None = Field(None, description="两融股票池标识或 instruments 内的 .txt 文件名")
    financing_rate: float = Field(0.08, description="融资年化利率", ge=0.0, le=1.0)
    borrow_rate: float = Field(0.08, description="融券年化费率", ge=0.0, le=1.0)
    max_short_exposure: float = Field(1.0, description="最大空头敞口", ge=0.0, le=3.0)
    max_leverage: float = Field(1.0, description="最大总杠杆", ge=0.0, le=5.0)

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_account_stop_loss(cls, data: Any) -> Any:
        # extra="allow" 仍需保留模板扩展字段，但旧参数不能进入回放或优化任务。
        if isinstance(data, dict) and "account_stop_loss" in data:
            return {key: value for key, value in data.items() if key != "account_stop_loss"}
        return data


class _PolicyOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class _MomentumOptions(_PolicyOptions):
    momentum_weight: float = 0.5


class _ValueOptions(_PolicyOptions):
    f_total_mv_min: float = 1e9
    f_total_mv_max: float = 5e10
    f_float_mv_min: float = 5e8
    f_pe_ttm_min: float = 0.0
    f_pe_ttm_max: float = 25.0
    f_pb_max: float = 3.5
    f_ps_ttm_max: float = 6.0
    f_net_profit_ttm_min: float = 5e7
    f_revenue_ttm_min: float = 5e8


class _ExposureOptions(_PolicyOptions):
    dynamic_exposure: bool = True
    exposure_threshold: float = 0.0
    low_exposure: float = Field(0.5, ge=0, le=1)
    exposure_lookback: int = Field(60, ge=1)
    exposure_percentile: float = Field(40.0, ge=0, le=100)
    exposure_min_history: int = Field(20, ge=1)
    vol_window: int = Field(20, ge=2)
    target_vol: float = Field(0.18, ge=0)
    vol_floor: float = Field(0.3, ge=0, le=1)
    brake_dd: float = Field(0.08, gt=0, le=1)
    brake_exp: float = Field(0.3, ge=0, le=1)
    brake_release: float = Field(0.05, ge=0, le=1)


_POLICY_OPTIONS = {
    "value_growth": _ValueOptions,
    "momentum_fusion": _MomentumOptions,
    "dynamic_exposure_topk": _ExposureOptions,
}


class QlibBacktestRequest(BaseModel):
    """Qlib 回测请求"""

    model_config = ConfigDict(populate_by_name=True)
    expected_data_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    # Set only by the authenticated backtest API after resolving an
    # owner-scoped, completed CompoundPlan replay. This stays out of the public
    # request schema and is copied into the internal Celery payload explicitly.
    _trusted_replay_signal_data: dict[str, Any] | None = PrivateAttr(default=None)
    _trusted_pandas_pool_snapshot: dict[str, Any] | None = PrivateAttr(default=None)
    _trusted_pandas_max_positions: int | None = PrivateAttr(default=None)
    _trusted_model_prediction_file: str | None = PrivateAttr(default=None)
    _trusted_topk_prediction: dict[str, Any] | None = PrivateAttr(default=None)
    _strategy_verification_user_id: str | None = PrivateAttr(default=None)
    _resolved_execution_mode: str | None = PrivateAttr(default=None)
    _requested_dates: tuple[str | None, str | None] | None = PrivateAttr(default=None)
    _date_notices: list[dict[str, Any]] = PrivateAttr(default_factory=list)

    def uses_event_predictions(self) -> bool:
        if self.engine != "pandas" or not self.model_id or self.quantdb_topk is not None:
            return False
        from backend.shared.strategy_runtime.protocol import classify_strategy_protocol

        hooks = classify_strategy_protocol(self.strategy_content or "")
        return hooks.kind == "pandas_event" and hooks.has_on_universe

    def _set_effective_dates(
        self, start_date: str | None, end_date: str | None, *, reason: str
    ) -> None:
        before = {"start_date": self.start_date, "end_date": self.end_date}
        after = {"start_date": start_date, "end_date": end_date}
        if before != after:
            if self._requested_dates is None:
                self._requested_dates = (self.start_date, self.end_date)
            self._date_notices.append(
                {
                    "stage": "backtest",
                    "reason": reason,
                    "before": before,
                    "after": after,
                }
            )
        self.start_date = start_date
        self.end_date = end_date

    def _date_result_fields(self) -> dict[str, Any]:
        requested_start, requested_end = self._requested_dates or (
            self.start_date,
            self.end_date,
        )
        return {
            "requested_start_date": requested_start,
            "requested_end_date": requested_end,
            "effective_start_date": self.start_date,
            "effective_end_date": self.end_date,
            "date_adjusted": bool(self._date_notices),
            "system_notices": list(self._date_notices),
        }

    # 策略配置 (支持原生 ID 和前端模板 ID)
    strategy_type: str = Field(
        "TopkDropout",
        description="策略类型 (如 TopkDropout, standard_topk, deep_time_series 等)",
    )
    portfolio: PortfolioBacktestSpec | None = None

    @model_validator(mode="after")
    def validate_portfolio_backtest(self):
        if (self.portfolio is not None) != (self.strategy_type == STRATEGY_TYPE):
            raise ValueError("组合回测必须使用 PortfolioConstruction 和 portfolio 参数")
        if self.portfolio is not None:
            from datetime import date, timedelta

            if not self.start_date or not self.end_date:
                raise ValueError("组合回测必须指定开始日期和结束日期")
            days = date.fromisoformat(self.end_date) - date.fromisoformat(self.start_date)
            if not timedelta(days=1) <= days <= timedelta(days=366):
                raise ValueError("组合回测区间应为 2 至 367 个自然日")
            if (
                self.use_vectorized or self.engine == "pandas" or self.replay_session_id
                or self.strategy_content or self.strategy_id or self.pool_id
                or self.universe != "all" or self.strategy_params.enable_short_selling
            ):
                raise ValueError("组合回测使用固定 A 股事件引擎和推理批次的股票池")
        return self

    strategy_params: QlibStrategyParams = Field(
        default_factory=QlibStrategyParams, description="策略参数"
    )

    @model_validator(mode="after")
    def _default_long_short_leverage(self):
        if self.strategy_type.strip().lower() == "long_short_topk":
            updates: dict[str, Any] = {}
            fields_set = self.strategy_params.model_fields_set
            if self.strategy_params.enable_short_selling and "max_leverage" not in fields_set:
                updates["max_leverage"] = 2.0
            if "stop_loss" not in fields_set:
                updates["stop_loss"] = None
            if "take_profit" not in fields_set:
                updates["take_profit"] = None
            if updates:
                self.strategy_params = self.strategy_params.model_copy(update=updates)
        return self

    strategy_content: str | None = Field(
        None,
        description="策略代码（仅用于 CustomStrategy 模式）",
    )
    engine: Literal["auto", "qlib", "pandas"] = Field(
        "auto",
        description="回测执行引擎；auto 由服务端 AST 分类决定",
    )
    template_mode: bool = Field(
        False,
        description="官方模板模式：模板 JSON 声明的参数以 UI 值为准（而非模板代码硬编码值）。"
        "由 _resolve_strategy_builder 命中模板时置位，非用户提供。",
    )
    template_params: dict[str, Any] = Field(
        default_factory=dict,
        description="官方模板 JSON params 声明的元数据（name → 声明 dict）。"
        "template_mode 下这些参数允许 UI 覆盖；其余 kwargs 仍代码优先。",
    )
    model_id: str | None = Field(
        None,
        description="可选显式模型ID；当 signal='<PRED>' 时优先使用该模型的 pred.pkl",
    )
    is_third_party: bool = Field(False, description="是否为第三方/外置策略")

    # 时间范围（为空时由引擎默认近一年；策略代码指定日期时代码优先覆盖）
    start_date: str | None = Field(
        None, description="开始日期 YYYY-MM-DD", pattern=r"^\d{4}-\d{2}-\d{2}$"
    )
    end_date: str | None = Field(
        None, description="结束日期 YYYY-MM-DD", pattern=r"^\d{4}-\d{2}-\d{2}$"
    )

    # 回测配置
    use_vectorized: bool | None = Field(
        None,
        description=(
            "是否使用向量化回测；未提供时按协议和服务端门禁选择路径。"
            "Qlib 省略该字段仍按 step 模式执行；Pandas 的 generate_batch 需满足资格且通过独立开关。"
        ),
    )
    initial_capital: float = Field(
        100_000_000,
        description=(
            "初始资金。Qlib 缺省 1 亿。Pandas 在请求未显式传入时改用 100 万，"
            "与 Strategy Lab / StrategyRunSpec 对齐；模拟盘使用账户权益。"
        ),
        gt=0,
    )
    benchmark: str = Field("SH000300", description="基准指数", alias="benchmark_symbol")
    universe: str = Field(
        "all",
        description=(
            "股票池。Qlib 缺省 all。Pandas 把 all 视为未指定，由策略 "
            "ctx.universe 给出标的列表或具名池（如 csi300）；请求也可直接传 "
            "单个后缀代码如 600036.SH。"
        ),
    )

    # 全局股票池（P3）：优先于 universe。成员来自池 TXT（保存即生效），
    # 解析后回填 pool_checksum，用于结果复现（文件内容变了能看出来）。
    pool_id: str | None = Field(
        None,
        description="全局股票池引用，如 pool:csi300 / csi300 / list:SH600036。"
        "提供后解析并物化为 instruments 文件，覆盖 universe。",
    )
    pool_checksum: str | None = Field(
        default=None, description="解析命中的池成员校验和（输出字段，由引擎回填）"
    )
    pool_warnings: list[str] = Field(
        default_factory=list, description="池解析告警（输出字段，由引擎回填）"
    )

    # 交易成本费率（A股标准）
    commission: float = Field(
        0.00025,
        description=(
            "券商佣金费率。Qlib 缺省 0.00025。Pandas 在请求未显式传入时使用 "
            "0.0003，与模拟盘 MatchConfig 相同。"
        ),
        ge=0,
    )
    min_commission: float = Field(5.0, description="最低佣金(元)", ge=0)
    stamp_duty: float = Field(0.0005, description="印花税率(仅卖出)", ge=0)
    transfer_fee: float = Field(0.00001, description="过户费率(仅SH)", ge=0)
    min_transfer_fee: float = Field(0.01, description="最低过户费(元)", ge=0)
    impact_cost_coefficient: float = Field(
        0.0005, description="市场冲击成本系数(滑点模型)", ge=0
    )
    execution_slippage_bps: float = Field(
        0.0,
        description="固定执行滑点(基点)；0 表示关闭",
        ge=0.0,
        le=1000.0,
    )
    transfer_fee_all_markets: bool = Field(
        False, description="对所有 A 股标的收取过户费；回放匹配模式使用"
    )

    buy_cost: float | None = Field(None, description="买入综合费率", alias="open_cost")
    sell_cost: float | None = Field(
        None, description="卖出综合费率", alias="close_cost"
    )

    user_id: str = Field("default", description="用户ID")
    tenant_id: str = Field("default", description="租户ID")

    # 动态仓位
    dynamic_position: bool = Field(False, description="是否启用动态仓位")
    style: str | None = Field(None, description="策略风格")
    market_state_symbol: str | None = Field(None, description="市场状态参考指数代码")
    market_state_window: int = Field(
        20, description="市场状态滚动窗口（交易日）", ge=5, le=240
    )
    strategy_total_position: float = Field(
        1.0, description="策略总资金占比", ge=0.0, le=1.0
    )

    seed: int | None = Field(None, description="随机种子")
    # A股交易时序: T-1收盘信号 → T日成交 → T+1开始计算收益
    # deal_price="open": T日开盘价成交 (信号T-1收盘后可见, T开盘成交, ✅无未来函数)
    # deal_price="close": T日收盘价成交 (信号T-1收盘后可见, T收盘成交, ✅无未来函数, 但成交价不确定性大)
    # 两者均无前视偏差。Qlib 缺省 open。Pandas 在请求未显式传入时使用 close，
    # 与模拟盘 MatchConfig.price_mode 相同，避免两条净值静默不可比。
    deal_price: Literal["open", "close", "vwap"] = Field(
        "open",
        description=(
            "成交价格类型。Qlib 缺省 open。Pandas 支持 open/close/vwap，"
            "未显式传入时为 close，与模拟盘撮合一致。"
        ),
    )
    signal_lag_days: int = Field(
        1,
        description="信号生效滞后交易日数；默认 T 日信号在 T+1 生效，避免同日收盘信号同日成交",
        ge=0,
        le=5,
    )

    @model_validator(mode="after")
    def _validate_no_lookahead(self) -> "QlibBacktestRequest":
        """禁止 signal_lag_days=0 + deal_price=close 组合：模型在 T 日收盘前
        使用 T 日收盘价做决策并以 T 日收盘价成交，构成前视偏差。
        """
        if self.signal_lag_days == 0 and self.deal_price in {"close", "vwap"}:
            raise ValueError(
                f"signal_lag_days=0 与 deal_price={self.deal_price} 组合构成前视偏差："
                "模型在 T 日收盘前使用 T 日收盘信息预测并以当日全天/收盘价成交。"
                "请使用 signal_lag_days=1 + deal_price=open (标准口径)、"
                "close (尾盘模式) 或 vwap (均价模式)。"
            )
        return self

    allow_feature_signal_fallback: bool = Field(
        False,
        description="是否允许预测信号缺失时回退到行情特征信号；默认禁止静默回退到 $close",
    )

    # 无风险利率（年化），用于 Sharpe Ratio 和 CAPM Alpha 计算
    # 中国常用参考：银行一年期存款利率约 1.5%，货币基金约 2%
    risk_free_rate: float = Field(
        0.02, description="无风险利率（年化，用于Sharpe/Alpha计算）", ge=0.0, le=0.2
    )

    qlib_provider_uri: str | None = Field(
        None, description="Qlib 数据目录路径（仅 CN/A 股）"
    )
    qlib_region: str | None = Field(
        None, description="Qlib 市场区域（仅 cn，保留字段兼容）"
    )

    backtest_id: str | None = Field(
        None, description="回测任务ID（异步模式由服务端注入并透传）"
    )
    replay_session_id: str | None = Field(
        None,
        description="可选：使用当前属主已完成 CompoundPlan 回放的固定信号快照",
    )
    strategy_id: str | None = Field(
        None, description="关联的策略ID (用于持久化保存和AI修复覆盖)"
    )
    strategy_name: str | None = Field(
        None, description="可选策略展示名称（个人策略/自定义策略/专家模式透传）"
    )
    history_source: Literal["manual", "optimization"] = Field(
        "manual",
        description="历史来源标记：manual=普通回测，optimization=参数优化子任务",
    )
    quantdb_topk: QuantDBTopKSpec | None = None

    @model_validator(mode="after")
    def validate_quantdb_topk(self):
        spec = self.quantdb_topk
        if spec is None:
            return self
        pandas_templates = {
            "TopkDropout",
            "standard_topk",
            "adaptive_drift",
            "score_weighted",
            "alpha_cross_section",
            "stoploss_topk",
            "momentum_fusion",
            "value_growth",
            "dynamic_exposure_topk",
            "long_short_topk",
        }
        if (
            self.engine == "auto" and self.strategy_type != "TopkDropout"
        ) or (
            self.engine == "qlib" and self.strategy_type != "TopkDropout"
        ) or (
            self.engine == "pandas" and self.strategy_type not in pandas_templates
        ):
            raise ValueError(
                "quantdb_topk requires TopkDropout for qlib/auto or a supported template for pandas"
            )
        if not self.start_date or not self.end_date:
            raise ValueError("QuantDB TopK requires an explicit start and end date")
        days = (
            date.fromisoformat(self.end_date) - date.fromisoformat(self.start_date)
        ).days
        if not 1 <= days <= 366:
            raise ValueError("QuantDB TopK supports 2 to 367 calendar days")
        if self.pool_id or self.universe != "all":
            raise ValueError("QuantDB TopK uses only its explicit fixed symbol list")
        is_policy_template = (
            self.engine == "pandas"
            and self.strategy_type not in {"TopkDropout", "standard_topk"}
        )
        if any(
            (
                self.model_id,
                self.strategy_id,
                self.strategy_content,
                self.replay_session_id,
                self.use_vectorized,
                self.dynamic_position,
                self.is_third_party,
                self.template_mode,
                (self.template_params if not is_policy_template else False),
                self.allow_feature_signal_fallback,
                self.qlib_provider_uri,
            )
        ):
            raise ValueError(
                "QuantDB TopK does not accept custom data paths, model, source, replay, dynamic, or vectorized overrides"
            )
        settings = self.strategy_params
        is_long_short = self.engine == "pandas" and self.strategy_type == "long_short_topk"
        if is_policy_template:
            # Never permit template_params to replace the validated strategy or risk fields.
            options = _POLICY_OPTIONS.get(self.strategy_type, _PolicyOptions)
            self.template_params = options.model_validate(self.template_params).model_dump()
            if self.strategy_type in {"score_weighted", "alpha_cross_section"} and (
                "max_weight" not in settings.model_fields_set
            ):
                settings = settings.model_copy(update={"max_weight": 0.05})
        if not is_long_short:
            if (
                settings.signal != "<PRED>"
                or settings.enable_short_selling
                or settings.max_leverage != 1
                or self.strategy_total_position != 1
                or (not is_policy_template and settings.max_weight != 1)
                or settings.model_extra
                or settings.n_drop > settings.topk
                or (spec.symbols and settings.topk > len(spec.symbols))
            ):
                raise ValueError(
                    "QuantDB TopK requires standard long-only settings and a pool at least as large as topk"
                )
            if settings.short_topk and "short_topk" in settings.model_fields_set:
                raise ValueError("QuantDB TopK requires short_topk=0")
            blocked_rules = (
                ("n_drop_ratio", "margin_stock_pool")
                if self.strategy_type == "stoploss_topk"
                else ("stop_loss", "take_profit", "n_drop_ratio", "margin_stock_pool")
            )
            if any(
                getattr(settings, key) is not None and key in settings.model_fields_set
                for key in blocked_rules
            ):
                raise ValueError(
                    "QuantDB TopK does not accept extended rotation or risk rules"
                )
        else:
            if (
                settings.signal != "<PRED>"
                or settings.model_extra
                or settings.margin_stock_pool not in (None, "", "all", "unrestricted", "none")
                or ("enable_short_selling" in settings.model_fields_set and not settings.enable_short_selling)
                or settings.short_topk <= 0
                or settings.max_leverage <= 0
                or settings.borrow_rate < 0
                or settings.financing_rate < 0
                or settings.max_short_exposure <= 0
                or (spec.symbols and settings.topk > len(spec.symbols))
            ):
                raise ValueError(
                    "QuantDB long_short_topk requires explicit valid margin/short parameters"
                )
            if not settings.enable_short_selling:
                self.strategy_params = settings.model_copy(update={"enable_short_selling": True})
        if self.signal_lag_days != 1:
            raise ValueError("QuantDB TopK requires T+1 execution")
        if self.deal_price not in {"open", "close", "vwap"}:
            raise ValueError("QuantDB TopK supports only open, close, or vwap execution")
        if self.engine == "qlib" and self.deal_price != "open":
            raise ValueError("QuantDB TopK on Qlib engine requires T+1 open execution")
        explicit_costs = {
            "initial_capital",
            "commission",
            "min_commission",
            "stamp_duty",
            "transfer_fee",
            "min_transfer_fee",
            "impact_cost_coefficient",
            "execution_slippage_bps",
        }
        if not (explicit_costs | {"deal_price"}).issubset(self.model_fields_set):
            raise ValueError(
                "QuantDB TopK requires explicit initial capital, execution price, fees, and slippage"
            )
        if not all(isfinite(getattr(self, name)) for name in explicit_costs):
            raise ValueError("QuantDB TopK capital and costs must be finite")
        if (
            self.buy_cost is not None
            or self.sell_cost is not None
            or self.impact_cost_coefficient != 0
            or self.min_transfer_fee != 0
            or (self.transfer_fee and not self.transfer_fee_all_markets)
        ):
            raise ValueError(
                "QuantDB TopK requires fixed slippage and the same transfer fee across both exchanges"
            )
        if not is_long_short:
            updates: dict[str, Any] = {"short_topk": 0}
            if self.strategy_type != "stoploss_topk":
                updates.update({"stop_loss": None, "take_profit": None})
            self.strategy_params = settings.model_copy(update=updates)
        return self


class QlibPortfolioMetrics(BaseModel):
    """Qlib Portfolio 指标"""

    final_value: float | None = None
    account: float | None = None
    position_value: float | None = None


class RebalanceInstruction(BaseModel):
    """调仓指令建议"""

    symbol: str
    action: Literal["buy", "sell", "hold"]
    current_weight: float
    target_weight: float
    weight_diff: float
    estimated_amount: float | None = None


class QlibBacktestResult(BaseModel):
    """Qlib 回测结果"""

    backtest_id: str
    user_id: str | None = None
    tenant_id: str = "default"
    status: str = "completed"
    engine: Literal["qlib", "pandas", "auto"] | None = None
    price_basis: Literal["qlib_factor", "unadjusted"] | None = None
    created_at: datetime = Field(default_factory=datetime.now)
    completed_at: datetime | None = None
    progress: float | None = None
    config: dict[str, Any] | None = None
    requested_start_date: str | None = None
    requested_end_date: str | None = None
    effective_start_date: str | None = None
    effective_end_date: str | None = None
    date_adjusted: bool | None = None
    system_notices: list[dict[str, Any]] = Field(default_factory=list)
    task_id: str | None = None
    model_name: str | None = None  # 模型名称
    analysis_ready: bool | None = None

    annual_return: float | None = 0.0
    sharpe_ratio: float | None = 0.0
    max_drawdown: float | None = 0.0
    alpha: float | None = None

    total_return: float | None = None
    realized_turnover: float | None = None
    volatility: float | None = None
    beta: float | None = None
    information_ratio: float | None = None
    benchmark_return: float | None = None
    benchmark_symbol: str | None = None

    # 回测口径元数据
    long_short_is_theoretical: bool = True
    signal_lag_days: int | None = None
    deal_price: str | None = None

    total_trades: int | None = None
    win_rate: float | None = None
    profit_factor: float | None = None
    avg_win: float | None = None
    avg_loss: float | None = None
    avg_holding_period: float | None = None

    portfolio_metrics: QlibPortfolioMetrics | None = None
    equity_curve: list[dict[str, Any]] | None = None
    # Pandas M5 adds explicit account and analysis NAV bases. These are stored
    # as owner-scoped large result payloads, while old records default to None.
    nav_unadjusted: list[dict[str, Any]] | None = None
    nav_hfq: list[dict[str, Any]] | None = None
    corporate_actions: list[dict[str, Any]] | None = None
    drawdown_curve: list[dict[str, Any]] | None = None
    trades: list[dict[str, Any]] | None = None
    execution_rejections: list[dict[str, Any]] | None = None
    order_results: list[dict[str, Any]] | None = None
    account_curve: list[dict[str, Any]] | None = None
    positions: list[dict[str, Any]] | None = None

    factor_metrics: dict[str, Any] | None = None
    stratified_returns: list[dict[str, Any]] | None = None
    style_attribution: dict[str, Any] | None = None
    rebalance_suggestions: list[RebalanceInstruction] | None = None
    advanced_stats: dict[str, Any] | None = None

    execution_time: float | None = None
    error_message: str | None = None
    full_error: str | None = None


class HealthCheckResponse(BaseModel):
    """Qlib 健康检查响应"""

    status: str = Field(..., description="服务状态")
    qlib_initialized: bool = Field(False, description="Qlib 是否已初始化")
    version: str = Field("unknown", description="Qlib 版本")
    data_available: bool = Field(False, description="数据源是否可用")
    qlib_backend: str = Field("unknown", description="Qlib 后端(real/mock/error)")
    db_ok: bool = Field(False, description="数据库连通性")
    redis_ok: bool = Field(False, description="Redis 连通性")
    error: str | None = Field(None, description="异常信息")


class OptimizationTaskResponse(BaseModel):
    """异步优化任务提交响应"""

    optimization_id: str
    task_id: str
    status: str = "pending"
    created_at: datetime = Field(default_factory=datetime.now)


class OptimizationParamRange(BaseModel):
    """优化参数搜索区间"""

    name: str
    min: float
    max: float
    step: float = Field(..., gt=0)


class OptimizationTaskResult(BaseModel):
    """单次参数组合回测结果"""

    params: dict[str, float]
    metrics: QlibBacktestResult


class QlibOptimizationRequest(BaseModel):
    """网格参数优化请求"""

    base_request: QlibBacktestRequest
    param_ranges: list[OptimizationParamRange]
    optimization_target: str = Field("sharpe_ratio")
    max_parallel: int = Field(4, ge=1, le=32)

    def total_combinations(self) -> int:
        total_combinations = 1
        for param in self.param_ranges:
            count = count_param_values(param.min, param.max, param.step)
            if count <= 0:
                raise ValueError(f"参数 {param.name} 未生成有效取值")
            total_combinations *= count
        return total_combinations

    @model_validator(mode="after")
    def validate_total_combinations(self) -> "QlibOptimizationRequest":
        total_combinations = self.total_combinations()
        if total_combinations > GRID_SEARCH_MAX_COMBINATIONS:
            raise ValueError(
                f"组合数过多 ({total_combinations})，参数优化最多允许{GRID_SEARCH_MAX_COMBINATIONS}组"
            )

        return self


class QlibOptimizationResult(BaseModel):
    """网格参数优化结果"""

    optimization_id: str
    best_params: dict[str, Any]
    all_results: list[OptimizationTaskResult]
    target_metric: str
    execution_time: float


class OptimizationProgressInfo(BaseModel):
    """优化任务运行中的进度信息"""

    optimization_id: str | None = None
    progress: float = 0.0
    status: str = "pending"
    message: str | None = None
    total_tasks: int = 0
    completed_count: int = 0
    failed_count: int = 0
    current_params: dict[str, Any] | None = None
    best_params: dict[str, Any] | None = None
    best_metric_value: float | None = None


class OptimizationHistoryItem(BaseModel):
    """优化历史摘要"""

    optimization_id: str
    task_id: str | None = None
    mode: str = "grid_search"
    user_id: str | None = None
    tenant_id: str = "default"
    status: str
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    optimization_target: str | None = None
    total_tasks: int = 0
    completed_count: int = 0
    failed_count: int = 0
    current_params: dict[str, Any] | None = None
    best_params: dict[str, Any] | None = None
    best_metric_value: float | None = None
    config_snapshot: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
    can_apply: bool = False


class OptimizationHistoryDetail(OptimizationHistoryItem):
    """优化历史详情"""

    base_request: dict[str, Any] = Field(default_factory=dict)
    param_ranges: list[dict[str, Any]] = Field(default_factory=list)
    result_summary: dict[str, Any] = Field(default_factory=dict)
    all_results: list[dict[str, Any]] = Field(default_factory=list)


class GeneticHistoryRecord(BaseModel):
    """遗传算法代际统计"""

    generation: int
    max_fitness: float
    avg_fitness: float
    std_fitness: float


class QlibGeneticOptimizationRequest(BaseModel):
    """遗传算法优化请求"""

    optimization_id: str
    base_request: QlibBacktestRequest
    param_ranges: list[OptimizationParamRange]
    optimization_target: str = Field("sharpe_ratio")
    population_size: int = Field(20, ge=2, le=500)
    generations: int = Field(10, ge=1, le=500)
    mutation_rate: float = Field(0.2, ge=0.0, le=1.0)
    crossover_rate: float = Field(0.8, ge=0.0, le=1.0)
    tournament_size: int = Field(3, ge=2, le=32)
    max_parallel: int = Field(4, ge=1, le=32)


class QlibGeneticOptimizationResult(BaseModel):
    """遗传算法优化结果"""

    optimization_id: str
    best_params: dict[str, Any]
    best_fitness: float
    history: list[GeneticHistoryRecord]
    execution_time: float


class QlibAIFixRequest(BaseModel):
    """Qlib AI 策略修复请求"""

    backtest_id: str = Field(..., description="相关联的回测ID")
    error_message: str | None = Field(None, description="简短错误信息")
    full_error: str | None = Field(None, description="完整堆栈跟踪")


class QlibAIFixResponse(BaseModel):
    """Qlib AI 策略修复响应"""

    success: bool
    repaired_code: str | None = None
    strategy_id: str | None = None
    message: str = ""
