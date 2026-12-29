"""全市场等权合成指数与每日广度历史（本地 QuantDB）。

口径
----
- 样本：``1_kline_data/daily_backward``（后复权，全 A 含 ST，不做剔除）；
- 日收益：个股当日收盘 / 上一交易日收盘 - 1，个股收益先截尾到 ±20%
  （剔除新股首日、复权异常等极端值），再取全市场**等权均值**作为当日组合收益；
- 指数点位：自固定基点日（2021-01-04，基点 1000）起按等权日收益链式累乘，
  因此每日重算历史点位保持稳定，不会因为取数窗口滑动而漂移；
- 每日广度历史：上涨占比、涨跌中位数、成交额加权上涨占比，供广度维度评分；
- 资金分历史：读取 ``l1_l2_factors`` 主力资金（超大单+大单）日频，滚动 5 日
  口径给出每日资金分；与 ``market_context.load_fund_background`` 最新值同公式。

盘中实时：由调用方用 Redis 实时快照的中位数涨跌幅在序列末尾追加当日点位，
用实时快照计算当日广度分，不改变历史部分。
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BASE_DT = "20210104"
BASE_POINT = 1000.0
_CACHE_TTL_SEC = 600.0
_CACHE: dict[str, Any] = {"ts": 0.0, "key": None, "data": None}

_NAME = "全市场等权指数"
_METHOD = "全A等权：日收益取全市场均值（个股截尾±20%），基点 1000（2021-01-04）"
_CACHE_VERSION = 2


def _f(value: Any, default: float = 0.0) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if n != n or n in (float("inf"), float("-inf")):
        return default
    return n


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _data_dir() -> Path | None:
    try:
        from backend.services.engine.data_platform.quantdb_hub import QuantDBDataHub

        return Path(QuantDBDataHub().data_dir)
    except Exception as exc:  # noqa: BLE001
        logger.debug("composite data dir unavailable: %s", exc)
        return None


def _daily_partitions(base: Path, min_dt: str) -> list[str]:
    try:
        names = [p.name for p in base.iterdir() if p.is_dir() and p.name.startswith("dt=")]
    except OSError:
        return []
    out = []
    for name in names:
        dt = name[3:11]
        if len(dt) == 8 and dt.isdigit() and dt >= min_dt:
            out.append(dt)
    out.sort()
    return out


_BREADTH_SCORE_RULES = {
    "adv_scale": 0.25,
    "median_scale_pct": 1.2,
    "amount_up_center": 50.0,
    "amount_up_scale": 20.0,
    "w_adv": 0.40,
    "w_median": 0.30,
    "w_amount": 0.30,
}


def breadth_score_values(
    adv_ratio: float | None,
    median_pct: float | None,
    amount_up_pct: float | None = None,
) -> float | None:
    """广度分（-1~1）：上涨占比 40% + 涨跌中位数 30% + 涨额占比 30%，缺失项按权重归一。"""
    parts: list[tuple[float, float]] = []
    if adv_ratio is not None:
        parts.append(
            (
                _BREADTH_SCORE_RULES["w_adv"],
                max(-1.0, min(1.0, (adv_ratio - 0.5) / _BREADTH_SCORE_RULES["adv_scale"])),
            )
        )
    if median_pct is not None:
        parts.append(
            (
                _BREADTH_SCORE_RULES["w_median"],
                max(-1.0, min(1.0, median_pct / _BREADTH_SCORE_RULES["median_scale_pct"])),
            )
        )
    if amount_up_pct is not None:
        parts.append(
            (
                _BREADTH_SCORE_RULES["w_amount"],
                max(
                    -1.0,
                    min(
                        1.0,
                        (amount_up_pct - _BREADTH_SCORE_RULES["amount_up_center"])
                        / _BREADTH_SCORE_RULES["amount_up_scale"],
                    ),
                ),
            )
        )
    total_w = sum(w for w, _ in parts)
    if total_w <= 0:
        return None
    return sum(w * sc for w, sc in parts) / total_w


def breadth_score_from_dict(breadth: dict | None) -> float | None:
    """由宽度字典（实时快照或日线快照）计算广度分。"""
    if not breadth:
        return None

    def _f(v: object, default: float = 0.0) -> float:
        try:
            if v is None:
                return default
            return float(v)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    raw_adv = breadth.get("advance")
    advance = _f(raw_adv if raw_adv is not None else breadth.get("advance_count"))
    raw_dec = breadth.get("decline")
    decline = _f(raw_dec if raw_dec is not None else breadth.get("decline_count"))
    adv_ratio = advance / (advance + decline) if (advance + decline) > 0 else None
    median = breadth.get("median_change_pct")
    amount_up = breadth.get("amount_up_ratio")
    return breadth_score_values(
        adv_ratio,
        _f(median) if median is not None else None,
        _f(amount_up) if amount_up is not None else None,
    )


def _query_daily_rows(files: list[str]) -> list[tuple]:
    import duckdb

    con = duckdb.connect()
    try:
        con.execute("PRAGMA threads=4")
        return con.execute(
            """
            WITH src AS (
              SELECT dt, symbol, close, amount,
                     lag(close) OVER (PARTITION BY symbol ORDER BY dt) AS prev_close
              FROM read_parquet(?)
            ), rets AS (
              SELECT dt, amount,
                     CASE WHEN prev_close > 0 AND close > 0 THEN close / prev_close - 1 END AS ret
              FROM src
            )
            SELECT dt,
                   median(ret) AS median_ret,
                   avg(least(greatest(ret, -0.2), 0.2)) AS mean_ret,
                   count(*) FILTER (WHERE ret IS NOT NULL) AS n,
                   count(*) FILTER (WHERE ret > 0) AS up,
                   count(*) FILTER (WHERE ret < 0) AS down,
                   sum(amount) FILTER (WHERE ret > 0)
                     / nullif(sum(amount) FILTER (WHERE ret <> 0), 0) AS amount_up
            FROM rets
            GROUP BY dt
            ORDER BY dt
            """,
            [files],
        ).fetchall()
    finally:
        con.close()


def _cache_file(base: Path) -> Path:
    return base.parent.parent / "5_technical_derived" / "market_composite_daily.json"


def _build() -> dict[str, Any] | None:
    root = _data_dir()
    if root is None:
        return None
    base = root / "1_kline_data" / "daily_backward"
    dts = _daily_partitions(base, BASE_DT)
    if len(dts) < 80:
        return None
    last_dt = dts[-1]

    cf = _cache_file(base)
    try:
        if cf.exists():
            cached = json.loads(cf.read_text(encoding="utf-8"))
            if (
                cached.get("version") == _CACHE_VERSION
                and cached.get("base_dt") == BASE_DT
                and cached.get("last_dt") == last_dt
                and len(cached.get("dates") or []) > 80
            ):
                return cached
    except Exception as exc:  # noqa: BLE001
        logger.debug("composite cache read failed: %s", exc)

    files = [str(base / f"dt={dt}" / "data.parquet") for dt in dts if (base / f"dt={dt}" / "data.parquet").exists()]
    if len(files) < 80:
        return None
    t0 = time.time()
    rows = _query_daily_rows(files)
    logger.info("composite daily query: %d partitions in %.1fs", len(files), time.time() - t0)

    dates: list[str] = []
    closes: list[float] = []
    breadth_scores: list[float | None] = []
    point = BASE_POINT
    first = True
    for dt, med, mean_ret, n, up, down, amt_up in rows:
        if med is None or mean_ret is None:
            continue
        ds = str(int(dt))
        date_str = f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}"
        dates.append(date_str)
        if first:
            closes.append(round(point, 2))
            first = False
        else:
            point = point * (1.0 + _f(mean_ret))
            closes.append(round(point, 2))
        adv = (float(up) / float(up + down)) if (up + down) > 0 else None
        amt_ratio = float(amt_up) * 100.0 if amt_up is not None else None
        breadth_scores.append(breadth_score_values(adv, float(med) * 100.0, amt_ratio))

    # 资金分历史（按日期 as-of 对齐）
    fund_scores: list[float | None] = []
    try:
        from backend.services.live_trading.services import market_context

        fhist = market_context.load_fund_score_history()
        fmap = {str(item["date"])[:10]: float(item["score"]) for item in fhist if item.get("score") is not None}
        fdates = sorted(fmap)
        j = -1
        for d in dates:
            while j + 1 < len(fdates) and fdates[j + 1] <= d:
                j += 1
            fund_scores.append(round(fmap[fdates[j]], 4) if j >= 0 else None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("fund score history merge failed: %s", exc)
        fund_scores = [None] * len(dates)

    data = {
        "version": _CACHE_VERSION,
        "base_dt": BASE_DT,
        "last_dt": last_dt,
        "point": round(point, 2),
        "dates": dates,
        "closes": closes,
        "breadth_scores": [round(v, 4) if v is not None else None for v in breadth_scores],
        "fund_scores": fund_scores,
        "name": _NAME,
        "method": _METHOD,
        "source": "quantdb_daily_equal_weight_chain",
    }
    try:
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.debug("composite cache write failed: %s", exc)
    return data


def load_composite_series(days: int = 500, *, use_cache: bool = True) -> dict[str, Any] | None:
    """取最近 ``days`` 个交易日的等权合成指数与每日广度/资金分。"""
    now = time.time()
    if use_cache and _CACHE["data"] is not None and now - _CACHE["ts"] < _CACHE_TTL_SEC:
        full = _CACHE["data"]
    else:
        try:
            full = _build()
        except Exception as exc:  # noqa: BLE001
            logger.warning("composite series build failed: %s", exc)
            full = None
        _CACHE["ts"] = now
        _CACHE["data"] = full
    if not full:
        return None
    n = max(1, int(days))
    return {
        "dates": list(full["dates"][-n:]),
        "closes": list(full["closes"][-n:]),
        "breadth_scores": list(full["breadth_scores"][-n:]),
        "fund_scores": list(full["fund_scores"][-n:]),
        "name": _NAME,
        "method": _METHOD,
        "source": "quantdb_daily_equal_weight_chain",
        "last_dt": full.get("last_dt"),
    }


def append_realtime_point(
    series: dict[str, Any],
    *,
    as_of: str,
    quote_time: str,
    median_pct: float,
    breadth_score: float | None,
) -> dict[str, Any] | None:
    """用实时快照中位数涨跌幅在序列末尾追加当日点位；无新交易日返回 None。"""
    dates = list(series.get("dates") or [])
    closes = list(series.get("closes") or [])
    if not dates or not closes:
        return None
    day = str(as_of or "")[:10]
    if len(day) != 10 or day <= str(dates[-1])[:10]:
        return None
    pct = _f(median_pct) / 100.0
    new_close = round(float(closes[-1]) * (1.0 + pct), 2)
    b_scores = list(series.get("breadth_scores") or [])
    f_scores = list(series.get("fund_scores") or [])
    b_scores.append(round(breadth_score, 4) if breadth_score is not None else None)
    f_scores.append(f_scores[-1] if f_scores else None)
    return {
        "dates": [*dates, day],
        "closes": [*closes, new_close],
        "breadth_scores": b_scores,
        "fund_scores": f_scores,
        "pct": round(_f(median_pct), 2),
        "quote_time": quote_time,
        "as_of": day,
        "name": series.get("name") or _NAME,
        "method": series.get("method") or _METHOD,
    }
