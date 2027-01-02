"""Event-driven PandasEngine for bounded A-share backtests."""

from __future__ import annotations

import inspect
import math
import os
import time
from dataclasses import asdict, dataclass
from datetime import date
from types import MappingProxyType
from typing import Any

import pandas as pd

from backend.shared.stock_utils import StockCodeUtil
from backend.shared.strategy_runtime.protocol import ProtocolKind
from backend.shared.strategy_runtime.targets import (
    TargetBook,
    TargetWeight,
    TargetWeightError,
    target_book_to_intents,
    validate_target_frame,
)
from backend.shared.strategy_runtime.intent import OrderIntent

from ..runner.progress import Phase, ProgressPublisher
from ..runner.result_collector import RunResult
from ..sdk.bar import Bar
from ..sdk.context import Context
from .broker import BacktestBroker


@dataclass(frozen=True, slots=True)
class MarketSlice:
    """Read-only view of signal-side data available on one trading day."""

    signal_date: pd.Timestamp
    universe: tuple[str, ...]
    calendar: tuple[pd.Timestamp, ...]
    _provider: Any

    @property
    def bars(self) -> pd.DataFrame:
        return self._provider.snapshot(
            date=self.signal_date, symbols=list(self.universe)
        ).copy(deep=True)

    def history(
        self,
        symbol: str,
        n: int = 20,
        field: str = "close",
        fields: list[str] | tuple[str, ...] | None = None,
    ) -> pd.Series | pd.DataFrame:
        return self._provider.history(
            symbol=symbol,
            n=n,
            field=field,
            fields=fields,
            today=self.signal_date,
        )

    def financial(
        self,
        symbol: str,
        statement: str = "income",
        fields: list[str] | tuple[str, ...] | None = None,
    ) -> pd.DataFrame:
        return self._provider.financial(
            symbol,
            statement,
            fields=fields,
            today=self.signal_date,
        )

    def dataset(
        self,
        name: str,
        fields: list[str] | tuple[str, ...],
        *,
        symbols: list[str] | tuple[str, ...] | None = None,
        start: date | pd.Timestamp | None = None,
        end: date | pd.Timestamp | None = None,
    ) -> pd.DataFrame:
        """Read registered level-2 fields from any level-1 QuantDB dataset as of ``signal_date``."""
        return self._provider.dataset(
            name,
            fields,
            today=self.signal_date,
            symbols=list(symbols) if symbols is not None else list(self.universe),
            start=start,
            end=end,
        ).copy(deep=True)

    def factors(
        self, fields: list[str] | tuple[str, ...], source: str = "l1"
    ) -> pd.DataFrame:
        return self._provider.factors(
            fields, today=self.signal_date.date(), source=source
        )


class DailyTickContext:
    """Compatibility adapter for legacy hosted ``on_tick`` strategies."""

    _ADAPTER_FIELDS = frozenset(
        {
            "_ctx",
            "_provider",
            "_today",
            "_fills",
            "_history_limit",
            "state",
            "trade_date",
            "signal_date",
            "current_time",
        }
    )

    def __init__(
        self,
        ctx: Context,
        provider: Any,
        today: pd.Timestamp,
        fills: list[dict[str, Any]],
        history_limit: int,
    ) -> None:
        self._ctx = ctx
        self._provider = provider
        self._today = today
        self._fills = fills
        self._history_limit = history_limit
        self.state: dict[str, Any] = getattr(ctx, "_daily_tick_state", {})
        object.__setattr__(ctx, "_daily_tick_state", self.state)
        self.trade_date = today.strftime("%Y-%m-%d")
        self.signal_date = self.trade_date
        self.current_time = f"{self.trade_date}T15:00:00+08:00"

    def __setattr__(self, name: str, value: Any) -> None:
        if name in self._ADAPTER_FIELDS or "_ctx" not in self.__dict__:
            object.__setattr__(self, name, value)
        else:
            setattr(self._ctx, name, value)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ctx, name)

    def get_quote(self, symbol: str) -> dict[str, Any] | None:
        bar = self._provider.execution_bar(symbol, self._today.date())
        if bar is None:
            return None
        return {
            "symbol": bar.symbol,
            "price": float(bar.close),
            "open": float(bar.open),
            "high": float(bar.high),
            "low": float(bar.low),
            "close": float(bar.close),
            "volume": float(bar.volume),
            "amount": float(bar.amount),
            "date": self.trade_date,
        }

    def history(self, symbol: str, n: int = 20, field: str | None = None):
        if type(n) is not int or not 1 <= n <= self._history_limit:
            raise ValueError(
                f"history n must be in [1, {self._history_limit}] for this SDK_CONFIG"
            )
        result = self._ctx.history(
            symbol=symbol,
            n=n,
            field=field or "close",
            fields=None if field else ("open", "high", "low", "close", "volume"),
        )
        return result

    def get_position(self, symbol: str) -> dict[str, Any]:
        position = self._ctx.position(symbol)
        holding = getattr(self._ctx._broker, "_holdings", {}).get(position.symbol)
        sellable = holding.sellable_qty(self._today) if holding is not None else 0
        return {
            "symbol": position.symbol,
            "volume": position.qty,
            "available_volume": sellable,
            "cost": position.cost,
            "price": position.last_price,
            "market_value": position.market_value,
        }

    def get_positions(self) -> dict[str, Any]:
        return {
            symbol: self.get_position(symbol)
            for symbol, position in self._ctx._positions.items()
            if position.qty > 0
        }

    def get_cash(self) -> float:
        return float(self._ctx.cash)

    def get_total_asset(self) -> float:
        return float(self._ctx.equity)

    def get_fills(self) -> list[dict[str, Any]]:
        return [dict(fill) for fill in self._fills]

    def get_model_signals(self) -> list[dict[str, Any]]:
        raise ValueError("historical model signals are not available to on_tick backtests")

    def get_orders(self) -> list[dict[str, Any]]:
        return [
            {
                "symbol": order.symbol,
                "side": order.side,
                "quantity": order.qty,
                "weight": order.weight,
                "reason": order.reason,
            }
            for order in self._ctx._orders
        ]

    def order_target_percent(self, symbol: str, target_percent: float) -> None:
        self._ctx.set_position(symbol, float(target_percent), reason="on_tick")

    def order(
        self,
        symbol: str,
        quantity: int,
        price: float | None,
        side: str,
        order_type: str = "limit",
        reason: str = "on_tick",
    ) -> None:
        del price  # Fill pricing is owned by ashare_matcher.
        if type(quantity) is not int or quantity <= 0:
            raise ValueError("order quantity must be a positive integer")
        normalized_side = str(side).strip().upper()
        detail = {"legacy_order_type": str(order_type)}
        if normalized_side == "BUY":
            self._ctx.buy(symbol, qty=quantity, reason=reason, detail=detail)
        elif normalized_side == "SELL":
            self._ctx.sell(symbol, qty=quantity, reason=reason, detail=detail)
        else:
            raise ValueError("order side must be BUY or SELL")

    def log(self, message: str, level: str = "INFO") -> None:
        self._ctx.log(str(message), level=str(level).lower())


