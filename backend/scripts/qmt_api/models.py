"""QMT 数据的口径常量与纯函数（便于单测与复用）。

单位口径（实测）：

* QMT ``get_market_data_ex``：volume=手，amount=元，price=元。
* TDX ``get_market_data``：``Volume``=股，``Amount``=万元。
* 占位行（本地无该日数据）：``close=0/昨收``、``volume=0``、``suspendFlag=1``——必须丢弃。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Iterator, Sequence

SHARES_PER_HAND = 100
TDX_AMOUNT_TO_YUAN = 10000.0
VALID_DIVIDEND_TYPES = ("none", "front", "back", "front_ratio", "back_ratio")
#: 前复权（减式）在长历史上会被分红减穿成负价，超过该年数直接劝退。
FRONT_DIVIDEND_MAX_YEARS = 3
PLACEHOLDER_FLAG = 1


class BarError(ValueError):
    """行情行口径非法。"""


def as_float(value: Any) -> float | None:
    """桥字段可能是字符串/None；转不了返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def last_value(seq: Any, index: int) -> Any:
    if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes)) and index < len(seq):
        return seq[index]
    return None


def split_batches(items: Sequence[str], size: int) -> Iterator[list[str]]:
    """按批切分；``size`` 必须为正。"""
    if size <= 0:
        raise BarError("batch size 必须为正整数")
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def is_placeholder(volume: Any, close: Any) -> bool:
    """本地缺失行：量为 0 或价<=0 都不可信（见模块文档）。"""
    vol = as_float(volume)
    cl = as_float(close)
    return not vol or not cl or vol <= 0 or cl <= 0


def validate_dividend_type(value: str) -> str:
    if value not in VALID_DIVIDEND_TYPES:
        raise BarError(f"dividend_type 非法: {value}（可选 {VALID_DIVIDEND_TYPES}）")
    return value


def dividend_warning(dividend_type: str, start: str, end: str) -> str | None:
    """``front`` 跨多年会出负价；返回告警文本，None 表示无需提醒。"""
    if dividend_type != "front":
        return None
    years = _span_years(start, end)
    if years is None or years <= FRONT_DIVIDEND_MAX_YEARS:
        return None
    return (
        f"前复权(front) 跨 {years:.1f} 年：减式前复权可能被分红减成负价，"
        "长历史请改用 back_ratio 或 none"
    )


def _span_years(start: str, end: str) -> float | None:
    try:
        s = _parse_date(start)
        e = _parse_date(end or date.today().strftime("%Y%m%d"))
    except ValueError:
        return None
    return (e - s).days / 365.25


def _parse_date(text: str) -> date:
    text = str(text or "").strip()
    if len(text) < 8 or not text[:8].isdigit():
        raise ValueError(f"日期格式非法: {text}")
    return date(int(text[:4]), int(text[4:6]), int(text[6:8]))


@dataclass(frozen=True)
class Bar:
    """统一口径的日线/分钟线行（价格元、量手、额元）。"""

    code: str
    name: str
    trade_date: str
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    pre_close: float | None
    volume_hand: float | None
    amount_yuan: float | None
    suspend_flag: Any = None

    @property
    def change(self) -> float | None:
        if self.close is None or self.pre_close in (None, 0):
            return None
        return round(self.close - self.pre_close, 4)

    @property
    def change_pct(self) -> float | None:
        if self.close is None or self.pre_close in (None, 0):
            return None
        return round((self.close / self.pre_close - 1) * 100, 4)

    def as_row(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "market": self.code.split(".")[-1],
            "trade_date": self.trade_date,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "pre_close": self.pre_close,
            "change": self.change,
            "change_pct": self.change_pct,
            "volume_hand": self.volume_hand,
            "amount_yuan": self.amount_yuan,
            "suspend_flag": self.suspend_flag,
        }


