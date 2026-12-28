"""Extended Strategy Implementations"""

import logging
import os
from functools import lru_cache
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
from qlib.backtest.decision import Order, OrderDir, TradeDecisionWO

# Import base strategies
from qlib.contrib.strategy.signal_strategy import WeightStrategyBase

from backend.services.engine.qlib_app.utils.topk_rotation import RankedTopkStrategy

# 引入数据接口
from backend.services.engine.qlib_app.utils.qlib_utils import D
from backend.services.engine.qlib_app.utils.recording_strategy import (
    _OUR_KWARGS,
    DynamicRiskMixin,
    RedisLoggerMixin,
    RedisRecordingStrategy,
    RedisWeightStrategy,
    strip_unsupported_kwargs,
)
from backend.services.engine.qlib_app.utils.structured_logger import StructuredTaskLogger

logger = logging.getLogger(__name__)


def _qlib_benchmark(benchmark: Any) -> str:
    """策略 benchmark（后缀正典）→ Qlib D.features 可用的指数代码。

    经 benchmark_symbol 归一为小写 qlib 形（000300.SH -> sh000300），
    兼容历史前缀/别名输入；未知格式原样返回。
    """
    try:
        from backend.services.engine.qlib_app.utils.benchmark_symbol import (
            normalize_benchmark_symbol,
        )

        return normalize_benchmark_symbol(benchmark)
    except Exception:
        return str(benchmark or "sh000300")


# ---------------------------------------------------------------------------
# 两融标的池加载（模块级缓存，仅加载一次）
# ---------------------------------------------------------------------------
# instruments/margin.txt 格式：STOCK_ID\tSTART_DATE\tEND_DATE
# 例：SH600000\t2010-03-31\t2025-12-31

_MARGIN_POOL_CACHE: dict[str, dict[str, list[tuple[pd.Timestamp, pd.Timestamp]]]] = {}


def _resolve_instruments_dir() -> list[str]:
    """按优先级返回可能包含 instruments/*.txt 的目录列表。"""
    dirs: list[str] = []

    try:
        from backend.shared.qlib_paths import resolve_qlib_instruments_path
        inst_dir = os.path.dirname(str(resolve_qlib_instruments_path()))
        if inst_dir:
            dirs.append(inst_dir)
    except Exception:
        pass

    try:
        from qlib.config import C
        uri = C.get("provider_uri", None)
        if uri:
            dirs.append(os.path.join(str(uri), "instruments"))
    except Exception:
        pass

    try:
        curr = os.path.abspath(__file__)
        for _ in range(10):
            parent = os.path.dirname(curr)
            if parent == curr:
                break
            curr = parent
            marker_dir = os.path.join(curr, "db", "qlib_data", "instruments")
            if os.path.isdir(marker_dir):
                dirs.append(marker_dir)
                break
    except Exception:
        pass

    # 去重保序
    seen: set[str] = set()
    unique: list[str] = []
    for d in dirs:
        if d and d not in seen:
            seen.add(d)
            unique.append(d)
    return unique


def _find_margin_txt(pool_name: str | None = None) -> tuple[str | None, str]:
    """寻找两融标的池文件，返回 (path, source_label)。

    优先级：
    1. 显式指定的 pool_name（如 csi300/csi500/csi800/csi1000 或文件路径）
    2. 环境变量 QLIB_MARGIN_TXT
    3. instruments/margin.txt
    4. 缺失 margin.txt 时自动回退到 instruments/csi800.txt（沪深300+中证500，高流动性两融近似池），
       避免静默放行全市场 ST/微盘垃圾股导致空头收益严重虚高。
    """
    inst_dirs = _resolve_instruments_dir()

    if pool_name:
        clean = str(pool_name).strip()
        if clean.lower() in {"none", "off", "all", "unrestricted"}:
            return None, "unrestricted"
        if os.path.exists(clean):
            return clean, f"custom:{clean}"
        fname = clean if clean.endswith(".txt") else f"{clean}.txt"
        for d in inst_dirs:
            candidate = os.path.join(d, fname)
            if os.path.exists(candidate):
                return candidate, f"pool:{fname}"

    env_path = os.environ.get("QLIB_MARGIN_TXT")
    if env_path and os.path.exists(env_path):
        return env_path, "env:QLIB_MARGIN_TXT"

    for d in inst_dirs:
        p = os.path.join(d, "margin.txt")
        if os.path.exists(p):
            return p, "margin.txt"

    # 回退到 csi800.txt（沪深300+中证500），再退到 csi300.txt
    for fallback_name in ("csi800.txt", "csi300.txt"):
        for d in inst_dirs:
            p = os.path.join(d, fallback_name)
            if os.path.exists(p):
                return p, f"fallback:{fallback_name}"

    return None, "missing"


def _load_margin_pool(pool_name: str | None = None) -> dict[str, list[tuple[pd.Timestamp, pd.Timestamp]]]:
    """加载两融标的池，返回 {stock_id_lower: [(start, end), ...]} 映射（统一小写防大小写失配）。"""
    cache_key = str(pool_name or "__default__").strip().lower()
    if cache_key in _MARGIN_POOL_CACHE:
        return _MARGIN_POOL_CACHE[cache_key]

    path, source_label = _find_margin_txt(pool_name)
    if not path:
        StructuredTaskLogger(logger, "margin-pool").warning(
            "margin_pool_missing",
            "未找到两融标的池或回退指数池文件，空头侧将不受两融标的池约束",
            source=source_label,
            pool_name=pool_name,
        )
        _MARGIN_POOL_CACHE[cache_key] = {}
        return _MARGIN_POOL_CACHE[cache_key]

    pool: dict[str, list[tuple[pd.Timestamp, pd.Timestamp]]] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split("\t")
                if len(parts) < 3:
                    continue
                sid, start_str, end_str = parts[0].strip().lower(), parts[1].strip(), parts[2].strip()
                try:
                    start = pd.Timestamp(start_str)
                    end = pd.Timestamp(end_str)
                    pool.setdefault(sid, []).append((start, end))
                except Exception:
                    continue
        log_fn = (
            StructuredTaskLogger(logger, "margin-pool").warning
            if source_label.startswith("fallback:")
            else StructuredTaskLogger(logger, "margin-pool").info
        )
        log_fn(
            "margin_pool_loaded",
            "已加载两融标的池" if not source_label.startswith("fallback:") else "未找到 margin.txt，空头侧回退至高流动性指数池（避免裸空 ST/微盘股）",
            stock_count=len(pool),
            source=source_label,
            path=path,
        )
    except Exception as e:
        StructuredTaskLogger(logger, "margin-pool").error("margin_pool_load_failed", "加载两融标的池失败", error=e)
        pool = {}

    _MARGIN_POOL_CACHE[cache_key] = pool
    return _MARGIN_POOL_CACHE[cache_key]


def get_margin_eligible_set(trade_date: pd.Timestamp, pool_name: str | None = None) -> set[str] | None:
    """
    返回指定日期可融券的股票集合（全部小写 qlib 代码）。
    若显式关闭（pool_name='unrestricted'）或所有池文件均不可用则返回 None。
    """
    pool = _load_margin_pool(pool_name)
    if not pool:
        return None

    eligible: set[str] = set()
    for sid, intervals in pool.items():
        for start, end in intervals:
            if start <= trade_date <= end:
                eligible.add(sid)
                break
    return eligible