def run_pandas_backtest(
    *,
    ctx: Context,
    user_globals: dict[str, Any],
    protocol: ProtocolKind,
    source: str = "",
    tenant_id: str | None = None,
    user_id: str | None = None,
    provider: Any | None = None,
    pool_snapshot: dict[str, Any] | None = None,
    publisher: ProgressPublisher | None = None,
    progress_every: int = 5,
    use_vectorized: bool | None = None,
    execution_mode: str | None = None,
    expected_data_digest: str | None = None,
    min_commission: float = 5.0,
    require_historical_status: bool = False,
    quantdb_topk: dict[str, Any] | None = None,
    quantdb_topk_pred_path: str | None = None,
    model_pred_path: str | None = None,
    model_id: str | None = None,
    topk_n_drop: int = 0,
    topk_rebalance_days: int = 1,
    topk_policy: dict[str, Any] | None = None,
) -> RunResult:
    """Run a pandas strategy in the already-isolated sandbox worker."""

    if protocol not in {"pandas_signal", "pandas_event", "sandbox_sdk"}:
        raise ValueError(f"PandasEngine does not support protocol {protocol!r}")
    from backend.shared.strategy_runtime.dispatch import (
        StrategyDispatch,
        resolve_strategy_dispatch,
        resolve_strategy_execution_mode,
    )

    dispatch = (
        resolve_strategy_dispatch(source, requested_engine="pandas")
        if source
        else StrategyDispatch(engine="pandas", protocol=protocol)
    )
    if dispatch.protocol != protocol:
        raise ValueError("PandasEngine protocol does not match the strategy source")
    selected_execution_mode = resolve_strategy_execution_mode(
        source, dispatch, use_vectorized=use_vectorized
    )
    if execution_mode is not None and execution_mode != selected_execution_mode:
        raise ValueError("PandasEngine execution mode does not match strategy source")
    execution_mode = selected_execution_mode
    if int(ctx.signal_lag_days) != 1:
        raise ValueError("PandasEngine currently requires signal_lag_days=1")
    rights_auto_subscribe = os.getenv(
        "SIM_RIGHTS_AUTO_SUBSCRIBE", "true"
    ).strip().lower() not in {"0", "false", "no", "off"}
    started_at = time.time()
    ctx._configure_engine("pandas")
    if ctx.start:
        ctx._set_today(pd.Timestamp(ctx.start).normalize())
    initialize = user_globals.get("initialize")
    setup = user_globals.get("setup")
    if callable(initialize):
        if publisher:
            publisher.publish(Phase.setup, 5.0, "running initialize(ctx)")
        initialize(ctx)
    tick_config = None
    if protocol == "sandbox_sdk":
        if source:
            from backend.services.trade.sandbox.sdk_snapshot import sdk_config

            tick_config = sdk_config(source)
        if tick_config is None:
            tick_config = {"history_bars": 160, "symbols": []}
        on_tick = user_globals.get("on_tick")
        if not callable(on_tick):
            raise ValueError("on_tick(ctx) is required")
        if getattr(on_tick, "__code__", None) is not None and on_tick.__code__.co_flags & 0x80:
            raise ValueError("on_tick must be a synchronous callback")
        if callable(setup):
            if inspect.iscoroutinefunction(setup):
                raise ValueError("setup must be a synchronous callback")
            if publisher:
                publisher.publish(Phase.setup, 7.0, "running setup(ctx)")
            tick_setup = DailyTickContext(
                ctx,
                _NullProvider(),
                pd.Timestamp(ctx.start or "2000-01-03"),
                [],
                int(tick_config.get("history_bars", 160)),
            )
            setup(tick_setup)
    elif protocol == "pandas_event":
        if not callable(setup):
            raise ValueError("setup(ctx) is required for setup/on_bar strategies")
        if publisher:
            publisher.publish(Phase.setup, 7.0, "running setup(ctx)")
        setup(ctx)
    elif callable(setup):
        setup(ctx)
    if ctx._orders or ctx._risk_rules:
        raise ValueError("initialize/setup may configure state but cannot submit orders")
    ctx.assert_ready()

    start = pd.Timestamp(ctx.start).normalize()
    end = pd.Timestamp(ctx.end).normalize()
    symbols = _resolve_symbols(ctx)
    if protocol == "sandbox_sdk" and tick_config.get("symbols"):
        configured = set(tick_config["symbols"])
        unknown = sorted(configured - set(symbols))
        if unknown:
            raise ValueError(
                "SDK_CONFIG symbols are outside the requested universe: "
                + ", ".join(unknown)
            )
        symbols = sorted(configured)
    pool_checksum = None
    if getattr(ctx, "stock_pool", None):
        if not tenant_id or not user_id:
            raise ValueError("stock-pool resolution requires session owner identity")
        if pool_snapshot is not None:
            expected_ref = str(pool_snapshot.get("ref") or "")
            if expected_ref != str(ctx.stock_pool).strip():
                raise ValueError("strategy stock pool changed after preflight")
            pool_checksum = pool_snapshot.get("checksum")
            if not pool_snapshot.get("unfiltered"):
                from backend.shared.stock_utils import StockCodeUtil

                allowed = {
                    StockCodeUtil.to_suffix(str(symbol))
                    for symbol in pool_snapshot.get("symbols") or []
                }
                symbols = sorted(symbol for symbol in symbols if symbol in allowed)
        else:
            # Direct internal callers still resolve through the shared,
            # owner-scoped resolver. Public routes attach a frozen snapshot
            # before they acquire a lease.
            from backend.shared.stock_pool.strategy import apply_pool_to_universe

            pool_result = apply_pool_to_universe(
                symbols,
                ctx.stock_pool,
                tenant_id=tenant_id,
                user_id=user_id,
                strict=True,
            )
            symbols = sorted(pool_result.symbols)
            pool_checksum = pool_result.pool_checksum
        if not symbols:
            raise ValueError("stock pool resolved to an empty universe")
    from backend.shared.stock_pool.normalize import checksum_symbols

    requested_symbols = sorted(symbols)
    if pool_checksum is None:
        pool_checksum = checksum_symbols(symbols)
    topk_spec = None
    if quantdb_topk is not None:
        from backend.shared.strategy_runtime.quantdb_topk import QuantDBTopKSpec

        topk_spec = QuantDBTopKSpec.model_validate(quantdb_topk)
        if requested_symbols != topk_spec.symbols:
            raise ValueError("QuantDB TopK fixed universe does not match the sandbox")
    if provider is None:
        from .qdb_provider import QDBBacktestProvider

        provider = QDBBacktestProvider(
            start=start.date(),
            end=end.date(),
            symbols=symbols,
            benchmark=ctx.benchmark,
            require_historical_status=require_historical_status,
            require_full_coverage=(
                topk_spec.require_full_coverage if topk_spec is not None else False
            ),
        )
    if hasattr(provider, "symbols"):
        allowed = set(provider.symbols)
        if not set(symbols).issubset(allowed):
            skipped = getattr(provider, "skipped_symbols", None) or {}
            missing = set(symbols) - allowed
            if (topk_spec and topk_spec.require_full_coverage) or not missing.issubset(skipped):
                raise ValueError("strategy universe changed after QDB request validation")
            # Some providers report a flat-factor skip explicitly. Invalid
            # evidence must still fail instead of changing earlier rankings.
            unverified = [
                symbol for symbol in sorted(missing)
                if skipped[symbol] != "skipped_flat_factor"
                and not skipped[symbol].startswith("missing_")
            ]
            if unverified:
                sample = "; ".join(f"{symbol}={skipped[symbol]}" for symbol in unverified[:5])
                raise ValueError(
                    "Unverified historical status or corporate action in requested universe "
                    f"({len(unverified)} symbols): {sample}"
                )
            symbols = sorted(set(symbols) & allowed)
            if not symbols:
                raise ValueError("No eligible symbols after QuantDB coverage checks")
            pool_checksum = checksum_symbols(symbols)
            ctx.universe = list(symbols)

    calendar = _build_calendar(provider, start, end)
    if len(calendar) < 2:
        raise ValueError("at least two QuantDB trading days are required")
    symbols = sorted(symbols)
    frozen_scores = None
    model_scores_by_date: dict[date, dict[str, float]] | None = None
    model_pred_meta: dict[str, Any] | None = None
    topk_trace = []
    if topk_spec is not None:
        from backend.shared.strategy_runtime.quantdb_topk import (
            TOPK_EVENT_SOURCE,
            load_model_pred_scores,
            load_topk_scores,
        )

        if source != TOPK_EVENT_SOURCE or execution_mode != "event":
            raise ValueError("QuantDB TopK requires the built-in event strategy")
        spec = topk_spec
        if not 1 <= ctx.max_positions <= len(symbols):
            raise ValueError("QuantDB eligible universe is smaller than TopK")
        if not 0 <= topk_n_drop <= ctx.max_positions or not 1 <= topk_rebalance_days <= 60:
            raise ValueError("QuantDB TopK rotation settings are invalid")
        if spec.model_id is not None:
            if not quantdb_topk_pred_path:
                raise ValueError(
                    "Model prediction TopK requires a resolved prediction artifact path"
                )
            frozen_scores = load_model_pred_scores(
                spec,
                quantdb_topk_pred_path,
                [day.date() for day in calendar],
            )
            # Verify the digest on the original artifact, then restrict the ranking.
            if symbols != spec.symbols:
                eligible = set(symbols)
                if any(len(scores.keys() & eligible) < ctx.max_positions
                       for scores in frozen_scores.scores.values()):
                    raise ValueError("Fewer eligible model predictions than TopK")
        else:
            frozen_scores = load_topk_scores(
                spec.model_copy(update={"symbols": symbols}), start.date(), end.date(),
                read_factor=lambda day: provider.factors([spec.factor], today=day, source="l1").reset_index(),
            )
        if frozen_scores.days != [day.date() for day in calendar]:
            raise ValueError("QuantDB TopK trading sessions changed in the sandbox")
    elif model_pred_path:
        model_scores_by_date, model_pred_meta = _load_model_scores_by_date(
            model_pred_path,
            start=calendar[0].date(),
            end=calendar[-1].date(),
            symbols=symbols,
            model_id=model_id,
        )

        if callable(user_globals.get("on_universe")) and not any(
            model_scores_by_date.get(day.date()) for day in calendar[:-1]
        ):
            raise ValueError("No valid model predictions for the signal dates and universe")

    initial_cash = float(ctx.cash)
    broker = BacktestBroker(
        ctx,
        provider,
        initial_cash,
        price_mode=ctx.deal_price,
        slippage_bps=float(ctx.slippage) * 10_000,
        commission_rate=float(ctx.commission),
        commission_min=min_commission,
        stamp_duty_rate=float(ctx.tax_sell),
        transfer_fee_rate=float(ctx.transfer_fee),
        rights_auto_subscribe=rights_auto_subscribe,
    )
    ctx._attach(data_provider=provider, broker=broker, cash=initial_cash)

    generate = user_globals.get("generate")
    on_universe = user_globals.get("on_universe")
    on_bar = user_globals.get("on_bar")
    on_finish = user_globals.get("on_finish")
    on_order_result = user_globals.get("on_order_result")
    if on_order_result is not None and (
        protocol != "pandas_event"
        or not callable(on_order_result)
        or inspect.iscoroutinefunction(on_order_result)
    ):
        raise ValueError("on_order_result(ctx, result) requires a synchronous event strategy")
    if protocol == "pandas_signal" and not callable(generate):
        raise ValueError("generate(ctx, data) is required")
    if protocol == "pandas_event" and not callable(on_bar) and not callable(on_universe):
        raise ValueError("setup/on_bar strategies require on_bar or on_universe")

    batch_targets: dict[Any, list[TargetWeight]] = {
        day.date(): [] for day in calendar[:-1]
    }
    if execution_mode == "vectorized":
        generate_batch = user_globals.get("generate_batch")
        if not callable(generate_batch):
            raise ValueError("vectorized pandas execution requires generate_batch")
        panel_builder = getattr(provider, "signal_panel", None)
        if not callable(panel_builder):
            raise ValueError("provider does not support bounded signal panels")
        panel = panel_builder(calendar[:-1])
        batch_config = MappingProxyType(
            {
                "start": start.date().isoformat(),
                "end": end.date().isoformat(),
                "universe": tuple(symbols),
                "max_position_per_stock": float(ctx.max_position_per_stock),
                "max_positions": int(ctx.max_positions),
                "max_gross": float(ctx.max_gross),
            }
        )
        batch_frame = generate_batch(panel, batch_config)
        del panel
        if inspect.isawaitable(batch_frame):
            raise ValueError("generate_batch(data, config) must be synchronous")
        if not isinstance(batch_frame, pd.DataFrame) or "trade_date" not in batch_frame:
            raise ValueError(
                "generate_batch() must return a target table with trade_date"
            )
        if ctx._orders or ctx._risk_rules:
            raise ValueError("generate_batch() cannot submit orders or risk rules")
        allowed_signal_dates = set(batch_targets)
        allowed_symbols = set(symbols)
        max_target_rows = len(allowed_signal_dates) * len(allowed_symbols)
        if len(batch_frame) > max_target_rows:
            raise ValueError(
                "generate_batch() returned more rows than the date/universe panel"
            )
        try:
            batch_book = validate_target_frame(
                batch_frame,
                max_gross=float(ctx.max_gross),
                max_position_per_stock=float(ctx.max_position_per_stock),
                max_positions=int(ctx.max_positions),
                allow_target_qty=False,
            )
        except TargetWeightError as exc:
            raise ValueError(str(exc)) from exc
        for row in batch_book.rows:
            if row.trade_date is None or row.trade_date not in allowed_signal_dates:
                raise ValueError(
                    "generate_batch() trade_date must match a signal date "
                    "with a following execution session"
                )
            if row.symbol not in allowed_symbols:
                raise ValueError(
                    "target table contains symbols outside the requested universe: "
                    + row.symbol
                )
            batch_targets[row.trade_date].append(row)
        del batch_frame, batch_book

    pending_orders: list[OrderIntent] = []
    recent_fills: list[dict[str, Any]] = []
    account_curve: list[dict[str, Any]] = []
    last_emit_pct = 15.0
    total_days = len(calendar)
    exposure_ctrl = None
    index_close_history: list[float] = []
    template = (topk_policy or {}).get("template", "standard_topk")
    if template == "dynamic_exposure_topk" and topk_policy.get("dynamic_exposure", True):
        from backend.services.engine.strategy_lab.engine.topk_policies import (
            DynamicExposureController,
        )

        exposure_ctrl = DynamicExposureController(
            exposure_threshold=float(topk_policy.get("exposure_threshold", 0.0)),
            low_exposure=float(topk_policy.get("low_exposure", 0.5)),
            exposure_lookback=int(topk_policy.get("exposure_lookback", 60)),
            exposure_percentile=float(topk_policy.get("exposure_percentile", 40.0)),
            exposure_min_history=int(topk_policy.get("exposure_min_history", 20)),
            vol_window=int(topk_policy.get("vol_window", 20)),
            target_vol=float(topk_policy.get("target_vol", 0.18)),
            vol_floor=float(topk_policy.get("vol_floor", 0.3)),
            brake_dd=float(topk_policy.get("brake_dd", 0.08)),
            brake_exp=float(topk_policy.get("brake_exp", 0.3)),
            brake_release=float(topk_policy.get("brake_release", 0.05)),
        )
    for index, today in enumerate(calendar):
        ctx._set_today(today)
        broker.set_reference_date(calendar[index - 1] if index > 0 else None)
        trade_count_before = len(broker.trades)
        order_result_count_before = len(broker.order_results)
        if exposure_ctrl is not None and index > 0:
            bm_fn = getattr(provider, "benchmark_close_on", None)
            if callable(bm_fn):
                bm_val = bm_fn(calendar[index - 1])
                if bm_val is not None and math.isfinite(float(bm_val)) and float(bm_val) > 0:
                    index_close_history.append(float(bm_val))
        rebalance = frozen_scores is not None and index % topk_rebalance_days == 0
        daily_risk = template in {"long_short_topk", "stoploss_topk"}
        if frozen_scores is not None and index > 0 and (rebalance or daily_risk):
            signal_date = calendar[index - 1].date()
            values = dict(frozen_scores.scores[signal_date])
            if symbols != requested_symbols:
                values = {symbol: values[symbol] for symbol in symbols if symbol in values}
            target_weights = None
            gross_exposure = None
            stop_loss = None
            take_profit = None
            extra_trace: dict[str, Any] = {}
            if topk_policy:
                from backend.services.engine.strategy_lab.engine.topk_policies import (
                    blend_momentum_scores,
                    compute_score_weights,
                    filter_symbols_by_fundamentals,
                )

                if template == "momentum_fusion":
                    period = int(topk_policy.get("momentum_period", 20))
                    m_weight = float(topk_policy.get("momentum_weight", 0.5))
                    mom_rets: dict[str, float] = {}
                    if m_weight:
                        prices = provider.history(
                            symbols=list(values), n=period + 1, field="close",
                            today=calendar[index - 1],
                        )
                        for sym in prices.columns:
                            series = prices[sym].dropna()
                            if len(series) == period + 1 and series.iloc[0] > 0:
                                mom_rets[sym] = float(series.iloc[-1] / series.iloc[0] - 1)
                    values = blend_momentum_scores(values, mom_rets, momentum_weight=m_weight)
                ranked = sorted(values, key=lambda symbol: (-values[symbol], symbol))
                if template == "value_growth":
                    fields = [
                        "total_mv", "float_mv", "pe_ttm", "pb",
                        "ps_ttm", "net_profit_ttm", "revenue_ttm",
                    ]
                    features = provider.dataset(
                        "features_daily", fields, today=calendar[index - 1], symbols=ranked,
                    )
                    if features.empty or not set(fields).issubset(features.columns):
                        raise ValueError(f"Missing features_daily evidence for {signal_date}")
                    ranked = filter_symbols_by_fundamentals(
                        ranked,
                        features.set_index("symbol").to_dict(orient="index"),
                        **{k: v for k, v in topk_policy.items() if k.startswith("f_")},
                    )
                if template in {"score_weighted", "alpha_cross_section"}:
                    target_weights = compute_score_weights(
                        values,
                        ranked,
                        topk=ctx.max_positions,
                        min_score=float(topk_policy.get("min_score", 0.0)),
                        max_weight=float(topk_policy.get("max_weight", ctx.max_position_per_stock)),
                    )
                if template == "stoploss_topk":
                    stop_loss = topk_policy.get("stop_loss")
                    take_profit = topk_policy.get("take_profit")
                if exposure_ctrl is not None:
                    mean_sig = (
                        float(sum(values.values()) / len(values))
                        if values
                        else None
                    )
                    eq_now = broker.equity
                    gross_exposure, exp_meta = exposure_ctrl.compute_exposure(
                        mean_signal=mean_sig,
                        index_closes=index_close_history,
                        current_equity=eq_now,
                    )
                    extra_trace["exposure_meta"] = exp_meta
                extra_trace["policy_template"] = template
            else:
                ranked = sorted(values, key=lambda symbol: (-values[symbol], symbol))
            if template == "long_short_topk":
                eligible_shorts = set()
                if rebalance:
                    # Only membership is needed. Never read same-day loan balances.
                    try:
                        margin = provider.dataset(
                            "margin_trading", ["symbol"], today=signal_date, symbols=ranked,
                        )
                    except (FileNotFoundError, OSError, ValueError) as exc:
                        if isinstance(exc, ValueError) and "dataset directory not found" not in str(exc):
                            raise
                    else:
                        if not margin.empty:
                            eligible_shorts = set(margin.loc[margin["trade_date"] == signal_date, "symbol"])
                    extra_trace["margin_eligible_count"] = len(eligible_shorts)
                    extra_trace["margin_data_gap"] = not eligible_shorts
                ratio = topk_policy.get("n_drop_ratio")
                decisions = broker.process_long_short_topk_day(
                    today,
                    ranked,
                    topk=ctx.max_positions,
                    short_topk=int(topk_policy.get("short_topk", 10)),
                    eligible_shorts=eligible_shorts,
                    rebalance=rebalance,
                    max_leverage=float(topk_policy.get("max_leverage", 2.0)),
                    max_short_exposure=float(topk_policy.get("max_short_exposure", 1.0)),
                    n_drop_ratio=0.2 if ratio is None else float(ratio),
                    long_exposure=float(topk_policy.get("long_exposure", 1.0)),
                    short_exposure=float(topk_policy.get("short_exposure", 1.0)),
                    borrow_rate=float(topk_policy.get("borrow_rate", 0.08)),
                    financing_rate=float(topk_policy.get("financing_rate", 0.08)),
                )
            else:
                decisions = broker.process_topk_day(
                    today,
                    ranked,
                    topk=ctx.max_positions,
                    n_drop=topk_n_drop,
                    rebalance=rebalance,
                    filtered_universe=template in {"value_growth", "adaptive_drift", "stoploss_topk"},
                    target_weights=target_weights,
                    gross_exposure=gross_exposure,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                )
            topk_trace.append(
                {
                    "date": today.date().isoformat(),
                    "signal_date": signal_date.isoformat(),
                    **decisions,
                    **extra_trace,
                }
            )
        else:
            broker.process_day(today, pending_orders)
        account_curve.append({
            "date": today.date().isoformat(),
            "cash": broker.cash,
            **broker.margin_snapshot(),
            "positions": {position.symbol: position.qty for position in broker.positions_snapshot(today)},
        })
        if on_order_result is not None:
            for outcome in broker.order_results[order_result_count_before:]:
                callback_result = on_order_result(ctx, MappingProxyType(outcome))
                if inspect.isawaitable(callback_result):
                    raise ValueError("on_order_result must be synchronous")
                if ctx._drain_orders() or ctx._drain_risk_rules():
                    raise ValueError("on_order_result may only update strategy state")
        recent_fills = [
            {
                "symbol": trade.symbol,
                "side": trade.direction,
                "quantity": trade.qty,
                "price": trade.price,
                "date": trade.date,
            }
            for trade in broker.trades[trade_count_before:]
        ]
        pending_orders = []

        # The final date is an execution boundary; it has no following session
        # inside the requested window, so it cannot produce an unfilled signal.
        if index < total_days - 1 and frozen_scores is None:
            if protocol == "sandbox_sdk":
                tick_ctx = DailyTickContext(
                    ctx,
                    provider,
                    today,
                    recent_fills,
                    int(tick_config.get("history_bars", 160)),
                )
                user_globals.update(
                    {
                        "context": tick_ctx,
                        "order_target_percent": tick_ctx.order_target_percent,
                        "order": tick_ctx.order,
                        "log": tick_ctx.log,
                        "get_position": tick_ctx.get_position,
                        "get_cash": tick_ctx.get_cash,
                        "get_total_asset": tick_ctx.get_total_asset,
                    }
                )
                user_globals["on_tick"](tick_ctx)
                pending_orders = ctx._drain_orders()
                rules = ctx._drain_risk_rules()
                if rules:
                    broker.register_risk_rules(rules)
            elif callable(on_universe):
                snapshot = provider.snapshot(date=today, symbols=symbols).copy(deep=True)
                if model_scores_by_date is not None:
                    day_scores = model_scores_by_date.get(today.date(), {})
                    snapshot["score"] = pd.Series(day_scores, dtype=float).reindex(snapshot.index)
                on_universe(ctx, today, snapshot)

            if protocol == "pandas_signal":
                if execution_mode == "vectorized":
                    pending_orders = _target_rows_to_intents(
                        batch_targets[today.date()], ctx, signal_date=today.date()
                    )
                else:
                    market_slice = MarketSlice(
                        signal_date=today,
                        universe=tuple(symbols),
                        calendar=tuple(calendar),
                        _provider=provider,
                    )
                    frame = generate(ctx, market_slice)
                    if ctx._drain_orders() or ctx._drain_risk_rules():
                        raise ValueError(
                            "generate() cannot submit orders or risk rules"
                        )
                    if frame is not None:
                        try:
                            book = validate_target_frame(
                                frame,
                                max_gross=float(ctx.max_gross),
                                max_position_per_stock=float(ctx.max_position_per_stock),
                                max_positions=int(ctx.max_positions),
                                allow_target_qty=False,
                            )
                        except TargetWeightError as exc:
                            raise ValueError(str(exc)) from exc
                        if any(
                            row.trade_date is not None and row.trade_date != today.date()
                            for row in book.rows
                        ):
                            raise ValueError("target table trade_date must match signal_date")
                        unknown = sorted({row.symbol for row in book.rows} - set(symbols))
                        if unknown:
                            raise ValueError(
                                "target table contains symbols outside the requested universe: "
                                + ", ".join(unknown)
                            )
                        pending_orders = _target_rows_to_intents(
                            book.rows, ctx, signal_date=today.date()
                        )
            elif protocol == "pandas_event":
                if callable(on_bar):
                    for symbol in symbols:
                        frame = provider.history(
                            symbol=symbol,
                            n=1,
                            fields=("open", "high", "low", "close", "volume"),
                            today=today,
                        )
                        if frame is None or frame.empty:
                            continue
                        row = frame.iloc[-1]
                        on_bar(
                            ctx,
                            Bar(
                                symbol=symbol,
                                date=today,
                                open=_float(row.get("open")),
                                high=_float(row.get("high")),
                                low=_float(row.get("low")),
                                close=_float(row.get("close")),
                                volume=_float(row.get("volume")),
                                adj_close=_float(row.get("close")),
                            ),
                        )
                pending_orders = ctx._drain_orders()
                rules = ctx._drain_risk_rules()
                if rules:
                    broker.register_risk_rules(rules)

        pct = 15.0 + (index + 1) * 75.0 / total_days
        if publisher and pct - last_emit_pct >= progress_every:
            publisher.publish(
                Phase.backtest,
                pct,
                f"day {index + 1}/{total_days} — equity={broker.equity:,.0f}",
            )
            last_emit_pct = pct

    if callable(on_finish):
        on_finish(ctx)
        if ctx._orders or ctx._risk_rules:
            raise ValueError("on_finish cannot submit orders or risk rules")
    if publisher:
        publisher.publish(Phase.aggregate, 92.0, "computing metrics")

    from .loop import _compute_metrics

    spec_config = None
    if source and tenant_id and user_id:
        from backend.shared.strategy_runtime.spec import spec_from_source

        strategy_run_spec = spec_from_source(
            source,
            tenant_id=tenant_id,
            user_id=user_id,
            engine="pandas",
            start=start.date(),
            end=end.date(),
            initial_capital=initial_cash,
            benchmark=ctx.benchmark,
            universe=symbols,
            pool_id=ctx.stock_pool,
            pool_checksum=pool_checksum,
            deal_price=ctx.deal_price,
            signal_lag_days=ctx.signal_lag_days,
            commission_rate=ctx.commission,
            min_commission=min_commission,
            stamp_duty_rate=ctx.tax_sell,
            transfer_fee_rate=ctx.transfer_fee,
            slippage_bps=float(ctx.slippage) * 10_000,
            max_position_per_stock=ctx.max_position_per_stock,
            max_positions=ctx.max_positions,
            max_gross=ctx.max_gross,
        )
        spec_config = {
            key: (
                value.isoformat()
                if hasattr(value, "isoformat")
                else list(value)
                if isinstance(value, tuple)
                else value
            )
            for key, value in asdict(strategy_run_spec).items()
        }

    finished_at = time.time()
    action_snapshot = getattr(provider, "corporate_action_snapshot", None)
    action_snapshot_config = (
        action_snapshot.to_dict() if callable(getattr(action_snapshot, "to_dict", None)) else None
    )
    version_reader = getattr(provider, "data_version", None)
    data_version = version_reader() if callable(version_reader) else None
    if expected_data_digest and (
        not data_version or data_version["digest"] != expected_data_digest
    ):
        raise ValueError("QuantDB data version does not match the requested replay digest")
    result = RunResult(
        run_id="",
        status="success",
        metrics=_compute_metrics(
            broker.equity_curve, broker.trades, initial_cash=initial_cash
        ),
        equity=broker.equity_curve,
        nav_unadjusted=broker.equity_curve,
        nav_hfq=broker.nav_hfq_curve,
        trades=broker.trades,
        positions=broker.positions_snapshot(calendar[-1]),
        corporate_actions=list(broker.corporate_action_audit),
        config={
            **ctx.to_config_dict(),
            "engine": "pandas",
            "protocol": protocol,
            "execution_mode": execution_mode,
            "requested_execution_mode": (
                "auto"
                if use_vectorized is None
                else "vectorized"
                if use_vectorized
                else "daily_generate"
            ),
            "price_basis": "unadjusted",
            "metrics_price_basis": "unadjusted",
            "nav_unadjusted_basis": (
                "cash plus long assets plus frozen proceeds less short liabilities"
                if template == "long_short_topk" else "unadjusted account cash plus raw marked positions"
            ),
            "nav_hfq_status": broker.nav_hfq_status,
            "rights_auto_subscribe": rights_auto_subscribe,
            "corporate_action_snapshot": action_snapshot_config,
            "corporate_action_snapshot_hash": getattr(
                action_snapshot, "snapshot_hash", None
            ),
            "corporate_action_event_count": len(
                getattr(action_snapshot, "events", ()) or ()
            ),
            "corporate_action_validator_version": getattr(
                action_snapshot, "validator_version", None
            ),
            "signal_lag_days": int(ctx.signal_lag_days),
            "approximation": "daily_on_tick" if protocol == "sandbox_sdk" else None,
            "pool_checksum": pool_checksum,
            "resolved_symbols": symbols,
            "strategy_run_spec": spec_config,
            "engine_revision": 1,
            "data_version": data_version,
        },
        rejections=list(broker.rejections),
        order_results=broker.order_results,
        account_curve=account_curve,
        elapsed_sec=round(finished_at - started_at, 3),
        started_at=started_at,
        finished_at=finished_at,
    )
    if frozen_scores is not None and topk_spec is not None:
        if topk_spec.model_id is not None:
            result.config["signal_meta"] = {
                "source": "model_pred",
                "model_id": topk_spec.model_id,
                "signal_digest": frozen_scores.digest,
                "date_count": len(frozen_scores.scores),
                "rows_in_range": sum(len(v) for v in frozen_scores.scores.values()),
            }
        else:
            result.config["signal_meta"] = {
                "source": "quantdb_topk",
                "factor": topk_spec.factor,
                "signal_digest": frozen_scores.digest,
                "date_count": len(frozen_scores.scores),
                "rows_in_range": len(frozen_scores.scores) * len(symbols),
            }
        result.config["topk_decisions"] = topk_trace
        if getattr(broker, "_margin_ledger", None) is not None:
            result.config["margin_audit"] = {
                **broker._margin_ledger.summary(),
                "missing_eligibility_dates": [
                    d["signal_date"] for d in topk_trace if d.get("margin_data_gap")
                ],
            }
            result.config["long_short_is_theoretical"] = False
    elif model_pred_meta is not None:
        if model_pred_meta.get("model_id"):
            result.config["model_id"] = model_pred_meta["model_id"]
        result.config["signal_meta"] = model_pred_meta
    return result


