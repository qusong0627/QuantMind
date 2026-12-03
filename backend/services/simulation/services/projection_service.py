"""
Simulation account projection read service.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.simulation.models.account import SimulationAccount
from backend.services.simulation.models.position_lot import SimulationPositionLot

_SH_TZ = ZoneInfo("Asia/Shanghai")


@dataclass
class ProjectionSnapshot:
    account: SimulationAccount | None
    positions: dict[str, dict[str, float]]


class SimulationProjectionService:
    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def build_account_id(
        tenant_id: str, user_id: str | int, market: str | None = None
    ) -> str:
        """PG 台账账户 id（市场化账户唯一实现委托；勿在此重造格式）。"""
        from backend.shared.simulation_account_keys import ledger_account_id

        return ledger_account_id(tenant_id, user_id, market)

    @staticmethod
    def build_cache_payload(
        *,
        account: SimulationAccount,
        positions: dict[str, dict[str, float]] | None,
        source: str,
        rebuilt_at: datetime | None = None,
        short_proceeds: float | None = None,
    ) -> dict[str, Any]:
        snapshot_dt = (
            rebuilt_at
            or getattr(account, "last_projected_at", None)
            or getattr(account, "updated_at", None)
            or getattr(account, "created_at", None)
            or datetime.now()
        )
        if snapshot_dt.tzinfo is not None:
            snapshot_dt = snapshot_dt.astimezone().replace(tzinfo=None)
        long_market_value = float(getattr(account, "long_market_value", 0.0) or 0.0)
        short_market_value = float(
            getattr(account, "short_market_value", 0.0) or 0.0
        )
        if positions:
            # 防御性补齐成本/现价别名：外部拼装的 positions 可能只有 cost_price
            # 或只有 cost，补齐后 Lua/撮合与台账侧读写各自口径都不丢。
            for _pos in positions.values():
                if not isinstance(_pos, dict):
                    continue
                _cost = _pos.get("cost", _pos.get("cost_price", 0.0))
                try:
                    _cost_f = float(_cost or 0.0)
                except (TypeError, ValueError):
                    _cost_f = 0.0
                _pos.setdefault("cost", _cost_f)
                _pos.setdefault("cost_price", _cost_f)
                _pos.setdefault("price", _pos.get("last_price", 0.0))
                _pos.setdefault("market_value", 0.0)
                _pos.setdefault("volume", 0.0)
            long_market_value, short_market_value, market_value = (
                SimulationProjectionService.summarize_position_market_value(positions)
            )
        else:
            market_value = round(long_market_value - short_market_value, 2)
        snapshot_at = snapshot_dt.isoformat()
        account_version = int(snapshot_dt.timestamp() * 1000)
        initial_equity = float(account.initial_equity or 0.0)
        cash = float(account.cash or 0.0)
        # 融券所得资金单独冻结（不在 cash 里）：payload 此前只算 cash + 净市值，
        # 每次重建都会把 short_proceeds 抹掉、权益系统性低估（2026-12-03）。
        # PG 侧 liabilities 与 short_proceeds 在开/平仓时同步增减，缺省以它为准。
        if short_proceeds is None:
            short_proceeds = float(getattr(account, "liabilities", 0.0) or 0.0)
        short_proceeds = float(short_proceeds or 0.0)
        total_asset = round(cash + short_proceeds + market_value, 2)
        # 日初基线由 EOD 逐日推进（simulation_accounts.day_open_equity）；
        # 新账户/未推进时回退建仓本金（2026-12-03）。此前这里恒写
        # initial_equity，任何直读缓存的消费者都会把「建仓以来总收益」当日收益。
        day_open_equity = float(
            getattr(account, "day_open_equity", 0.0) or initial_equity
        )
        payload = {
            "account_version": account_version,
            "snapshot_at": snapshot_at,
            "cash": cash,
            "available_cash": float(getattr(account, "available_cash", 0.0) or 0.0),
            "frozen_cash": float(getattr(account, "frozen_cash", 0.0) or 0.0),
            "short_proceeds": round(short_proceeds, 4),
            "market_value": market_value,
            "long_market_value": long_market_value,
            "short_market_value": short_market_value,
            "total_asset": total_asset,
            "equity": total_asset,
            "liabilities": float(getattr(account, "liabilities", 0.0) or 0.0),
            "maintenance_margin_ratio": float(getattr(account, "maintenance_margin_ratio", 0.0) or 0.0),
            "initial_equity": initial_equity,
            "day_open_equity": day_open_equity,
            "month_open_equity": initial_equity,
            "positions": positions or {},
            "baseline": {
                "initial_equity": initial_equity,
                "day_open_equity": day_open_equity,
                "month_open_equity": initial_equity,
            },
            "rebuild_source": source,
            "rebuilt_at": snapshot_at,
        }
        return payload

    @staticmethod
    def summarize_position_market_value(
        positions: dict[str, dict[str, float]] | None,
    ) -> tuple[float, float, float]:
        long_market_value = 0.0
        short_market_value = 0.0
        for pos in (positions or {}).values():
            if not isinstance(pos, dict):
                continue
            market_value = float(pos.get("market_value") or 0.0)
            side = str(pos.get("side") or "long").strip().lower()
            if side == "short":
                short_market_value += market_value
            else:
                long_market_value += market_value
        net_market_value = round(long_market_value - short_market_value, 2)
        return (
            round(long_market_value, 2),
            round(short_market_value, 2),
            net_market_value,
        )

    async def load_projection(
        self,
        *,
        tenant_id: str,
        user_id: str | int,
        latest_price_loader,
        market: str | None = None,
    ) -> ProjectionSnapshot:
        # 市场化账户：账户行按市场维度取（market=None 显式默认 CN，与 id 无后缀约定一致）
        account_id = self.build_account_id(tenant_id, user_id, market)
        account = await self.db.get(SimulationAccount, account_id)
        positions = await self._load_positions_from_lots(
            account_id=account_id,
            latest_price_loader=latest_price_loader,
            market=market,
        )
        return ProjectionSnapshot(account=account, positions=positions)

    async def _load_positions_from_lots(
        self,
        *,
        account_id: str,
        latest_price_loader,
        market: str | None = None,
    ) -> dict[str, dict[str, float]]:
        from sqlalchemy import func as sa_func

        stmt = (
            select(
                SimulationPositionLot,
            )
            .where(
                SimulationPositionLot.account_id == account_id,
                SimulationPositionLot.status == "open",
                SimulationPositionLot.quantity_remaining > 0,
            )
            .order_by(
                SimulationPositionLot.symbol.asc(),
                SimulationPositionLot.position_side.asc(),
                SimulationPositionLot.open_date.asc().nullsfirst(),
                SimulationPositionLot.id.asc(),
            )
        )
        if market is not None:
            # T-P1-04：按市场过滤（修跨市场串账——HK 重建不再灌入 CN 持仓）；
            # 历史行 market 为 NULL，按 CN 口径（COALESCE）。market=None 保留全市场旧行为。
            from backend.shared.ledger_contract import normalize_ledger_market

            stmt = stmt.where(
                sa_func.coalesce(SimulationPositionLot.market, "CN")
                == normalize_ledger_market(market)
            )
        lots = list((await self.db.execute(stmt)).scalars().all())
        if not lots:
            return {}

        symbols = sorted(
            {
                str(lot.symbol).strip().upper()
                for lot in lots
                if str(lot.symbol).strip()
            }
        )
        price_pairs = await asyncio.gather(
            *[latest_price_loader(symbol) for symbol in symbols],
            return_exceptions=True,
        )
        price_map: dict[str, float] = {}
        for symbol, value in zip(symbols, price_pairs, strict=True):
            price_map[symbol] = float(value) if isinstance(value, (int, float)) else 0.0

        grouped: dict[tuple[str, str], dict[str, float]] = {}
        as_of_date = date.today()
        for lot in lots:
            normalized_symbol = str(lot.symbol or "").strip().upper()
            side = str(lot.position_side or "long").strip().lower()
            qty = float(lot.quantity_remaining or 0.0)
            if not normalized_symbol or qty <= 0:
                continue
            key = (normalized_symbol, side)
            bucket = grouped.setdefault(
                key,
                {
                    "quantity": 0.0,
                    "available_quantity": 0.0,
                    "cost_amount": 0.0,
                },
            )
            bucket["quantity"] += qty
            bucket["cost_amount"] += float(lot.cost_amount or 0.0) * (
                qty / float(lot.quantity_open or qty or 1.0)
            )
            bucket["available_quantity"] += self._lot_available_quantity(
                lot,
                as_of_date=as_of_date,
            )

        positions: dict[str, dict[str, float]] = {}
        for (normalized_symbol, side), bucket in grouped.items():
            qty = float(bucket["quantity"] or 0.0)
            if not normalized_symbol or qty <= 0:
                continue
            price = float(price_map.get(normalized_symbol) or 0.0)
            total_cost = float(bucket["cost_amount"] or 0.0)
            cost_price = total_cost / qty if qty > 0 else 0.0
            market_value = round(price * qty, 2) if price > 0 else 0.0
            key = (
                normalized_symbol
                if side == "long"
                else f"{normalized_symbol}:short"
            )
            cost_rounded = round(cost_price, 4) if cost_price > 0 else 0.0
            positions[key] = {
                "symbol": normalized_symbol,
                "volume": qty,
                "available_volume": float(bucket["available_quantity"] or 0.0),
                "frozen_volume": max(
                    0.0,
                    round(qty - float(bucket["available_quantity"] or 0.0), 6),
                ),
                "price": round(price, 4) if price > 0 else 0.0,
                "last_price": round(price, 4) if price > 0 else 0.0,
                "market_value": market_value,
                # 口径统一：live Redis 持仓用 `cost`（Lua/撮合读写），台账侧用
                # `cost_price`。双写别名，任一入口重建 Redis 都不丢成本口径。
                "cost": cost_rounded,
                "cost_price": cost_rounded,
                "side": side,
            }
        return positions

    async def load_available_quantities(
        self,
        *,
        tenant_id: str,
        user_id: str | int,
        as_of_date: date | None = None,
    ) -> dict[tuple[str, str], float]:
        """Return ledger-derived sellable quantities grouped by symbol and side."""
        account_id = self.build_account_id(tenant_id, user_id)
        stmt = select(SimulationPositionLot).where(
            SimulationPositionLot.account_id == account_id,
            SimulationPositionLot.status == "open",
            SimulationPositionLot.quantity_remaining > 0,
        )
        lots = list((await self.db.execute(stmt)).scalars().all())
        target_date = as_of_date or datetime.now(_SH_TZ).date()
        quantities: dict[tuple[str, str], float] = {}
        for lot in lots:
            symbol = str(lot.symbol or "").strip().upper()
            side = str(lot.position_side or "long").strip().lower()
            if not symbol:
                continue
            key = (symbol, side)
            quantities[key] = quantities.get(key, 0.0) + self._lot_available_quantity(
                lot,
                as_of_date=target_date,
            )
        return {key: round(value, 6) for key, value in quantities.items()}

    @staticmethod
    def _lot_available_quantity(
        lot: SimulationPositionLot,
        *,
        as_of_date: date,
    ) -> float:
        qty = max(0.0, float(lot.quantity_remaining or 0.0))
        if qty <= 0:
            return 0.0
        side = str(lot.position_side or "long").strip().lower()
        if side != "long":
            return qty
        open_dt = lot.open_date
        if isinstance(open_dt, datetime):
            # Ledger timestamps are stored as naive UTC. T+1 is based on the
            # exchange-local trade date, not UTC's calendar date.
            if open_dt.tzinfo is None:
                open_dt = open_dt.replace(tzinfo=timezone.utc)
            open_trade_date = open_dt.astimezone(_SH_TZ).date()
            if open_trade_date >= as_of_date:
                return 0.0
        return qty