class RedisTopkStrategy(DynamicRiskMixin, RankedTopkStrategy, RedisLoggerMixin):
    """
    Simple TopK Strategy
    """

    def __init__(self, *args, **kwargs):
        # 提取调仓周期参数
        self.rebalance_days = int(kwargs.pop("rebalance_days", 1))

        self.init_redis(kwargs)
        self.init_dynamic_risk(kwargs)

        # 必须显式剔除所有不被 BaseStrategy 接受的参数
        # _OUR_KWARGS 可能未包含 rebalance_days，如果 recording_strategy.py 没有更新 _OUR_KWARGS
        for k in list(kwargs.keys()):
            if k in _OUR_KWARGS or k == "rebalance_days":
                kwargs.pop(k, None)

        # 兜底：剔除 qlib 签名不接受的其余参数（如前端传入但未实现的 momentum_period）
        strip_unsupported_kwargs(type(self), kwargs, strategy_name="RedisTopkStrategy")

        # 全局规则：选股时剔除涨停/跌停/停牌股，避免无效名额占用
        kwargs.setdefault("only_tradable", True)
        self._current_step = 0
        super().__init__(*args, **kwargs)

    def reset(self, *args, **kwargs):
        """兼容 qlib reset 签名差异（level_infra/common_infra/trade_exchange）。"""
        self._current_step = 0
        try:
            return super().reset(*args, **kwargs)
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise
            filtered = dict(kwargs)
            filtered.pop("level_infra", None)
            filtered.pop("common_infra", None)
            filtered.pop("trade_exchange", None)
            try:
                return super().reset(*args, **filtered)
            except TypeError:
                return super().reset()

    def _safe_generate_trade_decision(self, execute_result=None):
        """安全地生成交易决策，处理 get_deal_price 返回 None 的情况。"""
        try:
            return super().generate_trade_decision(execute_result)
        except TypeError as e:
            if "unsupported operand type(s) for /: 'float' and 'NoneType'" in str(e):
                # 价格为 None，可能是股票停牌或数据缺失，跳过本次交易
                StructuredTaskLogger(
                    logger,
                    "redis-topk-strategy",
                    {"backtest_id": getattr(self, "backtest_id", None)},
                ).warning("skip_trade_no_price", "Skip trade due to missing price data")
                return TradeDecisionWO([], self)
            raise

    def generate_trade_decision(self, execute_result=None):
        # 调仓周期控制
        if self.rebalance_days > 1:
            try:
                # 统一使用 safe 方法获取
                from backend.services.engine.qlib_app.utils.recording_strategy import RedisRecordingStrategy

                trade_step = RedisRecordingStrategy._get_trade_step_safe(self) or 0
                if trade_step % self.rebalance_days != 0:
                    return TradeDecisionWO([], self)
            except Exception as e:
                StructuredTaskLogger(
                    logger,
                    "redis-topk-strategy",
                    {"backtest_id": getattr(self, "backtest_id", None), "rebalance_days": self.rebalance_days},
                ).warning("rebalance_check_failed", "Error checking rebalance_days", error=e)

        # Generate new orders (with safe handling for None prices)
        return self._safe_generate_trade_decision(execute_result)

    def post_exe_step(self, execute_result=None):
        self.log_progress()
        self.log_executed_trades(execute_result)


class RedisRiskGuardTopkStrategy(RedisRecordingStrategy):
    """
    大盘风控 Top-K 选股策略 (Risk Guard Top-K)
    继承 RedisRecordingStrategy（DynamicRiskMixin + FundamentalFilterMixin + TopkDropout）：
    1. FundamentalFilterMixin 消化 f_* 基本面/交易硬过滤（排除 ST、涨跌停、流动性等）；
    2. DynamicRiskMixin 结合大盘状态（market_state_series）自动降仓；
    3. 维持 Top-K-Dropout 的低换手优势。
    额外消费行业分散参数（max_industry_count / industry_cap_ratio）。
    """

    def __init__(self, *args, **kwargs):
        # 行业分散参数：当前由平台上层消费，策略层消化避免传给 qlib BaseStrategy
        self.max_industry_count = int(kwargs.pop("max_industry_count", 0) or 0)
        self.industry_cap_ratio = float(kwargs.pop("industry_cap_ratio", 0.0) or 0.0)
        self.market_state_window = int(kwargs.pop("market_state_window", 20) or 20)
        super().__init__(*args, **kwargs)