def _load_model_scores_by_date(
    pred_path: str,
    *,
    start: date,
    end: date,
    symbols: list[str],
    model_id: str | None = None,
) -> tuple[dict[date, dict[str, float]], dict[str, Any]]:
    """Load owner-authorized model predictions for custom pandas_event callbacks.

    Returns ``({signal_date: {symbol_suffix: score}}, signal_meta)``. Scores are
    strictly filtered to ``[start, end]`` and the resolved universe, never faking
    missing dates or PIT verification timestamps.
    """
    from pathlib import Path

    path = Path(pred_path)
    if not path.is_file():
        raise ValueError(f"Model prediction file not found: {path.name}")
    allowed = set(symbols)
    suffix = path.suffix.lower()
    if suffix == ".parquet":
        import pyarrow.parquet as pq

        schema_names = set(pq.read_schema(path).names)
        date_col = next(
            (c for c in ("datetime", "trade_date", "date") if c in schema_names),
            None,
        )
        filters = None
        if date_col is not None:
            field_type = str(pq.read_schema(path).field(date_col).type)
            if "timestamp" in field_type:
                filters = [
                    (date_col, ">=", pd.Timestamp(start)),
                    (date_col, "<=", pd.Timestamp(end) + pd.Timedelta(days=1)),
                ]
            elif "date" in field_type:
                from datetime import timedelta

                filters = [
                    (date_col, ">=", start),
                    (date_col, "<=", end + timedelta(days=1)),
                ]
        frame = pd.read_parquet(path, filters=filters) if filters else pd.read_parquet(path)
    elif suffix in {".pkl", ".pickle"}:
        loaded = pd.read_pickle(path)
        frame = loaded.to_frame("score") if isinstance(loaded, pd.Series) else loaded
    else:
        raise ValueError(f"Unsupported model prediction format: {path.suffix}")

    if isinstance(frame, pd.Series):
        frame = frame.to_frame("score")
    if frame is None or frame.empty:
        return {}, {
            "source": "model_pred_file",
            "model_id": model_id,
            "pit_verified": False,
            "artifact_file": path.name,
            "date_count": 0,
            "rows_in_range": 0,
        }
    if isinstance(frame.index, pd.MultiIndex):
        frame = frame.reset_index()

    cols = list(frame.columns)
    date_col = next(
        (c for c in ("datetime", "trade_date", "date", "level_0") if c in cols),
        None,
    )
    sym_col = next(
        (c for c in ("symbol", "instrument", "stock_id", "level_1") if c in cols),
        None,
    )
    score_col = next(
        (c for c in ("score", "pred", "prediction", "signal") if c in cols),
        None,
    )
    if score_col is None:
        other_cols = [c for c in cols if c not in {date_col, sym_col}]
        score_col = other_cols[0] if other_cols else None
    if date_col is None or sym_col is None or score_col is None:
        raise ValueError(
            f"Model prediction file {path.name} missing date/symbol/score columns"
        )

    dates = pd.to_datetime(frame[date_col], errors="coerce").dt.date
    scores = pd.to_numeric(frame[score_col], errors="coerce")
    mask = dates.notna() & dates.ge(start) & dates.le(end) & scores.notna()
    subset = pd.DataFrame(
        {
            "date": dates[mask],
            "symbol": frame.loc[mask, sym_col].astype(str),
            "score": scores[mask].astype(float),
        }
    )
    if subset.empty:
        return {}, {
            "source": "model_pred_file",
            "model_id": model_id,
            "pit_verified": False,
            "artifact_file": path.name,
            "date_count": 0,
            "rows_in_range": 0,
        }
    unique_raw = subset["symbol"].unique()
    sym_map = {raw: StockCodeUtil.to_suffix(raw) for raw in unique_raw}
    subset["symbol"] = subset["symbol"].map(sym_map)
    subset = subset.loc[
        subset["symbol"].isin(allowed)
        & subset["score"].map(math.isfinite)
    ]
    by_date: dict[date, dict[str, float]] = {}
    row_count = 0
    for day, sym, val in subset[["date", "symbol", "score"]].itertuples(index=False, name=None):
        bucket = by_date.get(day)
        if bucket is None:
            bucket = {}
            by_date[day] = bucket
        if sym in bucket:
            raise ValueError("Duplicate model prediction for signal date and symbol")
        bucket[sym] = float(val)
        row_count += 1
    meta = {
        "source": "model_pred_file",
        "model_id": model_id,
        "pit_verified": False,
        "artifact_file": path.name,
        "date_count": len(by_date),
        "rows_in_range": row_count,
    }
    return by_date, meta


