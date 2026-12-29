from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import HTTPException

from backend.services.live_trading.services import (
    market_composite,
    market_context,
    realtime_market,
)
from backend.services.live_trading.services import smart_decision_engine as engine
from backend.services.live_trading.services.smart_decision_persistence import (
    smart_decision_persistence,
)
from backend.services.trade_shared.deps import AuthContext

logger = logging.getLogger(__name__)

CN_TZ = engine.CN_TZ
_AUTO_TASK_SOURCE = "smart_decision_auto"
_INDEX_NAMES = {
    "000300.SH": "沪深300",
    "000001.SH": "上证指数",
    "000905.SH": "中证500",
    "000852.SH": "中证1000",
    "399006.SZ": "创业板指",
    "000016.SH": "上证50",
}
_AUTO_TRIGGER_MODE = "auto"


class SmartDecisionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> datetime:
    return datetime.now(CN_TZ)


def _fmt_dt(value: datetime | None) -> str:
    if not value:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=CN_TZ)
    return value.astimezone(CN_TZ).isoformat()


class SmartDecisionService:
    """决策中心服务端编排：配置、闸门评估、告警、自动执行。"""

    def __init__(self) -> None:
        self._hub = None
        self._hub_failed: float = 0.0
        self._process_locks: dict[str, asyncio.Lock] = {}

    # ── 配置 ─────────────────────────────────────────────────────

    async def get_config(self, *, tenant_id: str, user_id: str) -> dict[str, Any]:
        stored = await smart_decision_persistence.get_config(
            tenant_id=tenant_id, user_id=user_id
        ) or {}
        config = engine.normalize_config(stored.get("config"))
        return {
            "config": config,
            "binding": stored.get("binding") or {},
            "last_run_at": stored.get("last_run_at"),
            "last_run_summary": stored.get("last_run_summary"),
            "updated_at": stored.get("updated_at"),
        }

    async def save_config(
        self,
        *,
        tenant_id: str,
        user_id: str,
        config: dict[str, Any] | None,
        binding: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = engine.normalize_config(config)
        patch = cfg if config is not None else None
        if patch is None:
            current = await self.get_config(tenant_id=tenant_id, user_id=user_id)
            patch = current["config"]
        else:
            # normalize_config 只保留白名单字段；保存前端配置时不能把机器人专属配置抹掉
            stored = await smart_decision_persistence.get_config(
                tenant_id=tenant_id, user_id=user_id
            ) or {}
            stored_cfg = stored.get("config") or {}
            raw_in = dict(config or {})
            for key in ("robot", "robot_enabled"):
                if key in raw_in and raw_in[key] is not None:
                    patch[key] = raw_in[key]
                elif key in stored_cfg:
                    patch[key] = stored_cfg[key]
        saved = await smart_decision_persistence.save_config(
            tenant_id=tenant_id,
            user_id=user_id,
            config=patch,
            binding=binding,
            merge_binding=True,
        )
        return await self.get_config(tenant_id=tenant_id, user_id=user_id)

    # ── 行情数据 ─────────────────────────────────────────────────

    def _get_hub(self):
        if self._hub is not None:
            return self._hub
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        self._hub = QuantDBDataHub()
        return self._hub

    def _load_index_series(self, index_code: str, days: int = 500) -> tuple[list[str], list[float]]:
        hub = self._get_hub()
        end = date.today()
        start = end - timedelta(days=int(days * 1.7))
        df = hub.fetch_index_kline(index_code, start, end)
        if df is None or getattr(df, "empty", True):
            return [], []
        df = df.sort_values("trade_date").tail(days)
        dates = [str(x)[:10] for x in df["trade_date"].tolist()]
        closes = [float(x) for x in df["close"].tolist()]
        return dates, closes

    def _load_breadth(self) -> dict[str, Any] | None:
        try:
            from backend.services.api.market_analysis import quantdb_snapshot

            raw = quantdb_snapshot.breadth()
        except Exception as exc:  # noqa: BLE001
            logger.debug("breadth snapshot unavailable: %s", exc)
            return None
        if not raw:
            return None
        broken = raw.get("limit_up_broken_ratio")
        if broken is None:
            broken = raw.get("exploded_ratio")
        return {
            "trade_date": str(raw.get("trade_date") or "")[:10],
            "advance": engine._f(raw.get("advance_count")),
            "decline": engine._f(raw.get("decline_count")),
            "flat": engine._f(raw.get("flat_count")),
            "limit_up": engine._f(raw.get("limit_up_count")),
            "limit_down": engine._f(raw.get("limit_down_count")),
            "turnover_yi": engine._f(raw.get("total_turnover_yi")),
            "broken_ratio_pct": engine._f(broken),
            "profit_effect_pct": engine._f(raw.get("profit_effect")),
        }

    @staticmethod
    def _load_st_symbols() -> frozenset[str]:
        try:
            from backend.services.simulation.services.local_market_data import (
                get_local_market_data,
            )

            return get_local_market_data(market="CN").st_symbols()
        except Exception as exc:  # noqa: BLE001
            logger.warning("决策中心加载 ST 名单失败，回退简称判定: %s", exc)
            return frozenset()

    def _load_klines(self, symbols: list[str], days: int = 60) -> dict[str, list[dict[str, Any]]]:
        clean = [str(s or "").strip() for s in symbols if str(s or "").strip()]
        if not clean:
            return {}
        hub = self._get_hub()
        end = date.today()
        start = end - timedelta(days=days * 3)
        frames: dict[str, list[dict[str, Any]]] = {}
        try:
            df = hub.fetch_daily_kline_batch(clean, start, end)
        except Exception as exc:  # noqa: BLE001
            logger.warning("batch kline fetch failed: %s", exc)
            df = None
        rows = []
        if df is not None and not getattr(df, "empty", True) and "symbol" in df.columns:
            rows = df.to_dict("records")
        else:
            for sym in clean:
                try:
                    one = hub.fetch_daily_kline(sym, start, end)
                except Exception:  # noqa: BLE001
                    one = None
                if one is not None and not getattr(one, "empty", True):
                    rows.extend(one.to_dict("records"))
        for r in rows:
            sym = str(r.get("symbol") or "").strip().upper()
            if not sym:
                continue
            frames.setdefault(sym, []).append(
                {
                    "date": str(r.get("trade_date") or "")[:10],
                    "open": engine._f(r.get("open")),
                    "high": engine._f(r.get("high")),
                    "low": engine._f(r.get("low")),
                    "close": engine._f(r.get("close")),
                    "volume": engine._f(r.get("volume")),
                    "amount": engine._f(r.get("amount")),
                }
            )
        for sym in frames:
            frames[sym].sort(key=lambda b: b["date"])
            frames[sym] = frames[sym][-days:]
        return frames

    async def _load_snapshot_totals(
        self, *, tenant_id: str, user_id: str, market: str = "CN", days: int = 400
    ) -> list[float]:
        try:
            from backend.services.simulation.services.fund_snapshot_service import (
                SimulationFundSnapshotService,
            )

            snaps = await SimulationFundSnapshotService.list_market_daily(
                tenant_id=tenant_id,
                user_id=user_id,
                market=market,
                days=days,
            )
            return [float(s.total_asset) for s in snaps if getattr(s, "total_asset", None)]
        except Exception as exc:  # noqa: BLE001
            logger.debug("simulation snapshots unavailable: %s", exc)
            return []

    @staticmethod
    def _drawdown(totals: list[float], current: float | None) -> float | None:
        series = [v for v in totals if v is not None and v > 0]
        if not series or current is None or current <= 0:
            return None
        peak = max(max(series), current)
        return max(0.0, 1.0 - current / peak) if peak > 0 else None

    # ── 市场环境 ─────────────────────────────────────────────────

    async def build_regime(
        self, config: dict[str, Any], *, realtime: bool = False
    ) -> dict[str, Any] | None:
        """计算市场环境（v2 多维评分，主口径为全市场等权合成指数）。

        - 趋势/动量/波动/回撤：全市场等权合成指数（本地日线等权均值链式，个股日收益截尾±20%）；
        - 广度/资金：市场结构维度（实时快照或日线历史 + 主力资金日频背景）；
        - realtime=True（手动评估/人工提交路径）时，若盘中快照新鲜且当日日线尚未
          落库，则用实时涨跌中位数补今日合成指数点位、用实时快照重算当日广度分；
          自动巡检保持日线收盘口径。沪深300 仅作页面参考（reference），不参与评分。
        """
        cfg = engine.normalize_config(config)
        index_code = cfg["index_code"]
        series = await asyncio.to_thread(market_composite.load_composite_series, 500)
        if not series or not series.get("closes"):
            return None
        dates = list(series["dates"])
        closes = list(series["closes"])
        breadth_scores = list(series.get("breadth_scores") or [])
        fund_scores = list(series.get("fund_scores") or [])
        breadth = await asyncio.to_thread(self._load_breadth)
        daily_breadth = breadth
        fund = await asyncio.to_thread(market_context.load_fund_background)
        reference: dict[str, Any] | None = None
        realtime_meta: dict[str, Any] | None = None

        rt_index = None
        if realtime:
            try:
                rt_index = await realtime_market.load_realtime_index(index_code)
            except Exception as exc:  # noqa: BLE001
                logger.debug("realtime reference index unavailable: %s", exc)
                rt_index = None
        if rt_index:
            reference = {
                "code": index_code,
                "name": str(rt_index.get("name") or index_code),
                "price": round(float(rt_index["price"]), 2),
                "pct": round(float(rt_index["pct"]) * 100.0, 2),
                "as_of": str(rt_index.get("as_of") or ""),
                "quote_time": str(rt_index.get("quote_time") or ""),
                "amount_yi": rt_index.get("amount_yi"),
            }
        else:
            try:
                ref_dates, ref_closes = await asyncio.to_thread(
                    self._load_index_series, index_code
                )
                if ref_closes:
                    prev_ref = ref_closes[-2] if len(ref_closes) > 1 else None
                    reference = {
                        "code": index_code,
                        "name": _INDEX_NAMES.get(index_code, index_code),
                        "price": round(float(ref_closes[-1]), 2),
                        "pct": (
                            round((ref_closes[-1] / prev_ref - 1.0) * 100.0, 2)
                            if prev_ref
                            else None
                        ),
                        "as_of": str(ref_dates[-1])[:10],
                        "quote_time": "",
                    }
            except Exception as exc:  # noqa: BLE001
                logger.debug("reference index daily unavailable: %s", exc)

        if realtime:
            try:
                rt = await realtime_market.load_realtime_market(
                    index_code=index_code,
                    st_symbols=await asyncio.to_thread(self._load_st_symbols),
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("realtime market unavailable: %s", exc)
                rt = None
            if rt and str(dates[-1])[:10] < str(rt["as_of"]):
                live_breadth = realtime_market.attach_turnover_ratio(rt["breadth"], daily_breadth)
                b_now = engine.breadth_score_from_dict(live_breadth)
                median_pct = live_breadth.get("median_change_pct")
                if median_pct is not None:
                    appended = market_composite.append_realtime_point(
                        series,
                        as_of=str(rt["as_of"]),
                        quote_time=str(rt["quote_time"]),
                        median_pct=float(median_pct),
                        breadth_score=b_now,
                    )
                    if appended:
                        dates = appended["dates"]
                        closes = appended["closes"]
                        breadth_scores = appended["breadth_scores"]
                        fund_scores = appended["fund_scores"]
                        breadth = live_breadth
                        realtime_meta = {
                            "quote_time": str(rt["quote_time"]),
                            "index_pct": float(appended.get("pct") or 0.0),
                        }
        return engine.compute_regime(
            dates=dates,
            closes=closes,
            breadth=breadth,
            config=cfg,
            realtime=realtime_meta,
            fund=fund,
            breadth_scores=breadth_scores,
            fund_scores=fund_scores,
            reference=reference,
        )

    # ── 绑定解析 ─────────────────────────────────────────────────

    async def _resolve_binding(
        self, *, tenant_id: str, user_id: str, binding: dict[str, Any]
    ) -> dict[str, str]:
        from backend.services.live_trading.services.manual_execution_service import (
            manual_execution_service,
        )

        model_id = str(binding.get("model_id") or binding.get("modelId") or "").strip()
        strategy_id = str(binding.get("strategy_id") or binding.get("strategyId") or "").strip()
        run_id = str(binding.get("run_id") or binding.get("runId") or "").strip()

        if not model_id:
            row = await manual_execution_service._load_user_default_model_record(
                tenant_id=tenant_id, user_id=user_id
            )
            if row:
                model_id = str(row.get("model_id") or "")
        if not model_id:
            raise SmartDecisionError("no_model", "未绑定模型：请先在决策中心选择模型与策略")
        # 推理批次默认始终跟随该模型最新的已完成批次：
        # 新推理完成后，即使历史绑定里还留着旧 run_id，也自动切到新批次，避免决策误判“信号落后”。
        latest_run = await manual_execution_service._load_latest_default_model_inference_run(
            tenant_id=tenant_id, user_id=user_id, model_id=model_id
        )
        latest_run_id = str((latest_run or {}).get("run_id") or "").strip()
        if latest_run_id:
            run_id = latest_run_id
        if not run_id:
            raise SmartDecisionError("no_run", "模型暂无已完成的推理批次")
        if not strategy_id:
            raise SmartDecisionError("no_strategy", "未绑定策略：请先在决策中心选择策略")
        return {"model_id": model_id, "strategy_id": strategy_id, "run_id": run_id}

    # ── 评估主流程 ───────────────────────────────────────────────

    async def _evaluate_core(
        self,
        *,
        tenant_id: str,
        user_id: str,
        model_id: str,
        run_id: str,
        strategy_id: str,
        trading_mode: str,
        target_exposure: float | None,
        config: dict[str, Any],
        now: datetime | None = None,
        expected_preview_hash: str | None = None,
        realtime: bool = False,
    ) -> dict[str, Any]:
        from backend.services.live_trading.services.manual_execution_service import (
            manual_execution_service,
        )

        now = now or _now()
        cfg = engine.normalize_config(config)

        regime = await self.build_regime(cfg, realtime=realtime)
        if not regime:
            raise SmartDecisionError("no_regime", "指数行情不足，无法计算市场环境")

        target = target_exposure
        if target is None:
            target = float(regime.get("exposure_target") or 0.0)
        exclude_st_cfg = bool(cfg.get("exclude_st", True))
        st_symbols = await asyncio.to_thread(self._load_st_symbols)

        async def _run_once(
            exclude: set[str] | None = None,
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            preview = await manual_execution_service.build_execution_preview(
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=model_id,
                run_id=run_id,
                strategy_id=strategy_id,
                trading_mode=trading_mode,
                target_exposure=target,
                exclude_keys=exclude or None,
                exclude_st=exclude_st_cfg,
            )
            account: dict[str, Any] | None = None
            if str(trading_mode).upper() == "SIMULATION":
                account = await manual_execution_service._load_simulation_account_snapshot(
                    tenant_id=tenant_id, user_id=user_id
                )
            symbols = sorted(
                {
                    str(o.get("symbol") or "").strip().upper()
                    for o in list(preview.get("buy_orders") or [])
                    + list(preview.get("sell_orders") or [])
                    + list(preview.get("skipped_items") or [])
                    if str(o.get("symbol") or "").strip()
                }
            )
            klines = await asyncio.to_thread(self._load_klines, symbols)

            signals: dict[str, dict[str, Any]] = {}
            for item in list(preview.get("buy_orders") or []) + list(preview.get("sell_orders") or []) + list(preview.get("skipped_items") or []):
                sym = str(item.get("symbol") or "").strip().upper()
                if not sym or sym in signals:
                    continue
                score = item.get("fusion_score")
                if score is None and item.get("action") in {"BUY", "SELL"} and item.get("reason"):
                    # skipped_items 无分数时仍视为有信号来源（模型内有该标的），但不提供分数
                    score = None
                signals[sym] = {
                    "symbol": sym,
                    "stock_name": item.get("name") or "",
                    "fusion_score": score,
                    "display_rank": item.get("display_rank"),
                    "industry": item.get("industry"),
                }

            totals = await self._load_snapshot_totals(
                tenant_id=tenant_id, user_id=user_id, market="CN"
            )
            current_asset = (
                engine._f((account or {}).get("total_asset"), 0.0)
                or engine._f((preview.get("account_snapshot") or {}).get("total_asset"), 0.0)
            )
            drawdown_pct = self._drawdown(totals, current_asset or None)
            evaluation = engine.evaluate_plan(
                preview=preview,
                account=account or {},
                klines=klines,
                signals=signals,
                regime=regime,
                config=cfg,
                drawdown_pct=drawdown_pct,
                now=now,
                st_symbols=st_symbols,
            )
            return preview, evaluation

        try:
            preview, evaluation = await _run_once()
        except HTTPException as exc:
            detail = str(exc.detail or "预案生成失败")
            if expected_preview_hash is None and "无可执行调仓" in detail:
                return {
                    "empty_plan": True,
                    "preview": None,
                    "regime": regime,
                    "evaluation": None,
                    "config": cfg,
                    "detail": detail,
                    "now": now,
                }
            raise SmartDecisionError("preview_failed", detail)

        expected_hash = str(expected_preview_hash or "").strip()
        full_hash = str(preview.get("preview_hash") or "").strip()
        blocked_keys = self._order_block_exclusions(evaluation)
        stale_error = SmartDecisionError("preview_stale", "预览结果已失效，请重新计算调仓预案后再提交")
        if expected_hash and full_hash != expected_hash:
            # 提交侧持有的是“剔除被拦委托后”的预案哈希：按订单级拦截重算并比对
            if not blocked_keys:
                raise stale_error
            try:
                filtered_preview, filtered_evaluation = await _run_once(blocked_keys)
            except (HTTPException, SmartDecisionError):
                raise stale_error from None
            if str(filtered_preview.get("preview_hash") or "").strip() != expected_hash:
                raise stale_error
            preview, evaluation = self._mark_dropped_orders(
                filtered_preview, filtered_evaluation, evaluation
            )
        elif blocked_keys and not evaluation.get("plan_blocks") and not expected_hash:
            # 评估口径（后台自动执行 / 状态展示）：仅因个别委托触发风控拦截时，
            # 剔除被拦委托并按剩余委托重新评估，避免整单被拖成 REVIEW。
            filtered_preview = None
            filtered_evaluation: dict[str, Any] = {}
            try:
                filtered_preview, filtered_evaluation = await _run_once(blocked_keys)
            except (HTTPException, SmartDecisionError):
                filtered_preview = None
            if filtered_preview is not None:
                preview, evaluation = self._mark_dropped_orders(
                    filtered_preview, filtered_evaluation, evaluation
                )

        return {
            "empty_plan": False,
            "preview": preview,
            "regime": regime,
            "evaluation": evaluation,
            "config": cfg,
            "target_exposure": target,
            "detail": "",
            "now": now,
        }

    async def evaluate_for_user(
        self,
        *,
        tenant_id: str,
        user_id: str,
        now: datetime | None = None,
        realtime: bool = True,
    ) -> dict[str, Any]:
        """按已保存的配置与绑定，完整评估一次。

        realtime 默认 True：手动评估/状态展示使用盘中实时行情（若可用）。
        """
        stored = await self.get_config(tenant_id=tenant_id, user_id=user_id)
        binding = await self._resolve_binding(
            tenant_id=tenant_id, user_id=user_id, binding=stored.get("binding") or {}
        )
        # 绑定解析已自动跟随最新推理批次；若与历史持久化绑定不一致，顺手回写，避免后续读取仍拿旧 run_id
        stored_binding = stored.get("binding") or {}
        if any(str(stored_binding.get(key) or "") != str(binding.get(key) or "") for key in ("model_id", "strategy_id", "run_id")):
            try:
                await smart_decision_persistence.save_config(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    config=stored["config"],
                    binding=binding,
                    merge_binding=True,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("smart decision binding auto refresh failed: %s", exc)
        result = await self._evaluate_core(
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=binding["model_id"],
            run_id=binding["run_id"],
            strategy_id=binding["strategy_id"],
            trading_mode="SIMULATION",
            target_exposure=None,
            config=stored["config"],
            now=now,
            realtime=realtime,
        )
        result["binding"] = binding
        if not result.get("empty_plan") and isinstance(result.get("evaluation"), dict):
            try:
                await smart_decision_persistence.save_plan_snapshot(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    evaluation=result["evaluation"],
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("smart decision plan snapshot save failed: %s", exc)
        return result

    async def verify_submission(
        self,
        *,
        tenant_id: str,
        user_id: str,
        model_id: str,
        run_id: str,
        strategy_id: str,
        trading_mode: str,
        target_exposure: float | None,
        preview_hash: str,
        allow_review: bool,
        realtime: bool = True,
    ) -> dict[str, Any]:
        """提交前服务端闸门复核。

        - 用服务端行情/环境/配置重算预案并比对 preview_hash（防篡改/过期）；
        - 评估后 HOLD 一律拒绝；REVIEW 仅允许人工提交（allow_review=True），
          自动执行必须 EXECUTE；
        - realtime 须与提交侧评估口径一致：人工提交 True，自动执行 False。
        """
        stored = await self.get_config(tenant_id=tenant_id, user_id=user_id)
        result = await self._evaluate_core(
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=model_id,
            run_id=run_id,
            strategy_id=strategy_id,
            trading_mode=trading_mode,
            target_exposure=target_exposure,
            config=stored["config"],
            expected_preview_hash=preview_hash,
            realtime=realtime,
        )
        if result.get("empty_plan"):
            raise HTTPException(status_code=400, detail=result.get("detail") or "策略计算后无可执行调仓动作")
        evaluation = result["evaluation"]
        decision = evaluation["decision"]
        headline = evaluation["headline"]
        if decision == "HOLD":
            raise SmartDecisionError("gate_blocked", f"服务端闸门复核未通过：{headline}")
        if decision == "REVIEW" and not allow_review:
            raise SmartDecisionError("gate_blocked", f"服务端闸门复核要求人工确认：{headline}")
        return result

    # ── 告警与日志写入辅助 ───────────────────────────────────────

    @staticmethod
    def _new_id(prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:16]}"

    async def _write_journal(
        self,
        *,
        tenant_id: str,
        user_id: str,
        kind: str,
        decision: str,
        regime: str,
        evaluation: dict[str, Any] | None,
        preview_hash: str,
        prediction_date: str,
        strategy_name: str,
        note: str = "",
        task_id: str | None = None,
        error: str | None = None,
        at: datetime | None = None,
    ) -> str:
        totals = (evaluation or {}).get("totals") or {}
        entry_id = self._new_id("srv")
        entry = {
            "id": entry_id,
            "at": at or _now(),
            "kind": kind,
            "decision": decision,
            "regime": regime,
            "prediction_date": prediction_date,
            "preview_hash": preview_hash,
            "strategy_name": strategy_name,
            "buy_count": int(totals.get("buy_count") or 0),
            "sell_count": int(totals.get("sell_count") or 0),
            "skipped_count": int(totals.get("skipped_count") or 0),
            "buy_amount": float(totals.get("buy_amount") or 0.0),
            "sell_amount": float(totals.get("sell_amount") or 0.0),
            "task_id": task_id,
            "error": error,
            "note": note or None,
        }
        try:
            await smart_decision_persistence.upsert_entry(
                tenant_id=tenant_id, user_id=user_id, entry=entry
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("server journal write failed: %s", exc)
        return entry_id

    async def _alert(
        self,
        *,
        tenant_id: str,
        user_id: str,
        category: str,
        level: str,
        title: str,
        message: str,
        dedupe_key: str,
        task_id: str | None = None,
        journal_id: str | None = None,
        preview_hash: str | None = None,
    ) -> dict[str, Any] | None:
        try:
            return await smart_decision_persistence.create_alert(
                tenant_id=tenant_id,
                user_id=user_id,
                category=category,
                level=level,
                title=title,
                message=message,
                dedupe_key=dedupe_key,
                task_id=task_id,
                journal_id=journal_id,
                preview_hash=preview_hash,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("alert write failed: %s", exc)
            return None

    # ── 自动执行 ─────────────────────────────────────────────────

    @staticmethod
    def _order_block_exclusions(evaluation: dict[str, Any]) -> set[str]:
        """返回订单级风控拦截的委托键集合（形如 BUY:002193.SZ）。"""
        keys: set[str] = set()
        for block in evaluation.get("order_blocks") or []:
            key = str(block.get("key") or "").strip().upper()
            if key:
                keys.add(key)
        return keys

    @staticmethod
    def _mark_dropped_orders(
        preview: dict[str, Any],
        evaluation: dict[str, Any],
        blocked_evaluation: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """记录被剔除的拦截委托，并在结论文案中说明按剩余委托执行。"""
        blocks = list(blocked_evaluation.get("order_blocks") or [])
        if not blocks:
            return preview, evaluation
        dropped = [
            {
                "key": str(b.get("key") or ""),
                "symbol": str(b.get("symbol") or ""),
                "name": str(b.get("name") or ""),
                "action_label": str(b.get("action_label") or ""),
                "details": list(b.get("details") or []),
            }
            for b in blocks
        ]
        evaluation["dropped_orders"] = dropped
        names = "、".join(
            f"{d['action_label']} {d['name'] or d['symbol']}（{d['symbol']}）" for d in dropped[:3]
        )
        suffix = f"；已剔除 {len(dropped)} 笔风控拦截委托（{names}），按剩余委托执行"
        if evaluation.get("headline"):
            evaluation["headline"] = f"{evaluation['headline']}{suffix}"
        return preview, evaluation

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._process_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._process_locks[key] = lock
        return lock

    async def auto_tick(self, *, now: datetime | None = None, force_window: bool = False) -> list[dict[str, Any]]:
        """遍历开启自动执行的用户：评估 → 复核 → 去重提交 / 记录日志 → 生成告警。"""
        moment = now or _now()
        actions: list[dict[str, Any]] = []
        configs = await smart_decision_persistence.list_auto_configs()
        for row in configs:
            tenant_id = row["tenant_id"]
            user_id = row["user_id"]
            lock = self._lock_for(f"{tenant_id}:{user_id}")
            if lock.locked():
                continue
            async with lock:
                try:
                    action = await self._auto_process_user(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        stored_config=row.get("config") or {},
                        binding=row.get("binding") or {},
                        now=moment,
                        force_window=force_window,
                    )
                except SmartDecisionError as exc:
                    action = {"user_id": user_id, "action": "error", "error": exc.message}
                    await self._alert(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        category="system",
                        level="error",
                        title="自动执行评估失败",
                        message=exc.message,
                        dedupe_key=f"eval:{moment.strftime('%Y-%m-%d')}:{exc.code}",
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.error("auto tick failed tenant=%s user=%s: %s", tenant_id, user_id, exc, exc_info=True)
                    action = {"user_id": user_id, "action": "error", "error": str(exc)}
                    await self._alert(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        category="system",
                        level="error",
                        title="自动执行评估异常",
                        message=str(exc)[:300],
                        dedupe_key=f"evalerr:{moment.strftime('%Y-%m-%d')}",
                    )
                try:
                    await smart_decision_persistence.update_run_state(
                        tenant_id=tenant_id, user_id=user_id, summary=action
                    )
                except Exception:  # noqa: BLE001
                    pass
                actions.append(action)

        # 任务失败 / 取消告警扫描（按用户去重）
        for row in configs:
            try:
                failed_alerts = await self._scan_task_failures(
                    tenant_id=row["tenant_id"], user_id=row["user_id"], now=moment
                )
                if failed_alerts:
                    for action in actions:
                        if action.get("user_id") == row["user_id"] and action.get("tenant_id") == row["tenant_id"]:
                            action["failed_alerts"] = failed_alerts
                            break
                    else:
                        actions.append(
                            {
                                "tenant_id": row["tenant_id"],
                                "user_id": row["user_id"],
                                "action": "noop",
                                "failed_alerts": failed_alerts,
                            }
                        )
            except Exception as exc:  # noqa: BLE001
                logger.debug("task failure scan failed: %s", exc)
        return actions

    async def _auto_process_user(
        self,
        *,
        tenant_id: str,
        user_id: str,
        stored_config: dict[str, Any],
        binding: dict[str, Any],
        now: datetime,
        force_window: bool = False,
    ) -> dict[str, Any]:
        cfg = engine.normalize_config(stored_config)
        window_open = force_window or engine.execution_window_open(now)
        # 机器人闭环：目标组合（每日）+ 差量调仓 + 盘中控仓/加仓。
        # 可通过配置 robot_enabled=false 退回旧的"单次 ExECUTE 预案"模式。
        if bool(stored_config.get("robot_enabled", True)) and not force_window:
            from backend.services.live_trading.services.smart_decision_robot import (
                smart_decision_robot,
            )

            return await smart_decision_robot.process_user(
                tenant_id=tenant_id,
                user_id=user_id,
                stored_config=stored_config,
                binding=binding,
                now=now,
            )
        action: dict[str, Any] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "at": _fmt_dt(now),
            "window_open": window_open,
            "action": "noop",
        }

        resolved = await self._resolve_binding(tenant_id=tenant_id, user_id=user_id, binding=binding)
        result = await self._evaluate_core(
            tenant_id=tenant_id,
            user_id=user_id,
            model_id=resolved["model_id"],
            run_id=resolved["run_id"],
            strategy_id=resolved["strategy_id"],
            trading_mode="SIMULATION",
            target_exposure=None,
            config=cfg,
            now=now,
            # 自动巡检保持上一交易日收盘口径（不使用盘中实时合成指数）
            realtime=False,
        )

        if result.get("empty_plan"):
            regime = result.get("regime") or {}
            action.update(
                {
                    "action": "no_trades",
                    "decision": "HOLD",
                    "headline": result.get("detail") or "策略未产生委托，无需执行",
                    "regime": regime.get("regime"),
                }
            )
            return action

        preview = result["preview"]
        regime = result["regime"]
        evaluation = result["evaluation"]
        decision = evaluation["decision"]
        headline = evaluation["headline"]
        preview_hash = str(evaluation.get("preview_hash") or "")
        prediction_date = str(evaluation.get("prediction_date") or "")
        strategy_name = str(evaluation.get("strategy_name") or "")
        regime_key = str(regime.get("regime") or "shock")
        target_exposure = float(result.get("target_exposure") or regime.get("exposure_target") or 0.0)

        action.update(
            {
                "decision": decision,
                "headline": headline,
                "regime": regime_key,
                "preview_hash": preview_hash,
                "prediction_date": prediction_date,
                "target_exposure": target_exposure,
                "buy_count": evaluation["totals"]["buy_count"],
                "sell_count": evaluation["totals"]["sell_count"],
                "skipped_count": evaluation["totals"]["skipped_count"],
            }
        )

        # 同一交易日、同一预案（买卖标的集合相同）已自动执行成功 → 跳过，
        # 避免成交后账户漂移导致每 30s 重复提交同一批委托；
        # 若出现新预案（含模拟盘重置后空仓重建、新信号/新策略/新环境），允许再次自动执行。
        # 注意：必须同时比对 preview_hash；只比环境+信号日+策略会把重置后的新账户
        # 误判为"今日已执行"，导致评估通过也永远不下单。
        if not force_window:
            day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            executed_today = await smart_decision_persistence.list_auto_executed_between(
                tenant_id=tenant_id,
                user_id=user_id,
                start=day_start,
                end=day_start + timedelta(days=1),
            )
            same_cycle = next(
                (
                    row
                    for row in executed_today
                    if row["regime"] == regime_key
                    and row["prediction_date"] == prediction_date
                    and row["strategy_name"] == strategy_name
                    and row["preview_hash"] == preview_hash
                ),
                None,
            )
            if same_cycle:
                action["action"] = "already_executed_today"
                action["headline"] = "同一环境与信号批次今日已完成自动执行，盘中不重复补单；出现新预案后再次评估"
                return action

        # 1) 决策日志：同一预案同一结论只记一次
        if not await smart_decision_persistence.has_entry(
            tenant_id=tenant_id,
            user_id=user_id,
            kind="decision",
            preview_hash=preview_hash,
            decision=decision,
            regime=regime_key,
        ):
            await self._write_journal(
                tenant_id=tenant_id,
                user_id=user_id,
                kind="decision",
                decision=decision,
                regime=regime_key,
                evaluation=evaluation,
                preview_hash=preview_hash,
                prediction_date=prediction_date,
                strategy_name=strategy_name,
                note=f"（后台评估）{headline}",
                at=now,
            )

        # 2) 告警：数据时效 / 闸门阻断 / 风控拦截
        today_key = now.strftime("%Y-%m-%d")
        for chk in evaluation.get("checks") or []:
            if chk.get("id") in {"signal_fresh", "index_fresh"} and chk.get("status") == "block":
                await self._alert(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    category="data_stale",
                    level="warn",
                    title="行情/信号数据滞后",
                    message=f"{chk.get('detail')}；自动执行在数据更新前会持续暂缓。",
                    dedupe_key=f"stale:{today_key}:{chk.get('id')}",
                    preview_hash=preview_hash,
                )
        if decision == "HOLD" and evaluation.get("plan_blocks"):
            blocks = evaluation["plan_blocks"]
            await self._alert(
                tenant_id=tenant_id,
                user_id=user_id,
                category="gate_blocked",
                level="error" if any(b["id"] not in {"signal_fresh", "index_fresh"} for b in blocks) else "warn",
                title="闸门阻断：自动执行已暂缓",
                message="；".join(f"{b['label']}：{b['detail']}" for b in blocks),
                dedupe_key=f"gate:{preview_hash}:{decision}",
                preview_hash=preview_hash,
            )
        if decision == "REVIEW":
            blocks = evaluation.get("order_blocks") or []
            warn_text = "；".join(
                f"{o.get('action_label', '')} {o.get('name', '')}（{o.get('symbol', '')}）：{'；'.join(o.get('details') or [])}"
                for o in blocks[:5]
            )
            warns = "；".join(f"{c['label']}：{c['detail']}" for c in (evaluation.get("warns") or []) if c.get("id") == "regime_gate")
            message = "；".join(x for x in [warns, warn_text] if x) or headline
            await self._alert(
                tenant_id=tenant_id,
                user_id=user_id,
                category="risk_blocked",
                level="warn",
                title="风控拦截：需人工确认后执行",
                message=message,
                dedupe_key=f"risk:{preview_hash}:{decision}",
                preview_hash=preview_hash,
            )

        # 3) 自动提交：仅 EXECUTE + 窗口开放 + 未提交过
        if decision != "EXECUTE":
            action["action"] = "blocked" if decision == "HOLD" else "review"
            return action
        if not window_open:
            action["action"] = "outside_window"
            return action
        if await smart_decision_persistence.has_entry(
            tenant_id=tenant_id,
            user_id=user_id,
            kind="auto_execute",
            preview_hash=preview_hash,
            ok_only=True,
        ):
            action["action"] = "already_submitted"
            return action

        from backend.services.live_trading.services.manual_execution_service import (
            manual_execution_service,
        )

        try:
            response = await manual_execution_service.create_manual_task(
                tenant_id=tenant_id,
                user_id=user_id,
                model_id=resolved["model_id"],
                run_id=resolved["run_id"],
                strategy_id=resolved["strategy_id"],
                trading_mode="SIMULATION",
                preview_hash=preview_hash,
                target_exposure=target_exposure,
                note="智能决策自动执行（后台）",
                task_source=_AUTO_TASK_SOURCE,
                trigger_mode=_AUTO_TRIGGER_MODE,
                idempotency_key=f"auto:{preview_hash}",
                allow_review=False,
                actor="server_auto",
                realtime=False,
            )
            task_id = str(response.get("task_id") or "")
            await self._write_journal(
                tenant_id=tenant_id,
                user_id=user_id,
                kind="auto_execute",
                decision=decision,
                regime=regime_key,
                evaluation=evaluation,
                preview_hash=preview_hash,
                prediction_date=prediction_date,
                strategy_name=strategy_name,
                note="智能决策自动执行（后台）",
                task_id=task_id,
                at=now,
            )
            action.update({"action": "submitted", "task_id": task_id})
        except (HTTPException, SmartDecisionError) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else exc.message
            await self._write_journal(
                tenant_id=tenant_id,
                user_id=user_id,
                kind="auto_execute",
                decision=decision,
                regime=regime_key,
                evaluation=evaluation,
                preview_hash=preview_hash,
                prediction_date=prediction_date,
                strategy_name=strategy_name,
                note="智能决策自动执行（后台）",
                error=str(detail),
                at=now,
            )
            await self._alert(
                tenant_id=tenant_id,
                user_id=user_id,
                category="auto_failed",
                level="error",
                title="自动执行提交失败",
                message=str(detail),
                dedupe_key=f"autofail:{preview_hash}",
                preview_hash=preview_hash,
            )
            action.update({"action": "submit_failed", "error": str(detail)})
        except Exception as exc:  # noqa: BLE001
            logger.error("auto submit failed: %s", exc, exc_info=True)
            await self._write_journal(
                tenant_id=tenant_id,
                user_id=user_id,
                kind="auto_execute",
                decision=decision,
                regime=regime_key,
                evaluation=evaluation,
                preview_hash=preview_hash,
                prediction_date=prediction_date,
                strategy_name=strategy_name,
                note="智能决策自动执行（后台）",
                error=str(exc)[:300],
                at=now,
            )
            await self._alert(
                tenant_id=tenant_id,
                user_id=user_id,
                category="auto_failed",
                level="error",
                title="自动执行提交失败",
                message=str(exc)[:300],
                dedupe_key=f"autofail:{preview_hash}",
                preview_hash=preview_hash,
            )
            action.update({"action": "submit_failed", "error": str(exc)[:300]})
        return action

    async def _scan_task_failures(self, *, tenant_id: str, user_id: str, now: datetime) -> int:
        from backend.services.live_trading.services.manual_execution_persistence import (
            manual_execution_persistence,
        )

        since = now - timedelta(hours=36)
        tasks = await manual_execution_persistence.list_tasks_since(
            tenant_id=tenant_id, user_id=user_id, since=since, limit=60
        )
        count = 0
        for task in tasks:
            status = str(task.get("status") or "")
            failed_count = int(task.get("failed_count") or 0)
            bad = status in {"failed", "cancelled"} or (status == "completed" and failed_count > 0)
            if not bad:
                continue
            task_id = str(task.get("task_id") or "")
            title = "执行任务失败" if status == "failed" else ("执行任务已取消" if status == "cancelled" else "执行任务部分委托失败")
            message = str(task.get("error_message") or "").strip() or (
                f"任务 {task_id} 状态 {status}，成功 {int(task.get('success_count') or 0)} 笔，失败 {failed_count} 笔"
            )
            created = await self._alert(
                tenant_id=tenant_id,
                user_id=user_id,
                category="task_failed",
                level="error" if status != "cancelled" else "warn",
                title=title,
                message=message[:500],
                dedupe_key=f"task:{task_id}:{status}:{failed_count}",
                task_id=task_id,
            )
            if created:
                count += 1
        return count

    async def snapshot_status(self, *, tenant_id: str, user_id: str) -> dict[str, Any]:
        cfg = await self.get_config(tenant_id=tenant_id, user_id=user_id)
        unread = await smart_decision_persistence.count_unread_alerts(
            tenant_id=tenant_id, user_id=user_id
        )
        now = _now()
        return {
            "server_time": _fmt_dt(now),
            "window_open": engine.execution_window_open(now),
            "auto_enabled": bool(cfg["config"].get("auto_enabled")),
            "last_run_at": cfg.get("last_run_at"),
            "last_run_summary": cfg.get("last_run_summary"),
            "unread_alerts": unread,
        }


smart_decision_service = SmartDecisionService()


def require_auth(auth: AuthContext) -> tuple[str, str]:
    return auth.tenant_id, auth.user_id