class RedisMomentumStrategy(RedisTopkStrategy):
    """
    趋势动量策略 (Momentum Strategy)
    继承 RedisTopkStrategy 复用 TopK-Dropout 低换手、Redis 记录与动态风控，
    在选股前用「过去 momentum_period 日累计收益率」作为动量因子与模型分数融合，
    使得动量强（近期涨幅领先）的标的获得更高排名，符合 A 股趋势跟随逻辑。

    融合方式：rank_score = zscore_clip(model_score, ±3) + lambda * zscore_clip(momentum_factor, ±3)
    - 模型分与动量因子均做截面 z 标准化（clip ±3），消除原始量纲差异
    - lambda（momentum_weight）为相对模型分的增强系数，默认 0.3
    - 实际执行入口为 generate_trade_decision（经 _ScoreAdjustedSignal 包装 self.signal，
      兼容 n_drop=0 与 n_drop>0 两条选股链路）
    """

    def __init__(self, *args, **kwargs):
        self.momentum_period = int(kwargs.pop("momentum_period", 20))
        self.momentum_weight = float(kwargs.pop("momentum_weight", 0.3))
        super().__init__(*args, **kwargs)
        StructuredTaskLogger(
            logger,
            "redis-momentum-strategy",
            {"backtest_id": getattr(self, "backtest_id", None), "momentum_period": self.momentum_period, "momentum_weight": self.momentum_weight},
        ).info("init", "RedisMomentumStrategy initialized")

    @staticmethod
    def _zscore_clip(series: pd.Series, limit: float = 3.0) -> pd.Series | None:
        """截面 z 标准化并截断到 [-limit, limit]；有效样本 <= 1 或 std 无效/为 0 时返回 None。"""
        if series is None or len(series) <= 1:
            return None
        clean = series.replace([np.inf, -np.inf], np.nan)
        valid = clean.dropna()
        if len(valid) <= 1:
            return None
        std = valid.std(ddof=1)
        if std is None or pd.isna(std) or float(std) <= 0:
            return None
        return ((clean - valid.mean()) / float(std)).clip(-limit, limit)

    def _compute_momentum(self, stocks: list[str], ref_date) -> pd.Series:
        """计算各标的过去 momentum_period 交易日的累计收益率（无前视）。

        约定：ref_date 为 T 日（订单执行日），动量只能用 T-1 及更早收盘。
        D.features 的 end_time 含端点，直接传 ref_date 会带入 T 日收盘
        （15:00 才可见），因此取回后必须剔除 date >= T 的 bar，再取最近
        momentum_period + 1 根（首尾相隔恰好 momentum_period 个交易日）。
        """
        try:
            lookback_buf = int(self.momentum_period * 2.0) + 15
            start_dt = ref_date - pd.Timedelta(days=lookback_buf)
            price_df = D.features(stocks, ["$close"], start_dt, ref_date, freq="day")
            if price_df is None or price_df.empty:
                raise ValueError("empty price data")
            prices = price_df["$close"].unstack(level="instrument")
            # 无前视：剔除 T 日及之后（T 日收盘盘前不可见），只留 T-1 及更早
            try:
                cutoff = pd.Timestamp(ref_date).normalize()
                prices = prices[prices.index < cutoff]
            except Exception:
                pass
            if prices.empty or len(prices) < 2:
                raise ValueError("insufficient pre-T data")
            # 累计收益率：取 momentum_period + 1 根 K 线，首尾相隔恰好 momentum_period 个交易日
            window = prices.iloc[-(self.momentum_period + 1) :]
            momentum = (window.iloc[-1] / window.iloc[0] - 1).replace([np.inf, -np.inf], np.nan)
            # 截面 z 标准化并 clip(-3, 3)，与模型分对齐量纲
            norm = self._zscore_clip(momentum, limit=3.0)
            if norm is None:
                return pd.Series(0.0, index=stocks)
            return norm.reindex(stocks).fillna(0.0)
        except Exception as exc:
            StructuredTaskLogger(
                logger,
                "redis-momentum-strategy",
                {"backtest_id": getattr(self, "backtest_id", None)},
            ).warning("momentum_computation_failed", "Momentum computation failed, falling back to model score only", error=exc)
            return pd.Series(0.0, index=stocks)

    def _blend_momentum(self, score, ref_date):
        """融合模型分与动量因子：两者先做截面 z 标准化（clip ±3）再相加。"""
        if score is None or score.empty:
            return score
        if isinstance(score, pd.DataFrame):
            if score.shape[1] == 0:
                return score
            score = score.iloc[:, 0]
        if self.momentum_weight == 0:
            return score

        is_multi = isinstance(score.index, pd.MultiIndex)
        if is_multi and "instrument" in score.index.names:
            instruments = score.index.get_level_values("instrument")
        elif is_multi:
            instruments = score.index.get_level_values(-1)
        else:
            instruments = score.index
        stocks = list(dict.fromkeys(instruments))
        if len(stocks) <= 1:
            return score

        base = self._zscore_clip(score, limit=3.0)
        if base is None:
            return score

        momentum = self._compute_momentum(stocks, pd.Timestamp(ref_date))
        if is_multi:
            mom_aligned = pd.Series(
                momentum.reindex(instruments).fillna(0.0).to_numpy(),
                index=score.index,
            )
        else:
            mom_aligned = momentum.reindex(score.index).fillna(0.0)

        if (mom_aligned == 0).all():
            return score
        return base.add(mom_aligned * self.momentum_weight)

    def generate_trade_decision(self, execute_result=None):
        """在 TopK-Dropout / RankedTopk 选股前通过 _ScoreAdjustedSignal 注入动量融合。"""
        if self.rebalance_days > 1:
            try:
                from backend.services.engine.qlib_app.utils.recording_strategy import (
                    RedisRecordingStrategy,
                )

                trade_step = RedisRecordingStrategy._get_trade_step_safe(self) or 0
                if trade_step % self.rebalance_days != 0:
                    return TradeDecisionWO([], self)
            except Exception as e:
                StructuredTaskLogger(
                    logger,
                    "redis-momentum-strategy",
                    {"backtest_id": getattr(self, "backtest_id", None), "rebalance_days": self.rebalance_days},
                ).warning("rebalance_check_failed", "Error checking rebalance_days", error=e)

        t_start = None
        try:
            trade_step = self.trade_calendar.get_trade_step()
            t_start, _ = self.trade_calendar.get_step_time(trade_step)
        except Exception:
            t_start = None

        if t_start is None or self.momentum_weight == 0:
            return self._safe_generate_trade_decision(execute_result)

        from backend.services.engine.qlib_app.utils.recording_strategy import (
            _ScoreAdjustedSignal,
        )

        original_signal = self.signal
        self.signal = _ScoreAdjustedSignal(
            original_signal,
            self._blend_momentum,
            pd.Timestamp(t_start),
        )
        try:
            return self._safe_generate_trade_decision(execute_result)
        finally:
            self.signal = original_signal

    def generate_target_weight_position(self, score, current=None, trade_exchange=None, *args, **kwargs):
        """兼容保留：TopkDropout 系实际选股入口为 generate_trade_decision。"""
        if score is None or score.empty:
            return {}
        if isinstance(score, pd.DataFrame):
            score = score.iloc[:, 0]
        t_start = kwargs.get("trade_start_time") or kwargs.get("t_start")
        if t_start is not None:
            score = self._blend_momentum(score, pd.Timestamp(t_start))
        return super().generate_target_weight_position(score, current, trade_exchange, *args, **kwargs)


class RedisAdvancedAlphaStrategy(RedisTopkStrategy):
    """
    高级截面 Alpha 策略：结合了 TopK-Dropout 的低换手优势和分数权重的盈利能力。
    1. 继承 RedisTopkStrategy 获得 Redis 记录、动态风控及 TopK-Dropout 核心逻辑。
    2. 通过覆写 generate_target_weight_position，将等权替换为“分数加权 + 单票上限”。
    """

    def __init__(self, *args, **kwargs):
        # 提取高级参数
        self.max_weight = float(kwargs.pop("max_weight", 0.05))
        self.min_score = float(kwargs.pop("min_score", 0.0))
        # 调用父类初始化（它会处理 signal, topk, n_drop, rebalance_days 等）
        super().__init__(*args, **kwargs)
        StructuredTaskLogger(
            logger,
            "redis-advanced-alpha-strategy",
            {"backtest_id": getattr(self, "backtest_id", None), "max_weight": self.max_weight, "min_score": self.min_score},
        ).info("init", "RedisAdvancedAlphaStrategy initialized")

    def generate_target_weight_position(self, score, current=None, trade_exchange=None, *args, **kwargs):
        # 1. 前置过滤
        if score is None or score.empty:
            return {}

        # 确保 score 是 Series
        if isinstance(score, pd.DataFrame):
            if score.shape[1] > 0:
                score = score.iloc[:, 0]
            else:
                return {}

        # 仅保留大于阈值的正分
        score = score[score > self.min_score]
        if score.empty:
            return {}

        # 2. 调用父类的选股逻辑 (TopK-Dropout)
        # 该逻辑会结合 current 持仓计算出本次应持有的股票集合（等权形式）
        base_weights = super().generate_target_weight_position(score, current, trade_exchange, *args, **kwargs)
        if not base_weights:
            return {}

        # 3. 选股后的“分数权重”分配
        selected_sids = list(base_weights.keys())
        # 注意：selected_sids 中可能包含由于 Dropout 保留但当前无分数的标的，需稳健处理
        sub_score = score.reindex(selected_sids).fillna(score.min() if not score.empty else 0.0)

        # 计算原始权重
        total_score = sub_score.sum()
        if total_score <= 1e-9:
            return base_weights  # 如果总分为 0，回退到等权

        weights = sub_score / total_score

        # 4. 应用单票权重限制 (max_weight)
        if 0 < self.max_weight < 1.0:
            weights_series = pd.Series(weights)
            # 简单的迭代重分配逻辑
            for _ in range(10):
                over = weights_series > self.max_weight
                if not over.any():
                    break
                weights_series.loc[over] = self.max_weight
                remaining_sum = weights_series[~over].sum()
                if remaining_sum > 1e-9:
                    weights_series.loc[~over] = (
                        weights_series[~over] * (1.0 - weights_series[over].sum()) / remaining_sum
                    )
                else:
                    # 如果剩下全溢出了，只好强行截断后归一化
                    weights_series = weights_series / weights_series.sum()
                    break
            weights = weights_series.to_dict()

        return weights


