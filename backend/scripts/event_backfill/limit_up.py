"""从 QuantDB 不复权日线派生涨停/跌停事件与市场宽度（2010+）。

口径与局限：
- 涨停价按交易所规则对昨收做四舍五入（Decimal ROUND_HALF_UP），容差 0.0051 元。
- 候选涨跌幅：主板 10%、ST 5%、创业板 10%（2020-08-24 前）/20%（之后）、
  科创板 20%、北交所 30%；ST 不依赖名单，靠「5% 档位命中」推断。
- 不含涨停原因/封单/首封时间（这些只有 2019-04+ 的 zzshare 源）。
- 实测 QuantDB daily_unadjusted 2010–2015 含退市股（有成交的日期），无幸存者偏差。
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal, ROUND_HALF_UP

import duckdb
import pandas as pd

from . import store

GEM_REFORM_DATE = 20200824
ST_PIT_START = 20160104
_BOARD_CACHE: dict[str, str] = {}

EVENT_COLUMNS = [
    "date",
    "symbol",
    "close",
    "pre_close",
    "pct_chg",
    "limit_pct",
    "streak",
    "board",
    "is_st_guess",
    "source",
]


def board_of(symbol: str) -> str:
    """返回 SH / STAR / SZ / GEM / BJ。"""
    cached = _BOARD_CACHE.get(symbol)
    if cached:
        return cached
    code, _, suffix = symbol.partition(".")
    if suffix == "BJ" or code.startswith(("4", "8")):
        b = "BJ"
    elif code.startswith("688"):
        b = "STAR"
    elif code.startswith("300") or code.startswith("301"):
        b = "GEM"
    elif code.startswith("6"):
        b = "SH"
    else:
        b = "SZ"
    _BOARD_CACHE[symbol] = b
    return b


def candidate_ratios(symbol: str, date_int: int, is_st: bool = False) -> list[int]:
    """该股票在该日的涨跌停幅度候选（百分数）。

    5% 档只在确认 ST 时启用（主板/创业板改革前）；非 ST 股用 5% 档会把
    「恰好收在 +5%」的普通波动误判成涨停。
    """
    b = board_of(symbol)
    if b == "BJ":
        return [30]
    if b == "STAR":
        return [20]
    if b == "GEM":
        base = 20 if date_int >= GEM_REFORM_DATE else 10
        return [base, 5] if (is_st and date_int < GEM_REFORM_DATE) else [base]
    return [10, 5] if is_st else [10]


def load_st_map() -> dict[tuple[str, int], bool]:
    """2016+ 的 ST PIT 快照 → {(symbol, date): is_st}。"""
    p = store.QUANTDB_DIR / "2_base_sector" / "st_pit" / "st_pit.parquet"
    if not p.is_file():
        return {}
    df = pd.read_parquet(p, columns=["symbol", "time", "is_st"])
    return {
        (str(s), int(t)): bool(v)
        for s, t, v in zip(df["symbol"], df["time"], df["is_st"], strict=False)
    }


def limit_price(prev_close: float, ratio: int) -> float:
    """交易所口径：昨收 × (1 ± ratio%)，四舍五入到 0.01。"""
    p = Decimal(str(prev_close)) * (Decimal(1) + Decimal(ratio) / Decimal(100))
    return float(p.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def detect_limit(
    prev_close: float, close: float, symbol: str, date_int: int, is_st: bool = False
) -> tuple[int, str] | None:
    """命中涨停返回 (ratio, 'up')，命中跌停返回 (ratio, 'down')。"""
    if not prev_close or prev_close <= 0 or not close or close <= 0:
        return None
    for ratio in candidate_ratios(symbol, date_int, is_st):
        if abs(close - limit_price(prev_close, ratio)) <= 0.0051:
            return ratio, "up"
        down = limit_price(prev_close, -ratio)
        if abs(close - down) <= 0.0051:
            return ratio, "down"
    return None


def _load_day(con: duckdb.DuckDBPyConnection, date_int: int) -> pd.DataFrame:
    path = (
        store.QUANTDB_DIR
        / "1_kline_data"
        / "daily_unadjusted"
        / f"dt={date_int}"
        / "data.parquet"
    )
    if not path.is_file():
        return pd.DataFrame()
    return con.execute(
        f"SELECT symbol, close, amount FROM read_parquet('{path}')"
    ).fetchdf()


def ensure_source_column() -> dict:
    """旧分区归一化：补齐 EVENT_COLUMNS 与 ``source='quantdb'``（不覆盖已有值）。"""
    updated = 0
    for p in sorted(store.event_dir().glob("limit_up_events/dt=*/data.parquet")):
        df = pd.read_parquet(p)
        before = list(df.columns)
        had_source = "source" in df.columns
        source_null = had_source and df["source"].isna().any()
        if not had_source:
            df["source"] = "quantdb"
        else:
            df["source"] = df["source"].fillna("quantdb")
        df = df.reindex(columns=EVENT_COLUMNS)
        casts = {
            "date": "int64",
            "symbol": "string",
            "close": "float64",
            "pre_close": "float64",
            "pct_chg": "float64",
            "limit_pct": "int64",
            "streak": "int64",
            "board": "string",
            "is_st_guess": "boolean",
            "source": "string",
        }
        for col, typ in casts.items():
            df[col] = df[col].astype(typ)
        if had_source and not source_null and before == list(df.columns):
            continue
        store.write_partition("limit_up_events", int(p.parent.name.split("=")[1]), df)
        updated += 1
    return {"job": "normalize_source", "partitions_updated": updated}


def run_derived(
    start: int = 20100101, end: int = 20991231, resume: bool = True
) -> dict:
    """逐日派生涨停事件与市场宽度。返回统计。"""
    cp = store.Checkpoint()
    con = duckdb.connect()
    days = store.trading_days(start, end)
    prev_close: dict[str, float] = {}
    prev_seen: dict[str, int] = {}
    streak: dict[str, int] = {}
    recent: dict[str, deque] = {}
    st_map = load_st_map()
    prev_day: int | None = None
    done = skipped = events_total = down_total = 0

    try:
        for day in days:
            if resume and cp.status("derived_day", str(day)) == "done":
                prev_day = day
                skipped += 1
                # 断点续跑：重放当日收盘与已落盘涨停事件的连板数，续接状态
                df = _load_day(con, day)
                for sym, close in zip(df["symbol"], df["close"], strict=False):
                    prev_close[sym] = float(close)
                    prev_seen[sym] = day
                ev_path = (
                    store.event_dir() / "limit_up_events" / f"dt={day}" / "data.parquet"
                )
                if ev_path.is_file():
                    try:
                        ev = pd.read_parquet(ev_path, columns=["symbol", "streak"])
                    except Exception:  # noqa: BLE001 — 旧版空分区没有列，视为无事件
                        ev = pd.DataFrame()
                    if "symbol" in ev.columns:
                        for sym, s in zip(ev["symbol"], ev["streak"], strict=False):
                            streak[sym] = int(s)
                continue

            df = _load_day(con, day)
            if df.empty:
                cp.mark("derived_day", str(day), "missing")
                prev_day = day
                continue

            rows = []
            pcts: list[float] = []
            day_down = 0
            for sym, close in zip(df["symbol"], df["close"], strict=False):
                close = float(close)
                pc = prev_close.get(sym)
                pct = (close / pc - 1) * 100 if pc and pc > 0 else None
                if pct is not None:
                    pcts.append(pct)
                hist = recent.get(sym)
                if day >= ST_PIT_START and st_map:
                    # st_pit 只含 ST 记录：未命中 = 非 ST
                    st_flag = st_map.get((sym, day), False)
                else:  # 2016 前无 ST PIT：近 20 日出现 >5.6% 波动即非 ST
                    st_flag = not any(x > 5.6 for x in (hist or ()))
                hit = (
                    detect_limit(pc, close, sym, day, is_st=st_flag)
                    if pct is not None
                    else None
                )
                if hit and hit[1] == "up":
                    s = streak.get(sym, 0) + 1 if prev_seen.get(sym) == prev_day else 1
                    streak[sym] = s
                    rows.append(
                        {
                            "date": day,
                            "symbol": sym,
                            "close": close,
                            "pre_close": pc,
                            "pct_chg": round(pct, 4),
                            "limit_pct": hit[0],
                            "streak": s,
                            "board": board_of(sym),
                            "is_st_guess": hit[0] == 5,
                            "source": "quantdb",
                        }
                    )
                else:
                    streak[sym] = 0
                if hit and hit[1] == "down":
                    day_down += 1
                    down_total += 1
                if pct is not None:
                    recent.setdefault(sym, deque(maxlen=20)).append(abs(pct))

            ev = pd.DataFrame(rows, columns=EVENT_COLUMNS)
            store.write_partition("limit_up_events", day, ev)
            events_total += len(ev)

            breadth = pd.DataFrame(
                [
                    {
                        "date": day,
                        "n_symbols": len(df),
                        "up_count": int(sum(p > 0 for p in pcts)) if pcts else 0,
                        "down_count": int(sum(p < 0 for p in pcts)) if pcts else 0,
                        "flat_count": int(sum(p == 0 for p in pcts)) if pcts else 0,
                        "limit_up_count": len(ev),
                        "limit_down_count": day_down,
                        "max_streak": int(ev["streak"].max()) if len(ev) else 0,
                        "median_pct": round(float(pd.Series(pcts).median()), 4)
                        if pcts
                        else None,
                        "amount_wan": round(float(df["amount"].sum()), 2),
                    }
                ]
            )
            store.write_partition("breadth", day, breadth)

            for sym, close in zip(df["symbol"], df["close"], strict=False):
                prev_close[sym] = float(close)
                prev_seen[sym] = day
            prev_day = day
            cp.mark("derived_day", str(day), "done")
            done += 1
    finally:
        con.close()
        cp.close()

    stats = {
        "job": "derived",
        "days_total": len(days),
        "days_done": done,
        "days_skipped": skipped,
        "limit_up_events": events_total,
        "limit_down_hits": down_total,
        "first_day": days[0] if days else None,
        "last_day": days[-1] if days else None,
    }
    store.update_manifest(
        "derived_limit_up",
        {
            "source": "QuantDB daily_unadjusted",
            "start": stats["first_day"],
            "end": stats["last_day"],
            "caveats": [
                "派生口径：收盘价=涨停价（Decimal 四舍五入，容差 0.0051）",
                "无涨停原因/封单/首封时间/炸板",
                "实测 QuantDB daily_unadjusted 2010-2015 含退市股（有成交日），无幸存者偏差",
            ],
            "stats": stats,
        },
    )
    return stats
