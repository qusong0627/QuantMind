"""模拟盘多市场交易规则。

每个市场的交易规则差异集中在这里表达：
- 回转交易：CN T+1（当日买入锁到次日），其余 T+0
- 最小交易单位：CN 主板/创业板/北交所 100 股，科创板（688/689）200 股；
  HK 按每手股数（board lot，缺省 1 表示按标的元数据，未接入时退化为 1 股）；
  US/期货/加密 1
- 涨跌停：仅 CN 有（±10%/创业板科创板 ±20%/北交所 ±30%，见 local_market_data）
- 费用：比例佣金 + 最低佣金 + 印花税（CN 卖出 0.05%、HK 双边 0.1% 均以
  seller 单边口径简化）
- 币种：账户展示用；模拟盘金额仍以账户 base_currency 计价

symbol → 市场推断规则（infer_market）：
  0001.HK            → HK
  600036.SH / 000001 → CN
  RB0.CN / CL.FUT / Au99.99 → FUTURES
  BTCUSDT / ETHUSDT  → CRYPTO
  AAPL               → US
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import Enum

from backend.shared.stock_utils import StockCodeUtil


class Market(str, Enum):
    CN = "CN"
    HK = "HK"
    US = "US"
    FUTURES = "FUTURES"
    CRYPTO = "CRYPTO"


_MARKET_CURRENCIES: dict[Market, str] = {
    Market.CN: "CNY",
    Market.HK: "HKD",
    Market.US: "USD",
    Market.FUTURES: "CNY",
    Market.CRYPTO: "USDT",
}


@dataclass(frozen=True)
class MarketTradingRules:
    """单个市场的模拟撮合规则。"""

    market: Market
    currency: str
    # 买入是否锁定至次日可卖（T+1）
    t_plus_1: bool
    # 最小买入单位（股/张/枚）。CN 市场默认 100，科创板见 lot_size_for_symbol；
    # 其余市场 1。
    lot_size: int
    # 比例佣金（双向）
    commission_rate: float
    # 单笔最低佣金
    commission_min: float
    # 印花税率（卖出单边计提；0 表示无）
    stamp_duty_rate: float
    # 是否存在涨跌停限制（False 时行情层 limit_up/down 恒为 False）
    has_price_limit: bool

    def compute_commission(self, quantity: float, price: float, side: str) -> float:
        """按市场规则计算单笔费用（佣金 + 印花税）。"""
        gross = abs(float(quantity) * float(price))
        if gross <= 0:
            return 0.0
        fee = max(gross * self.commission_rate, self.commission_min)
        if side.lower() == "sell":
            fee += gross * self.stamp_duty_rate
        return round(fee, 2)


CN_RULES = MarketTradingRules(
    market=Market.CN,
    currency="CNY",
    t_plus_1=True,
    lot_size=100,
    commission_rate=0.0003,
    commission_min=5.0,
    stamp_duty_rate=0.0005,
    has_price_limit=True,
)
HK_RULES = MarketTradingRules(
    market=Market.HK,
    currency="HKD",
    t_plus_1=False,
    lot_size=1,
    commission_rate=0.0003,
    commission_min=3.0,
    stamp_duty_rate=0.001,
    has_price_limit=False,
)
US_RULES = MarketTradingRules(
    market=Market.US,
    currency="USD",
    t_plus_1=False,
    lot_size=1,
    commission_rate=0.0,
    commission_min=0.0,
    stamp_duty_rate=0.0,
    has_price_limit=False,
)
FUTURES_RULES = MarketTradingRules(
    market=Market.FUTURES,
    currency="CNY",
    t_plus_1=False,
    lot_size=1,
    commission_rate=0.0001,
    commission_min=0.0,
    stamp_duty_rate=0.0,
    has_price_limit=False,
)
CRYPTO_RULES = MarketTradingRules(
    market=Market.CRYPTO,
    currency="USDT",
    t_plus_1=False,
    lot_size=1,
    commission_rate=0.001,
    commission_min=0.0,
    stamp_duty_rate=0.0,
    has_price_limit=False,
)

RULES_BY_MARKET: dict[Market, MarketTradingRules] = {
    Market.CN: CN_RULES,
    Market.HK: HK_RULES,
    Market.US: US_RULES,
    Market.FUTURES: FUTURES_RULES,
    Market.CRYPTO: CRYPTO_RULES,
}


def rules_for(market: Market | str | None) -> MarketTradingRules:
    market = normalize_market(market)
    return RULES_BY_MARKET[market]


def normalize_market(market: Market | str | None) -> Market:
    if isinstance(market, Market):
        return market
    text = str(market or "").upper().strip()
    if text in {"", "CN", "A", "A_SHARE", "SSE"}:
        return Market.CN
    try:
        return Market(text)
    except ValueError:
        return Market.CN


_HK_RE = re.compile(r"^\d{1,5}\.HK$", re.IGNORECASE)
_CN_SUFFIX_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$", re.IGNORECASE)
_CN_NUMERIC_RE = re.compile(r"^\d{6}$")
_FUTURES_RE = re.compile(r"\.(CN|FUT)$", re.IGNORECASE)
_CRYPTO_RE = re.compile(r"^[A-Z0-9]+USDT$", re.IGNORECASE)
_US_TICKER_RE = re.compile(r"^[A-Z]{1,6}(\.[A-Z]{1,2})?$", re.IGNORECASE)


def infer_market(symbol: str) -> Market:
    """由标的代码推断所属市场（模拟引擎用信号代码选行情源/规则）。"""
    text = str(symbol or "").strip()
    if not text:
        return Market.CN
    if _HK_RE.fullmatch(text):
        return Market.HK
    if _CN_SUFFIX_RE.fullmatch(text) or _CN_NUMERIC_RE.fullmatch(text):
        return Market.CN
    if _FUTURES_RE.search(text):
        return Market.FUTURES
    # 上金所品种（Au99.99 / AG(T+D)）归期货
    if "(T+D)" in text.upper() or re.fullmatch(
        r"[A-Z]{2}\d{2}\.\d{2}", text, re.IGNORECASE
    ):
        return Market.FUTURES
    if _CRYPTO_RE.fullmatch(text):
        return Market.CRYPTO
    if _US_TICKER_RE.fullmatch(text):
        return Market.US
    return Market.CN


def _cn_numeric_code(symbol: str) -> str:
    """取出 A 股 6 位数字代码（兼容 SH688001 / 688001.SH / 688001）。"""
    suffix = StockCodeUtil.to_suffix(str(symbol or "").strip())
    code = suffix.split(".", 1)[0] if suffix else ""
    if len(code) == 6 and code.isdigit():
        return code
    raw = str(symbol or "").upper().strip()
    for pfx in ("SH", "SZ", "BJ"):
        if raw.startswith(pfx):
            raw = raw[len(pfx) :]
            break
    raw = raw.split(".", 1)[0]
    return raw if len(raw) == 6 and raw.isdigit() else ""


def is_star_board(symbol: str) -> bool:
    """科创板 688/689。买入下限 200 股，超出部分按 1 股递增。"""
    code = _cn_numeric_code(symbol)
    return code.startswith(("688", "689"))


def market_fill_price(
    base_price: float,
    side: str,
    slippage_bps: float,
    limit_up: float | None = None,
    limit_down: float | None = None,
) -> float:
    """Apply the simulation's slippage, cent rounding and price band."""
    direction = 1 if side == "buy" else -1
    price = round(base_price * (1 + direction * (slippage_bps / 10000)), 2)
    if limit_up and price > limit_up:
        price = round(limit_up, 2)
    if limit_down and price < limit_down:
        price = round(limit_down, 2)
    return price