class RedisLongShortTopkStrategy(DynamicRiskMixin, WeightStrategyBase, RedisLoggerMixin):
    """
    原生多空 TopK 策略。

    逻辑：
    1. 取预测分最高的 topk 只做多。
    2. 取预测分最低的 short_topk 只做空。
    3. 多头和空头分别按分数绝对值归一化，再映射到 long/short exposure。
    """

    def __init__(
        self,
        *args,
        topk=None,
        short_topk=None,
        min_score=0.0,
        max_weight=1.0,
        long_exposure=1.0,
        short_exposure=1.0,
        max_short_exposure=None,
        margin_stock_pool=None,
        **kwargs,
    ):
        self.topk = int(topk) if topk is not None else 50
        self.short_topk = int(short_topk) if short_topk is not None else self.topk
        self.min_score = float(min_score) if min_score is not None else 0.0
        self.max_weight = float(max_weight) if max_weight is not None else 1.0
        self.long_exposure = float(long_exposure) if long_exposure is not None else 1.0
        self.short_exposure = float(short_exposure) if short_exposure is not None else 1.0
        self.max_short_exposure = (
            float(max_short_exposure) if max_short_exposure is not None else None
        )
        self.margin_stock_pool = margin_stock_pool
        self.rebalance_days = int(kwargs.pop("rebalance_days", 1))

        self.init_redis(kwargs)
        self.init_dynamic_risk(kwargs)
        clean_kwargs = {k: v for k, v in kwargs.items() if k not in _OUR_KWARGS}
        strip_unsupported_kwargs(type(self), clean_kwargs, strategy_name="RedisLongShortTopkStrategy")
        super().__init__(*args, **clean_kwargs)

    def reset(self, *args, **kwargs):
        self._qm_trade_step_counter = 0
        self._initial_capital = None
        try:
            return super().reset(*args, **kwargs)
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise
            filtered = dict(kwargs)
            filtered.pop("level_infra", None)
            filtered.pop("common_infra", None)
            filtered.pop("trade_exchange", None)
            try:
                return super().reset(*args, **filtered)
            except TypeError:
                return super().reset()

    def _filter_tradeable_scores(
        self,
        score: pd.Series,
        exchange: Any,
        t_start: Any,
        t_end: Any,
        direction: int,
        side_label: str,
        limit: int | None = None,
    ) -> pd.Series:
        """过滤停牌/涨跌停/非两融标的；传入已排序候选与 limit 时自动补位至满额后提前停止。"""
        if score is None or score.empty:
            return score
        if limit is not None and limit <= 0:
            return pd.Series(dtype=float)

        filtered_index = []
        skipped_trade = 0
        skipped_margin = 0

        # 空头侧先加载两融标的池（仅在 SELL 方向触发一次）
        margin_set: set[str] | None = None
        if direction == Order.SELL and t_start is not None:
            try:
                trade_date = pd.Timestamp(t_start)
                margin_set = get_margin_eligible_set(trade_date, pool_name=self.margin_stock_pool)
            except Exception as e:
                StructuredTaskLogger(
                    logger,
                    "redis-long-short-topk",
                    {"backtest_id": getattr(self, "backtest_id", None)},
                ).warning("margin_pool_error", "获取两融标的池异常，空头侧不受限", error=e)

        for sid in score.index:
            # 空头侧：必须是当日可融券标的（先做 O(1) 集合过滤，减少交易所查询）
            if direction == Order.SELL and margin_set is not None and str(sid).lower() not in margin_set:
                skipped_margin += 1
                continue

            if exchange is not None and t_start is not None:
                try:
                    if exchange.check_stock_suspended(sid, t_start, t_end):
                        skipped_trade += 1
                        continue
                    if exchange.check_stock_limit(sid, t_start, t_end, direction=direction):
                        skipped_trade += 1
                        continue
                except Exception:
                    pass

            filtered_index.append(sid)
            if limit is not None and len(filtered_index) >= limit:
                break

        if skipped_trade:
            StructuredTaskLogger(
                logger,
                "redis-long-short-topk",
                {"backtest_id": getattr(self, "backtest_id", None)},
            ).info(
                "side_filter",
                "剔除停牌/涨跌停标的",
                trade_date=str(pd.Timestamp(t_start).date()),
                side=side_label,
                skipped=skipped_trade,
            )
        if skipped_margin:
            StructuredTaskLogger(
                logger,
                "redis-long-short-topk",
                {"backtest_id": getattr(self, "backtest_id", None)},
            ).info(
                "margin_filter",
                "剔除非两融标的",
                trade_date=str(pd.Timestamp(t_start).date()),
                side=side_label,
                skipped=skipped_margin,
            )
        return score.loc[filtered_index]

    def _build_side_weights(self, scores: pd.Series, target_exposure: float) -> pd.Series:
        if scores is None or scores.empty or target_exposure <= 0:
            return pd.Series(dtype=float)

        # 防御性去重：同一股票若出现多次，保留首个（最高分）
        if not scores.index.is_unique:
            scores = scores[~scores.index.duplicated(keep="first")]

        abs_scores = scores.abs().astype(float)
        total = abs_scores.sum()
        if total <= 0:
            return pd.Series(dtype=float)

        if self.max_weight is None or self.max_weight <= 0:
            return (abs_scores / total * target_exposure).astype(float)

        cap = min(float(self.max_weight), float(target_exposure))
        weights = pd.Series(0.0, index=abs_scores.index, dtype=float)
        remaining = abs_scores.copy()
        remaining_exposure = float(target_exposure)

        while not remaining.empty and remaining_exposure > 1e-12:
            scaled = remaining / remaining.sum() * remaining_exposure
            over = scaled > cap
            if not over.any():
                weights.loc[remaining.index] = scaled.astype(float)
                break

            weights.loc[scaled[over].index] = cap
            remaining_exposure = max(0.0, float(target_exposure) - float(weights.sum()))
            remaining = remaining.loc[~over]
            if remaining.sum() <= 0:
                break

        return weights[weights > 0]

    def generate_target_weight_position(self, score, current=None, trade_exchange=None, *args, **kwargs):
        if current is None and args:
            current = args[0]
        if trade_exchange is None and len(args) > 1:
            trade_exchange = args[1]
        if score is None or len(score) == 0:
            return {}

        if isinstance(score, pd.DataFrame):
            if score.shape[1] == 0:
                return {}
            score = score.iloc[:, 0]

        score = score.dropna()
        if score.empty:
            return {}

        # 防御性去重：确保索引唯一，避免后续 reindex 报错
        if not score.index.is_unique:
            score = score[~score.index.duplicated(keep="first")]

        threshold = abs(float(self.min_score or 0.0))
        long_candidates = score[score > threshold].sort_values(ascending=False)
        short_candidates = (
            score[score < -threshold].sort_values(ascending=True)
            if self.short_topk > 0
            else pd.Series(dtype=float)
        )

        exchange = trade_exchange or getattr(self, "trade_exchange", None)
        t_start = kwargs.get("trade_start_time") or kwargs.get("t_start")
        t_end = kwargs.get("trade_end_time") or kwargs.get("t_end") or t_start

        # 先按可交易性（停牌/涨跌停）和两融标的池过滤，再补位取满 topk / short_topk
        long_scores = self._filter_tradeable_scores(
            long_candidates,
            exchange,
            t_start,
            t_end,
            Order.BUY,
            "多头",
            limit=self.topk if self.topk > 0 else None,
        )
        short_scores = self._filter_tradeable_scores(
            short_candidates,
            exchange,
            t_start,
            t_end,
            Order.SELL,
            "空头",
            limit=self.short_topk if self.short_topk > 0 else 0,
        )

        # --- 多空敞口与总杠杆约束 ---
        # Qlib 下单层已按实时净值 current.calculate_value() 换算股数，
        # 这里不再用 current_equity / initial_capital 做二次缩放，避免亏损时单边砍空头破坏市场中性。
        actual_long_exposure = max(0.0, float(self.long_exposure))
        actual_short_exposure = max(0.0, float(self.short_exposure))
        if self.max_short_exposure is not None:
            actual_short_exposure = min(actual_short_exposure, max(0.0, float(self.max_short_exposure)))

        # 全局总杠杆约束：多空两侧等比缩放，严格保持多空敞口比例不变
        max_total_leverage = float(getattr(self, "max_leverage", 2.0) or 2.0)
        total_exposure = actual_long_exposure + actual_short_exposure
        if max_total_leverage > 0 and total_exposure > max_total_leverage:
            scale = max_total_leverage / total_exposure
            actual_long_exposure *= scale
            actual_short_exposure *= scale

        StructuredTaskLogger(
            logger,
            "redis-long-short-topk",
            {"backtest_id": getattr(self, "backtest_id", None)},
        ).info(
            "exposure",
            "多空敞口计算完成",
            long_count=len(long_scores),
            short_count=len(short_scores),
            long_exposure=f"{actual_long_exposure:.2f}",
            short_exposure=f"{actual_short_exposure:.2f}",
            max_leverage=f"{max_total_leverage:.2f}",
        )

        # 5. 多空股票池重叠去重：同一标的不得同时出现在两侧
        overlap = set(long_scores.index) & set(short_scores.index)
        if overlap:
            for stock in overlap:
                long_val = long_scores.get(stock, 0.0)
                short_val = abs(short_scores.get(stock, 0.0))
                if long_val >= short_val:
                    short_scores = short_scores.drop(stock)
                else:
                    long_scores = long_scores.drop(stock)
            StructuredTaskLogger(
                logger,
                "redis-long-short-topk",
                {"backtest_id": getattr(self, "backtest_id", None)},
            ).info("overlap_removed", "去除多空重叠标的", count=len(overlap))

        long_weights = self._build_side_weights(long_scores, actual_long_exposure)
        short_weights = -self._build_side_weights(short_scores, actual_short_exposure)

        combined = pd.concat([long_weights, short_weights])
        if combined.empty:
            return {}
        return combined.to_dict()

    def _safe_generate_trade_decision(self, execute_result=None):
        """安全地生成交易决策，处理 get_deal_price 返回 None 的情况。"""
        try:
            return super().generate_trade_decision(execute_result)
        except TypeError as e:
            if "unsupported operand type(s) for /: 'float' and 'NoneType'" in str(e):
                StructuredTaskLogger(
                    logger,
                    "redis-long-short-topk",
                    {"backtest_id": getattr(self, "backtest_id", None)},
                ).warning("skip_trade_no_price", "Skip trade due to missing price data")
                return TradeDecisionWO([], self)
            raise

    def generate_trade_decision(self, execute_result=None):
        if not self._should_rebalance(self.rebalance_days):
            return TradeDecisionWO([], self)
        return self._safe_generate_trade_decision(execute_result)

    def post_exe_step(self, execute_result=None):
        self.log_progress()
        self.log_executed_trades(execute_result)