def _is_cn_symbol(value: str) -> bool:
    suffix = StockCodeUtil.to_suffix(value)
    return (
        len(suffix) == 9
        and suffix[6] == "."
        and suffix[:6].isdigit()
        and suffix[7:] in {"SH", "SZ", "BJ"}
    )


def _resolve_symbols(ctx: Context) -> list[str]:
    from backend.shared.strategy_runtime.quantdb_topk import MAX_PANDAS_SYMBOLS

    value = ctx.universe
    if isinstance(value, str):
        if value.strip().lower() == "all":
            raise ValueError(
                "universe='all' is not a pandas universe; set ctx.universe to "
                "a symbol list or a named pool such as csi300"
            )
        if _is_cn_symbol(value):
            symbols = [StockCodeUtil.to_suffix(value)]
        else:
            from .qdb_provider import QDBBacktestProvider

            symbols = QDBBacktestProvider._resolve_named_universe(value)
    elif isinstance(value, (list, tuple, set)):
        symbols = [StockCodeUtil.to_suffix(str(item)) for item in value]
    else:
        raise ValueError("universe must be a named pool or list of CN symbols")
    if not symbols:
        raise ValueError("universe resolved to no symbols")
    if len(symbols) > MAX_PANDAS_SYMBOLS:
        raise ValueError(f"universe exceeds the {MAX_PANDAS_SYMBOLS} symbol limit")
    if len(set(symbols)) != len(symbols):
        raise ValueError("universe contains duplicate symbols")
    return sorted(symbols)