def floor_buy_quantity(
    symbol: str, raw_quantity: float, lot_size: int | None = None
) -> int:
    """把目标买入量收成交易所接受的数量。科创板不是 200 的整数倍。"""
    try:
        raw = int(float(raw_quantity) // 1)
    except (TypeError, ValueError, OverflowError):
        return 0
    if raw <= 0:
        return 0
    if is_star_board(symbol):
        return raw if raw >= 200 else 0
    lot = max(1, int(lot_size or lot_size_for_symbol(symbol)))
    return (raw // lot) * lot


def normalize_sell_quantity(symbol: str, sell_qty: int, available: int) -> int:
    """科创板可卖不足 200，或卖出后剩余不足 200 时，必须一次卖光。"""
    qty = max(0, int(sell_qty))
    avail = max(0, int(available))
    qty = min(qty, avail)
    if qty <= 0 or not is_star_board(symbol):
        return qty
    if avail < 200 or 0 < avail - qty < 200:
        return avail
    return qty


def cn_order_quantity_error(
    symbol: str,
    side: str,
    quantity: int,
    available: float | None = None,
) -> str | None:
    """返回拒单原因；数量合法时返回 None。"""
    qty = int(quantity)
    if qty <= 0:
        return "quantity must be > 0"
    action = str(side or "").lower()
    if is_star_board(symbol):
        if action == "buy" and qty < 200:
            return f"科创板买入不少于200股，超出部分按1股递增，当前{quantity}"
        if action == "sell" and available is not None:
            avail = int(available)
            if avail > 0 and avail < 200 and qty != avail:
                return f"科创板可卖不足200股时须一次卖出全部{avail}股，当前{quantity}"
            leftover = avail - qty
            if avail >= 200 and 0 < leftover < 200:
                return f"科创板卖出后剩余{leftover}股不足200，须卖出全部{avail}股"
        return None
    lot = lot_size_for_symbol(symbol)
    if action == "buy" and qty % lot != 0:
        return f"CN买入须为{lot}股整手，当前{quantity}"
    return None


def lot_size_for_symbol(symbol: str, market: Market | str | None = None) -> int:
    """按标的返回买入整手。科创板 688/689 为 200，其余 A 股 100。"""
    inferred = infer_market(symbol) if market is None else normalize_market(market)
    if inferred is not Market.CN:
        return max(1, int(RULES_BY_MARKET[inferred].lot_size))

    code = _cn_numeric_code(symbol)
    if code.startswith(("688", "689")):
        return max(1, int(os.getenv("MIN_LOT_STAR_BOARD", "200")))
    return max(1, int(os.getenv("MIN_LOT_MAIN_BOARD", "100")))


def infer_market_from_symbols(symbols: list[str]) -> Market:
    """从一批信号标的推断共同市场（同一策略的信号来自同一模型/市场）。

    逐个推断后取众数；空列表回退 CN。
    """
    if not symbols:
        return Market.CN
    counts: dict[Market, int] = {}
    for sym in symbols:
        mkt = infer_market(sym)
        counts[mkt] = counts.get(mkt, 0) + 1
    return max(counts.items(), key=lambda kv: kv[1])[0]