def qmt_bars(code: str, name: str, records: dict, index: int) -> Bar | None:
    """从 QMT ``records`` 的第 ``index`` 根构造 Bar；占位行返回 None。"""
    dates = records.get("stime") or []
    if index >= len(dates):
        return None
    volume = last_value(records.get("volume"), index)
    close = last_value(records.get("close"), index)
    if is_placeholder(volume, close):
        return None
    return Bar(
        code=code,
        name=name,
        trade_date=str(dates[index]),
        open=as_float(last_value(records.get("open"), index)),
        high=as_float(last_value(records.get("high"), index)),
        low=as_float(last_value(records.get("low"), index)),
        close=as_float(close),
        pre_close=as_float(last_value(records.get("preClose"), index)),
        volume_hand=as_float(volume),
        amount_yuan=as_float(last_value(records.get("amount"), index)),
        suspend_flag=last_value(records.get("suspendFlag"), index),
    )


def tdx_bars(code: str, name: str, row: dict, index: int) -> Bar | None:
    """从 TDX ``Value[code]`` 数组的第 ``index`` 根构造 Bar（股→手、万元→元）。"""
    dates = row.get("Date") or []
    if index >= len(dates):
        return None
    volume_shares = last_value(row.get("Volume"), index)
    close = last_value(row.get("Close"), index)
    if is_placeholder(volume_shares, close):
        return None
    volume = as_float(volume_shares)
    amount = as_float(last_value(row.get("Amount"), index))
    return Bar(
        code=code,
        name=name,
        trade_date=str(dates[index]),
        open=as_float(last_value(row.get("Open"), index)),
        high=as_float(last_value(row.get("High"), index)),
        low=as_float(last_value(row.get("Low"), index)),
        close=as_float(close),
        pre_close=None,  # TDX 日线不带前收，需要外部（pricevol/daily）补
        volume_hand=round(volume / SHARES_PER_HAND, 2) if volume is not None else None,
        amount_yuan=round(amount * TDX_AMOUNT_TO_YUAN, 2) if amount is not None else None,
        suspend_flag=None,
    )


def coverage_by_date(rows: Iterable[dict]) -> dict[str, int]:
    """按交易日统计有效行数（用于导出后的完整性判据）。"""
    out: dict[str, int] = {}
    for row in rows:
        day = row.get("trade_date")
        if day:
            out[day] = out.get(day, 0) + 1
    return dict(sorted(out.items()))


def ms_to_trade_date(value: Any) -> str | None:
    """迅投除权因子的毫秒时间戳 → ``YYYYMMDD``（北京时间）。

    实测时间戳编码的是北京时间零点（= 前一日 16:00 UTC），
    必须按 UTC+8 取日期，否则会整体早一天。
    """
    ms = as_float(value)
    if ms is None or ms <= 0:
        return None
    from datetime import datetime, timedelta, timezone

    beijing = timezone(timedelta(hours=8))
    return datetime.fromtimestamp(ms / 1000, tz=beijing).strftime("%Y%m%d")


def dividend_rows(code: str, payload: Any) -> list[dict]:
    """``get_divid_factors`` 返回 ``{ms: [7 个数]}`` → 行列表。

    实测位含义：``[0]`` 每股分红（元）、``[1:6]`` 配股/送转等待验证、``[6]`` 复权因子。
    """
    if not isinstance(payload, dict):
        return []
    rows: list[dict] = []
    for stamp, values in payload.items():
        ex_date = ms_to_trade_date(stamp)
        if not ex_date or not isinstance(values, (list, tuple)):
            continue
        slots = [as_float(v) for v in values[:7]]
        slots += [None] * (7 - len(slots))
        rows.append(
            {
                "code": code,
                "ex_date": ex_date,
                "dividend": slots[0],
                "slot1": slots[1],
                "slot2": slots[2],
                "slot3": slots[3],
                "slot4": slots[4],
                "slot5": slots[5],
                "factor": slots[6],
            }
        )
    return sorted(rows, key=lambda r: r["ex_date"])