class RedisSectorRotationStrategy(DynamicRiskMixin, RankedTopkStrategy, RedisLoggerMixin):
    """
    行业轮动策略 (Sector Rotation)
    逻辑：
    1. 获取当前股票池中所有股票的行业分类。
    2. 计算各行业过去 N 天的平均累计收益（动量）。
    3. 选出 Top K 个强势行业。
    4. 仅保留属于这些强势行业的候选股票，再进行 TopK 选股。
    """

    def __init__(self, *args, **kwargs):
        self.init_redis(kwargs)
        self.init_dynamic_risk(kwargs)

        self.topk_sectors = int(kwargs.pop("topk_sectors", 5))
        self.lookback_days = int(kwargs.pop("lookback_days", 20))

        # 信号兼容处理：与 RedisRecordingStrategy、RedisWeightStrategy 保持一致。
        # RedisSectorRotationStrategy 继承 TopkDropoutStrategy，
        # qlib create_signal_from() 不接受 dict 类型，必须在此处提前实例化。
        if "signal" in kwargs:
            sig = kwargs["signal"]
            if isinstance(sig, dict) and "class" in sig:
                from qlib.utils import init_instance_by_config

                _log = StructuredTaskLogger(
                    logger,
                    "redis-sector-rotation",
                    {"backtest_id": getattr(self, "backtest_id", None)},
                )
                try:
                    kwargs["signal"] = init_instance_by_config(sig)
                    _log.info(
                        "signal_instantiated",
                        "RedisSectorRotationStrategy: signal dict 已实例化",
                        signal_class=sig.get("class"),
                    )
                except Exception as e:
                    _log.error(
                        "signal_instantiate_failed",
                        "RedisSectorRotationStrategy: signal 实例化失败，移除 signal 参数",
                        signal_class=sig.get("class"),
                        error=str(e),
                    )
                    kwargs.pop("signal", None)

        for k in _OUR_KWARGS:
            kwargs.pop(k, None)
        strip_unsupported_kwargs(type(self), kwargs, strategy_name="RedisSectorRotationStrategy")
        super().__init__(*args, **kwargs)

    def generate_trade_decision(self, execute_result=None):
        return super().generate_trade_decision(execute_result)

    def _get_sector_momentum(self, trade_date) -> list[str]:
        """计算强势行业列表"""
        try:
            # 1. 获取全市场行业数据 (假设字段名为 'industry' 或 'sector')
            # 注意：实际字段名取决于数据源 (Alpha360/Alpha158 通常不含行业，需额外数据)
            # 这里做一个容错：如果取不到行业，返回 None，策略退化为普通 TopK
            instruments = D.instruments("csi300")  # 默认用 CSI300 样本计算行业动量  # noqa: F841
            end_time = trade_date.strftime("%Y-%m-%d")  # noqa: F841
            start_time = (trade_date - pd.Timedelta(days=self.lookback_days * 2)).strftime("%Y-%m-%d")  # noqa: F841

            # 尝试获取行业分类 (CSSws1 是申万一级行业常用名)
            # 如果没有，尝试 'industry'
            fields = ["$close", "$factor.industry"]  # noqa: F841
            # 注意：$factor.industry 这种写法取决于 dataset 构建

            # 由于无法确定具体字段，且 D.features 可能很慢。
            # 如果没有行业数据，我们 log warning 并跳过
            return None
        except Exception:
            return None