def _target_rows_to_intents(
    rows: tuple[TargetWeight, ...] | list[TargetWeight],
    ctx: Context,
    *,
    signal_date: date,
) -> list[OrderIntent]:
    """Convert one validated daily target cross-section to broker intents."""

    target_rows = tuple(rows)
    if target_rows:
        dated_rows = tuple(
            TargetWeight(
                symbol=row.symbol,
                target_weight=row.target_weight,
                score=row.score,
                target_qty=row.target_qty,
                reason=row.reason,
                trade_date=row.trade_date or signal_date,
            )
            for row in target_rows
        )
        book = TargetBook(
            rows=dated_rows,
            max_gross=float(ctx.max_gross),
            gross=sum(row.target_weight for row in dated_rows),
        )
        intents = target_book_to_intents(book)
    else:
        intents = []
    included = {row.symbol for row in target_rows}
    for symbol in sorted(set(ctx._positions) - included):
        intents.append(
            OrderIntent(
                symbol=symbol,
                side="set_position",
                weight=0.0,
                reason="target_snapshot_omission",
            )
        )
    return intents


class _NullProvider:
    """Setup never receives market data; placeholder for SDK compatibility."""

    def __getattr__(self, _name: str):
        raise RuntimeError("market data is unavailable during setup(ctx)")


def _build_calendar(
    provider: Any, start: pd.Timestamp, end: pd.Timestamp
) -> list[pd.Timestamp]:
    calendar = getattr(provider, "calendar", None)
    if callable(calendar):
        calendar = calendar(start, end)
    if calendar is None and hasattr(provider, "trading_days"):
        calendar = provider.trading_days(start.date(), end.date())
    if calendar is None and hasattr(provider, "_data"):
        calendar = sorted(
            {
                pd.Timestamp(day)
                for frame in provider._data.values()
                for day in frame.index
            }
        )
    if calendar is None:
        raise ValueError("provider must supply an explicit trading calendar")
    dates = sorted(pd.Timestamp(day).normalize() for day in calendar)
    return [day for day in dates if start <= day <= end]


def _float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if pd.notna(number) else 0.0