class RedisStopLossStrategy(DynamicRiskMixin, RankedTopkStrategy, RedisLoggerMixin):
    """
    止损止盈策略 (Stop Loss / Take Profit)
    逻辑：
    1. 在内存中维护每个股票的持仓成本 (avg_price)。
    2. 每日盘前用 T-1 收盘价检查 (price_T-1 - avg_price) / avg_price。
    3. 若低于 stop_loss 或高于 take_profit，生成 T 日开盘执行的强制卖单。
    4. 正常的 TopK 调仓逻辑叠加在止损逻辑之后 (即止损优先)。
    无前视约束：绝不能用 T 日收盘价判断 + T 日开盘价成交（报告 3183b3d5
    的 1696%→523% 未来函数即源于此）。
    """

    def __init__(self, *args, **kwargs):
        self.init_redis(kwargs)
        self.init_dynamic_risk(kwargs)
        self.rebalance_days = int(kwargs.pop("rebalance_days", 1))
        self.stop_loss = float(kwargs.pop("stop_loss", -0.08))
        self.take_profit = float(kwargs.pop("take_profit", 0.15))
        self.holding_cost = {}
        for k in _OUR_KWARGS:
            kwargs.pop(k, None)
        # 安全兜底：移除所有 Qlib BaseStrategy 不认识的剩余参数，避免意外传递
        strip_unsupported_kwargs(type(self), kwargs, strategy_name="RedisStopLossStrategy")
        # 全局规则：选股时剔除涨停/跌停/停牌股
        kwargs.setdefault("only_tradable", True)
        super().__init__(*args, **kwargs)

    def generate_trade_decision(self, execute_result=None):
        # 1. 更新持仓成本 (利用上一步的执行结果)
        # execute_result 结构: [(Order, trade_val, trade_cost, trade_price), ...]
        if execute_result:
            for item in execute_result:
                if not item:
                    continue
                order, _, _, trade_price = item
                if order.deal_amount > 0:
                    stock = str(order.stock_id)
                    if order.direction == OrderDir.BUY:
                        # 简化处理：每次买入都更新为最新成交价 (或者可以使用移动平均)
                        # 为了严格止损，这里使用"最后一次买入价"作为基准可能更敏感，
                        # 但"平均成本"更符合会计逻辑。这里暂用最新买入价 (Last Buy Price)。
                        self.holding_cost[stock] = trade_price
                    elif order.direction == OrderDir.SELL:
                        # 卖出不更新成本，除非清仓
                        # 如果需要判断是否清仓，需要访问 Current Position。
                        pass

        # 2. 获取当前持仓和价格
        # Qlib 的 self.trade_position 本身就是一个 Position 对象，不需要调用 get_current_position()
        current_position = getattr(self, "trade_position", None)
        if current_position is None:
            return TradeDecisionWO([], self)

        current_stocks = current_position.get_stock_list()

        # 获取当前时间（无前视：信号只能用 T-1 收盘，T 开盘执行）
        # qlib 在 T 日盘前调用本方法，订单按 T 日 open 成交，因此 D.features
        # 绝不能读 trade_date 当天 close（15:00 才可见），必须读上一 bar。
        signal_date = None
        if hasattr(self.trade_calendar, "get_step_time"):
            trade_step = self.trade_calendar.get_trade_step()
            trade_date, _ = self.trade_calendar.get_step_time(trade_step)
            try:
                prev_time, _ = self.trade_calendar.get_step_time(trade_step, shift=1)
            except Exception:
                prev_time = None
            if prev_time is not None:
                # step=0 时 prev 可能回绕到未来/等于当前，必须丢弃
                if pd.Timestamp(prev_time) < pd.Timestamp(trade_date):
                    signal_date = pd.Timestamp(prev_time)
        else:
            trade_step = getattr(self, "trade_step", 0)
            trade_date = self.trade_calendar[trade_step]
            if trade_step > 0:
                try:
                    signal_date = pd.Timestamp(self.trade_calendar[trade_step - 1])
                except Exception:
                    signal_date = None

        # 强制止损列表
        force_sell_stocks = set()

        # 首个 bar 无 T-1 可用：跳过止损判断，只走正常 TopK（持仓为空，无影响）
        if current_stocks and signal_date is not None:
            try:
                # 批量获取上一交易日收盘价（T-1，盘前已知）
                current_prices = D.features(
                    current_stocks,
                    ["$close"],
                    start_time=signal_date.strftime("%Y-%m-%d"),
                    end_time=signal_date.strftime("%Y-%m-%d"),
                )
                if current_prices is not None and not current_prices.empty:
                    # current_prices index: (instrument, date)
                    for stock in current_stocks:
                        try:
                            # 查找该股票的最新价格
                            # 安全获取：先看该股票是否在 dataframe index level 0
                            if stock not in current_prices.index.get_level_values("instrument"):
                                continue

                            price = current_prices.xs(stock, level="instrument")["$close"].iloc[-1]
                            cost = self.holding_cost.get(stock)

                            if cost and cost > 0:
                                ret = (price - cost) / cost
                                if ret <= self.stop_loss:
                                    StructuredTaskLogger(
                                        logger,
                                        "redis-stop-loss",
                                        {"backtest_id": getattr(self, "backtest_id", None)},
                                    ).info(
                                        "stop_loss_triggered",
                                        "Stop loss triggered",
                                        stock=stock,
                                        return_rate=f"{ret:.2%}",
                                        price=price,
                                        cost=cost,
                                    )
                                    force_sell_stocks.add(stock)
                                    # 止损后清除成本记录，防止反复触发（虽然 generate_trade_decision 卖出后仓位也没了）
                                    # 但在卖出执行前，保持记录
                                elif ret >= self.take_profit:
                                    StructuredTaskLogger(
                                        logger,
                                        "redis-stop-loss",
                                        {"backtest_id": getattr(self, "backtest_id", None)},
                                    ).info(
                                        "take_profit_triggered",
                                        "Take profit triggered",
                                        stock=stock,
                                        return_rate=f"{ret:.2%}",
                                        price=price,
                                        cost=cost,
                                    )
                                    force_sell_stocks.add(stock)
                        except Exception:
                            continue
            except Exception as e:
                StructuredTaskLogger(
                    logger,
                    "redis-stop-loss",
                    {"backtest_id": getattr(self, "backtest_id", None)},
                ).warning("check_failed", "StopLoss check failed", error=e)

        # 3. 选股只在调仓日执行，前面的止损止盈仍逐日检查。
        decision = (
            super().generate_trade_decision(execute_result)
            if self._should_rebalance(self.rebalance_days)
            else TradeDecisionWO([], self)
        )

        # 4. 注入强制卖出单
        if force_sell_stocks:
            new_orders = []
            # 保留原有的非卖出单，或者根据逻辑调整
            # 简单逻辑：如果原决策里有买入这些股票的，取消买入；
            # 额外添加卖出这些股票的订单 (Sell All)

            # 首先处理原决策
            # decision 可能是 TradeDecisionWO (list of orders)
            original_orders = decision.get_decision()

            for order in original_orders:
                stock = str(order.stock_id)
                if stock in force_sell_stocks:
                    # 如果原计划是买入止损股，取消买入
                    if order.direction == OrderDir.BUY:
                        continue
                    # 如果原计划已经是卖出，保留（或者检查数量是否足够全卖）
                    new_orders.append(order)
                else:
                    new_orders.append(order)

            # 添加强制卖出单 (Target 0)
            # TopKDropout 也就是 Target 模式，但它生成的 Order 已经是具体的 Buy/Sell amount
            # 我们最好生成 "Target 0" 的 Order。
            # 但 Order 对象通常是 amount 模式。

            for stock in force_sell_stocks:
                # 检查 new_orders 里是否已经有该股票的卖单
                has_sell = any(str(o.stock_id) == stock and o.direction == OrderDir.SELL for o in new_orders)
                if not has_sell:
                    # 构造全卖单
                    # 需要知道持仓数量
                    amount = current_position.get_stock_amount(stock)
                    if amount > 0:
                        new_orders.append(
                            Order(
                                stock_id=stock,
                                amount=amount,
                                direction=OrderDir.SELL,
                                start_time=trade_date,
                                end_time=trade_date,
                            )
                        )
                        # 清除成本记录
                        self.holding_cost.pop(stock, None)

            # 替换决策列表
            # TradeDecisionWO 只需要 list[Order]
            decision = TradeDecisionWO(new_orders, self)

        return decision

    def post_exe_step(self, execute_result=None):
        self.log_progress()
        self.log_executed_trades(execute_result)


class RedisCrashBuyDipStrategy(DynamicRiskMixin, WeightStrategyBase, RedisLoggerMixin):
    """
    大盘暴跌抄底策略 (Crash Buy-the-Dip)

    基于 WeightStrategyBase，通过 generate_target_weight_position 返回目标权重。
    """

    def __init__(self, *args, **kwargs):
        self.init_redis(kwargs)
        self.init_dynamic_risk(kwargs)

        self.crash_threshold_points = float(kwargs.pop("crash_threshold_points", 100))
        self.crash_threshold_pct = float(kwargs.pop("crash_threshold_pct", 0.025))
        self.top_k = int(kwargs.pop("top_k", 5))
        self.hold_days = int(kwargs.pop("hold_days", 5))
        self.take_profit = float(kwargs.pop("take_profit", 0.08))
        self.stop_loss = float(kwargs.pop("stop_loss", -0.05))
        self.max_wait_days = int(kwargs.pop("max_wait_days", 3))
        self.min_oversold_margin = float(kwargs.pop("min_oversold_margin", 0.01))
        # index_scale=1 时 crash_threshold_points 的单位是「指数点」：
        # 100 点 ≈ 沪深 300 的 2.5%~3%，与 crash_threshold_pct 量级一致。
        # 历史默认值 1000 会把阈值放大约 1000 倍（-0.1 点即触发），等于每个下跌日都算暴跌。
        self.index_scale = float(kwargs.pop("index_scale", 1.0))
        self.benchmark = kwargs.pop("benchmark", "000300.SH")
        self.trend_window = int(kwargs.pop("trend_window", 20))
        self.ma_fast = int(kwargs.pop("ma_fast", 5))
        self.ma_slow = int(kwargs.pop("ma_slow", 20))
        self.vol_lookback = int(kwargs.pop("vol_lookback", 10))
        self.rebalance_days = int(kwargs.pop("rebalance_days", 1))

        for k in list(kwargs.keys()):
            if k in _OUR_KWARGS or k == "rebalance_days":
                kwargs.pop(k, None)

        self._crash_dates: set = set()
        self._crash_info: dict = {}
        self._factor_df: pd.DataFrame | None = None
        self._all_dates: list = []
        self._date_index: dict = {}
        self._instruments: list = []
        self._entered_crashes: set = set()
        self._positions: dict = {}
        self._initialized = False

        super().__init__(*args, **kwargs)

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        # 交易日历要从 TradeCalendarManager 取：它覆盖回测区间。
        # 注意 get_all_time() 只返回 (start_time, end_time) 两个端点，不是日历本身，
        # 所以按 trade_len 逐步取 get_step_time()；再退回 _calendar 切片 / exchange。
        cal = None
        tc = getattr(self, "trade_calendar", None)
        if tc is not None and hasattr(tc, "get_step_time") and hasattr(tc, "get_trade_len"):
            try:
                cal = [tc.get_step_time(step)[0] for step in range(tc.get_trade_len())]
            except Exception:  # noqa: BLE001 - 取不到再退回下面的候选
                cal = None
        if cal is None and tc is not None and hasattr(tc, "_calendar"):
            try:
                cal = list(tc._calendar[tc.start_index : tc.end_index + 1])
            except Exception:  # noqa: BLE001
                cal = None
        if cal is None:
            cal = getattr(getattr(self, "trade_exchange", None), "_trade_calendar", None)
        if cal is None:
            return
        self._all_dates = [pd.Timestamp(d) for d in cal]
        if not self._all_dates:
            return
        self._date_index = {d: i for i, d in enumerate(self._all_dates)}

        start_str = self._all_dates[0].strftime("%Y-%m-%d")
        end_str = self._all_dates[-1].strftime("%Y-%m-%d")

        try:
            # qlib 的 D.instruments() 返回的是「市场配置 dict」（{'market': ..., 'filter_pipe': ...}），
            # 直接 list() 只会拿到 ['market', 'filter_pipe'] 两个字符串，随后 D.features 必然抛错，
            # 又被下面的 except 吞掉 → _factor_df 永远为 None → 策略从不买入（实测 as41 全年 0 笔）。
            # 必须经 D.list_instruments(..., as_list=True) 取真实代码列表。
            instrument_cfg = D.instruments("csi300")
            self._instruments = list(
                D.list_instruments(
                    instrument_cfg, start_time=start_str, end_time=end_str, as_list=True
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("crash-buy-dip: 加载 csi300 成分股失败，策略不会交易: %s", exc)
            return

        try:
            idx = D.features([_qlib_benchmark(self.benchmark)], ["$close", "$change"], start_time=start_str, end_time=end_str).copy()
            # 指数在 qlib cn_data 里 $change 常常是 NaN（实测 SH000300 2024 全年 NaN），
            # 只看 $change 会让「暴跌」判断永不触发；用收盘价自算涨跌幅兜底。
            pct_change = idx["$change"].where(idx["$change"].notna(), idx["$close"].pct_change())
            idx["point_change"] = idx["$close"].diff() * self.index_scale
            crash_mask = (idx["point_change"] < -self.crash_threshold_points) | (
                pct_change < -self.crash_threshold_pct
            )
            for ridx, row in idx[crash_mask].iterrows():
                dt = pd.Timestamp(ridx[1]) if isinstance(ridx, tuple) else pd.Timestamp(ridx)
                self._crash_dates.add(dt)
                self._crash_info[dt] = {
                    "point_change": float(row["point_change"]),
                    "pct_change": float(pct_change.loc[ridx]),
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning("crash-buy-dip: 计算暴跌日失败，策略不会交易: %s", exc)

        if self._crash_dates:
            try:
                df = D.features(self._instruments, ["$close", "$open", "$high", "$low", "$volume", "$change"], start_time=start_str, end_time=end_str)
                if df is not None and not df.empty:
                    for w in [5, 10, self.trend_window, 30]:
                        df[f"ROC{w}"] = df.groupby(level="instrument")["$close"].pct_change(w)
                    df[f"MA{self.ma_fast}"] = df.groupby(level="instrument")["$close"].transform(lambda x: x.rolling(self.ma_fast).mean())
                    df[f"MA{self.ma_slow}"] = df.groupby(level="instrument")["$close"].transform(lambda x: x.rolling(self.ma_slow).mean())
                    df[f"VMA{self.vol_lookback}"] = df.groupby(level="instrument")["$volume"].transform(lambda x: x.rolling(self.vol_lookback).mean())
                    df["VOL_RATIO"] = df["$volume"] / (df[f"VMA{self.vol_lookback}"] + 1e-8)
                    df["KMID"] = (df["$close"] - df["$open"]) / (df["$open"] + 1e-8)
                    df["LOWER_SHADOW"] = (pd.concat([df["$close"], df["$open"]], axis=1).max(axis=1) - df["$low"]) / (df["$low"] + 1e-8)
                    self._factor_df = df
            except Exception:
                pass
        self._initialized = True

    def _find_oversold(self, crash_date, idx_pct):
        if self._factor_df is None or self._factor_df.empty:
            return []
        try:
            dd = self._factor_df.xs(crash_date, level=1)
        except KeyError:
            return []
        if dd.empty:
            return []
        mask = (dd.get(f"ROC{self.trend_window}", pd.Series(dtype=float)) > 0) & \
               (dd.get(f"MA{self.ma_fast}", pd.Series(dtype=float)) > dd.get(f"MA{self.ma_slow}", pd.Series(dtype=float))) & \
               (dd["$change"] > -0.095) & (dd["$change"] < 0.095) & \
               (dd["$change"] < idx_pct - self.min_oversold_margin) & \
               (dd.get("VOL_RATIO", pd.Series(dtype=float)) > 0.5)
        cands = dd[mask].copy()
        if cands.empty:
            return []
        for cn, expr in [("oversold_degree", cands["$change"] - idx_pct), ("trend_strength", cands.get(f"ROC{self.trend_window}", pd.Series(0.0, index=cands.index))), ("volume_spike", cands.get("VOL_RATIO", pd.Series(1.0, index=cands.index)))]:
            cands[cn] = expr
            s = cands[cn].std()
            cands[f"{cn}_n"] = (cands[cn] - cands[cn].mean()) / (s + 1e-8) if s > 0 else 0.0
        cands["score"] = 0.5 * cands["oversold_degree_n"] + 0.3 * cands["trend_strength_n"] + 0.2 * cands["volume_spike_n"]
        cands = cands.sort_values("score", ascending=False)
        out = []
        for _, row in cands.head(self.top_k).iterrows():
            sym = row.name[0] if isinstance(row.name, tuple) else row.name
            out.append({"stock": sym, "score": float(row["score"])})
        return out

    def _index_of(self, date):
        return self._date_index.get(pd.Timestamp(date))

    def _prev_trade_date(self, date):
        idx = self._index_of(date)
        if idx is None or idx == 0:
            return None
        return self._all_dates[idx - 1]

    def _recent_crash_date(self, prev):
        """prev 往前 max_wait_days 个交易日内最近的暴跌日（没有则 None）。"""
        idx = self._index_of(prev)
        if idx is None:
            return None
        for back in range(0, self.max_wait_days + 1):
            pos = idx - back
            if pos < 0:
                break
            if self._all_dates[pos] in self._crash_dates:
                return self._all_dates[pos]
        return None

    def _get_trade_date(self, trade_start_time=None):
        """当前决策日（= 订单执行日）。

        qlib 的 WeightStrategyBase 调 generate_target_weight_position 时传的是
        trade_start_time/trade_end_time；旧实现读 self.trade_step，而这个版本的
        qlib 策略实例上根本没有该属性（实测 trade_step=MISSING）→ 永远返回 None，
        策略一笔都不成交。这里优先用入参，其次走 TradeCalendarManager。
        """
        if trade_start_time is not None:
            return pd.Timestamp(trade_start_time)
        tc = getattr(self, "trade_calendar", None)
        if tc is not None and hasattr(tc, "get_step_time"):
            try:
                return pd.Timestamp(tc.get_step_time(tc.get_trade_step())[0])
            except Exception:  # noqa: BLE001
                return None
        return None

    def generate_target_weight_position(
        self,
        score=None,
        current=None,
        trade_exchange=None,
        trade_start_time=None,
        trade_end_time=None,
        *args,
        **kwargs,
    ):
        """生成目标权重。

        时序约定（与平台回测链路一致：T-1 收盘信号 → T 日开盘成交）：
        本函数在 T 日开盘前调用，因此**只读 T-1 日（prev）为止的数据**，选出的票在
        T 日开盘买入。旧实现用 T 日自己的收盘数据选股、并依赖不存在的 self.trade_step，
        结果全年 0 笔成交（回归测试见 test_crash_buy_dip_enters_after_crash_without_lookahead）。

        返回值语义（qlib WeightStrategyBase + OrderGenWOInteract）：
        - None           → 不产生任何委托，维持现有持仓；
        - {}             → 目标持仓为空 → 清仓；
        - {stock: weight} → 目标权重。
        """
        self._ensure_initialized()
        td = self._get_trade_date(trade_start_time)
        if td is None or not self._all_dates:
            return None
        prev = self._prev_trade_date(td)
        if prev is None or self._factor_df is None or self._factor_df.empty:
            return None

        # 1) 更新持仓：持有到期或触发止盈/止损（用 prev 收盘价估值，无未来信息）
        for stock in list(self._positions.keys()):
            info = self._positions[stock]
            bi = self._index_of(info.get("buy_date"))
            ti = self._index_of(td)
            if bi is not None and ti is not None and ti >= bi + self.hold_days:
                self._positions.pop(stock)
                continue
            try:
                cp = float(self._factor_df.loc[(stock, prev), "$close"])
            except KeyError:
                continue
            buy_price = float(info.get("buy_price") or 0.0)
            if buy_price > 0:
                ret = cp / buy_price - 1.0
                if ret >= self.take_profit or ret <= self.stop_loss:
                    self._positions.pop(stock)

        # 2) 暴跌抄底：prev 落在某次暴跌的等待窗口内，且该次暴跌尚未建仓
        crash_ref = self._recent_crash_date(prev)
        if crash_ref is not None and crash_ref not in self._entered_crashes:
            cands = self._find_oversold(
                crash_ref, self._crash_info.get(crash_ref, {}).get("pct_change", 0.0)
            )
            added = False
            for cand in cands:
                stock = cand["stock"]
                if stock in self._positions:
                    continue
                try:
                    row = self._factor_df.loc[(stock, prev), :]
                    buy_price = float(row["$close"])
                except (KeyError, TypeError, ValueError):
                    continue
                # 入场确认：prev 没有继续大跌，或留下下影线（都是 prev 已收盘的信息）
                if not (
                    row["$change"] > -0.01
                    or (row.get("KMID", 0.0) > 0 and row.get("LOWER_SHADOW", 0.0) > 0.01)
                ):
                    continue
                self._positions[stock] = {
                    "buy_date": td,
                    "buy_price": buy_price,
                    "crash_date": crash_ref,
                }
                added = True
            if added:
                self._entered_crashes.add(crash_ref)

        # 3) 目标持仓与当前持仓一致时不产生委托（返回 None；返回 {} 会被当成清仓）
        desired = set(self._positions.keys())
        actual = set(current.get_stock_list()) if current is not None else set()
        if desired == actual:
            return None
        if not desired:
            return {}
        weight = 1.0 / len(desired)
        return dict.fromkeys(desired, weight)

    def reset(self, *args, **kwargs):
        self._positions.clear()
        self._entered_crashes.clear()
        self._qm_trade_step_counter = 0
        try:
            return super().reset(*args, **kwargs)
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise
            filtered = dict(kwargs)
            filtered.pop("level_infra", None)
            filtered.pop("common_infra", None)
            filtered.pop("trade_exchange", None)
            try:
                return super().reset(*args, **filtered)
            except TypeError:
                return super().reset()

    def post_exe_step(self, execute_result=None):
        self.log_progress()
        self.log_executed_trades(execute_result)
