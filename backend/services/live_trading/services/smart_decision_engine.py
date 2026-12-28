"""决策中心服务端闸门评估引擎。

与前端 ``electron/src/features/smart-decision/{regime,policy}.ts`` 同口径移植：
服务端自动执行、提交复核、告警都需要在无浏览器参与时独立得出同样的
市场环境（regime）、闸门检查与 EXECUTE / REVIEW / HOLD 结论。
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

# ── 常量（与前端 regime.ts / policy.ts 保持一致） ─────────────────

REGIME_ORDER = ["attack", "shock", "defense", "crisis"]
REGIME_LABEL = {"attack": "进攻", "shock": "震荡", "defense": "防守", "crisis": "危机"}
# 多维环境权重（v2）：趋势 + 动量来自全市场等权合成指数，广度/资金来自市场结构，
# 波动/回撤仍由合成指数计算；缺失维度在评分时按剩余权重归一。
REGIME_WEIGHTS = {
    "trend": 0.24,
    "momentum": 0.14,
    "breadth": 0.20,
    "fund": 0.14,
    "volatility": 0.10,
    "drawdown": 0.18,
}
REGIME_MODEL_VERSION = "v2_multi_dim"
BREADTH_SCORE_RULES = {
    "adv_scale": 0.25,
    "median_scale_pct": 1.2,
    "amount_up_center": 50.0,
    "amount_up_scale": 20.0,
    "w_adv": 0.40,
    "w_median": 0.30,
    "w_amount": 0.30,
}
SCORE_CUTS = {"attack": 0.4, "shock": -0.1, "defense": -0.4}
CRISIS_DRAWDOWN = -0.15
MIN_HISTORY = 65
FORWARD_DAYS = 5
FORWARD_WINDOW = 250
TIMELINE_TAIL = 120
OVERLAY_RULES = {
    "advance_ratio_min": 0.35,
    "limit_down_max": 30,
    "broken_ratio_max_pct": 40.0,
    "median_change_min_pct": -1.5,
    "amount_up_ratio_min": 40.0,
    "large_amount_up_ratio_min": 40.0,
    "min_flags": 2,
}
FUND_RULES = {
    "main_ratio_5d_min_pct": -1.0,
    "inflow_breadth_5d_min_pct": 35.0,
}
CN_TZ = timezone(timedelta(hours=8))

DEFAULT_CONFIG: dict[str, Any] = {
    "index_code": "000300.SH",
    "exposure": {"attack": 1.0, "shock": 0.7, "defense": 0.4, "crisis": 0.2},
    "exposure_tolerance": 0.1,
    "max_single_weight": 0.15,
    "drawdown_limit": 0.1,
    "liquidity_warn_ratio": 0.03,
    "liquidity_block_ratio": 0.1,
    "price_gap_warn": 0.03,
    "stale_trading_days": 2,
    "auto_enabled": False,
    "exclude_st": True,
}


def _f(value: Any, default: float = 0.0) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(n) or math.isinf(n):
        return default
    return n


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off", ""}:
        return False
    return default


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """接受 camelCase（前端 DecisionConfig）或 snake_case，输出 snake_case 配置。"""
    raw = dict(raw or {})
    cfg = {**DEFAULT_CONFIG, "exposure": dict(DEFAULT_CONFIG["exposure"])}
    aliases = {
        "index_code": ("indexCode", "index_code"),
        "exposure_tolerance": ("exposureTolerance", "exposure_tolerance"),
        "max_single_weight": ("maxSingleWeight", "max_single_weight"),
        "drawdown_limit": ("drawdownLimit", "drawdown_limit"),
        "liquidity_warn_ratio": ("liquidityWarnRatio", "liquidity_warn_ratio"),
        "liquidity_block_ratio": ("liquidityBlockRatio", "liquidity_block_ratio"),
        "price_gap_warn": ("priceGapWarn", "price_gap_warn"),
        "stale_trading_days": ("staleTradingDays", "stale_trading_days"),
        "auto_enabled": ("autoEnabled", "auto_enabled"),
        "exclude_st": ("excludeSt", "exclude_st"),
    }
    for key, names in aliases.items():
        for name in names:
            if name in raw and raw[name] is not None:
                value = raw[name]
                if key in {"index_code"}:
                    s = str(value).strip()
                    if s:
                        cfg[key] = s
                elif key in {"auto_enabled", "exclude_st"}:
                    cfg[key] = _as_bool(value, bool(DEFAULT_CONFIG[key]))
                elif key == "stale_trading_days":
                    cfg[key] = int(_f(value, DEFAULT_CONFIG[key]))
                else:
                    cfg[key] = _f(value, DEFAULT_CONFIG[key])
                break
    exp_raw = raw.get("exposure")
    if isinstance(exp_raw, dict):
        for key in REGIME_ORDER:
            if key in exp_raw and exp_raw[key] is not None:
                cfg["exposure"][key] = max(0.0, min(1.0, _f(exp_raw[key], cfg["exposure"][key])))
    return cfg


# ── 日期工具 ─────────────────────────────────────────────────────


def _to_date(value: str) -> datetime | None:
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d")
    except Exception:
        return None


def previous_weekday(d: datetime) -> datetime:
    cur = d - timedelta(days=1)
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur


def expected_data_date(now: datetime) -> str:
    is_weekday = now.weekday() < 5
    after_close = now.hour * 60 + now.minute >= 15 * 60 + 30
    if is_weekday and after_close:
        return now.strftime("%Y-%m-%d")
    return previous_weekday(now).strftime("%Y-%m-%d")


def weekdays_between(earlier: str, later: str) -> int:
    start = _to_date(earlier)
    end = _to_date(later)
    if not start or not end or end <= start:
        return 0
    count = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            count += 1
        cur += timedelta(days=1)
    return count


def execution_window_open(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= minutes <= 15 * 60


# ── 市场环境（regime.ts 移植） ───────────────────────────────────


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _std(xs: list[float]) -> float:
    if not xs:
        return 0.0
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


def _clamp(value: float, lo: float, hi: float) -> float:
    return min(hi, max(lo, value))


def regime_from_score(score: float, drawdown: float) -> str:
    if drawdown <= CRISIS_DRAWDOWN:
        return "crisis"
    if score >= SCORE_CUTS["attack"]:
        return "attack"
    if score >= SCORE_CUTS["shock"]:
        return "shock"
    if score >= SCORE_CUTS["defense"]:
        return "defense"
    return "crisis"


def _downgrade(regime: str) -> str:
    idx = REGIME_ORDER.index(regime) if regime in REGIME_ORDER else 0
    return REGIME_ORDER[min(idx + 1, len(REGIME_ORDER) - 1)]


def breadth_score_from_values(
    adv_ratio: float | None,
    median_pct: float | None,
    amount_up_pct: float | None = None,
) -> float | None:
    """广度分（-1~1）：上涨占比 40% + 涨跌中位数 30% + 涨额占比 30%，缺失项按权重归一。"""
    parts: list[tuple[float, float]] = []
    if adv_ratio is not None:
        parts.append(
            (
                BREADTH_SCORE_RULES["w_adv"],
                _clamp((adv_ratio - 0.5) / BREADTH_SCORE_RULES["adv_scale"], -1.0, 1.0),
            )
        )
    if median_pct is not None:
        parts.append(
            (
                BREADTH_SCORE_RULES["w_median"],
                _clamp(median_pct / BREADTH_SCORE_RULES["median_scale_pct"], -1.0, 1.0),
            )
        )
    if amount_up_pct is not None:
        parts.append(
            (
                BREADTH_SCORE_RULES["w_amount"],
                _clamp(
                    (amount_up_pct - BREADTH_SCORE_RULES["amount_up_center"])
                    / BREADTH_SCORE_RULES["amount_up_scale"],
                    -1.0,
                    1.0,
                ),
            )
        )
    total_w = sum(w for w, _ in parts)
    if total_w <= 0:
        return None
    return sum(w * sc for w, sc in parts) / total_w


def breadth_score_from_dict(breadth: dict[str, Any] | None) -> float | None:
    """由宽度字典（实时快照或日线快照）计算广度分。"""
    if not breadth:
        return None
    raw_adv = breadth.get("advance")
    advance = _f(raw_adv if raw_adv is not None else breadth.get("advance_count"))
    raw_dec = breadth.get("decline")
    decline = _f(raw_dec if raw_dec is not None else breadth.get("decline_count"))
    adv_ratio = advance / (advance + decline) if (advance + decline) > 0 else None
    median = breadth.get("median_change_pct")
    amount_up = breadth.get("amount_up_ratio")
    return breadth_score_from_values(
        adv_ratio,
        _f(median) if median is not None else None,
        _f(amount_up) if amount_up is not None else None,
    )


def _weighted_score(parts: list[tuple[float, float | None]]) -> float:
    total_w = 0.0
    acc = 0.0
    for weight, value in parts:
        if value is None:
            continue
        total_w += weight
        acc += weight * value
    return acc / total_w if total_w > 0 else 0.0


def _compose_score(
    trend: float,
    momentum: float,
    breadth_score: float | None,
    fund_score: float | None,
    volatility: float,
    drawdown: float,
) -> float:
    return _weighted_score(
        [
            (REGIME_WEIGHTS["trend"], trend),
            (REGIME_WEIGHTS["momentum"], momentum),
            (REGIME_WEIGHTS["breadth"], breadth_score),
            (REGIME_WEIGHTS["fund"], fund_score),
            (REGIME_WEIGHTS["volatility"], volatility),
            (REGIME_WEIGHTS["drawdown"], drawdown),
        ]
    )


def _build_index_points(
    closes: list[float],
    breadth_scores: list[float | None] | None = None,
    fund_scores: list[float | None] | None = None,
) -> list[dict[str, Any] | None]:
    rets = [0.0 if i == 0 else (closes[i] / closes[i - 1] - 1) for i in range(len(closes))]
    vol20: list[float | None] = [
        (_std(rets[i - 19 : i + 1]) * math.sqrt(252)) if i >= 20 else None
        for i in range(len(closes))
    ]
    points: list[dict[str, Any] | None] = []
    for i, close in enumerate(closes):
        if i < MIN_HISTORY:
            points.append(None)
            continue
        ma20 = _mean(closes[i - 19 : i + 1])
        ma60 = _mean(closes[i - 59 : i + 1])
        ma20_five = _mean(closes[i - 24 : i - 4])
        slope5 = ma20 / ma20_five - 1
        trend = _clamp(
            (
                _clamp((close / ma20 - 1) / 0.02, -1, 1)
                + _clamp((ma20 / ma60 - 1) / 0.03, -1, 1)
                + _clamp(slope5 / 0.01, -1, 1)
            )
            / 3,
            -1,
            1,
        )
        ret20 = close / closes[i - 20] - 1
        momentum = _clamp(ret20 / 0.05, -1, 1)
        vol = vol20[i] if vol20[i] is not None else 0.0
        window = [v for v in vol20[max(0, i - 249) : i + 1] if v is not None]
        vol_pct = (
            len([v for v in window if v <= vol]) / len(window) if len(window) >= 60 else 0.5
        )
        volatility = _clamp((0.5 - vol_pct) * 2, -1, 1)
        high60 = max(closes[i - 59 : i + 1])
        dd60 = close / high60 - 1
        drawdown = _clamp((dd60 + 0.075) / 0.045, -1, 1)
        b_score = breadth_scores[i] if breadth_scores and i < len(breadth_scores) else None
        f_score = fund_scores[i] if fund_scores and i < len(fund_scores) else None
        if b_score is not None:
            b_score = _clamp(_f(b_score), -1.0, 1.0)
        if f_score is not None:
            f_score = _clamp(_f(f_score), -1.0, 1.0)
        score = _compose_score(trend, momentum, b_score, f_score, volatility, drawdown)
        points.append(
            {
                "idx": i,
                "score": score,
                "trend": trend,
                "momentum": momentum,
                "breadth": b_score,
                "fund": f_score,
                "volatility": volatility,
                "drawdown": drawdown,
                "ma20": ma20,
                "ma60": ma60,
                "slope5": slope5,
                "ret20": ret20,
                "dd60": dd60,
                "vol20": vol,
                "vol_pct": vol_pct,
                "regime": regime_from_score(score, dd60),
            }
        )
    return points


def _breadth_flags(breadth: dict[str, Any] | None) -> list[str]:
    if not breadth:
        return []
    flags: list[str] = []
    advance = _f(breadth.get("advance"))
    decline = _f(breadth.get("decline"))
    total = advance + decline
    if total > 0:
        ratio = advance / total
        if ratio < OVERLAY_RULES["advance_ratio_min"]:
            flags.append(
                f"上涨家数占比 {ratio * 100:.1f}%，低于 {OVERLAY_RULES['advance_ratio_min'] * 100:.0f}%"
            )
    limit_down = _f(breadth.get("limit_down"))
    if limit_down >= OVERLAY_RULES["limit_down_max"]:
        flags.append(
            f"跌停 {int(limit_down)} 家，达到 {int(OVERLAY_RULES['limit_down_max'])} 家警戒线"
        )
    broken = _f(breadth.get("broken_ratio_pct"))
    if broken >= OVERLAY_RULES["broken_ratio_max_pct"]:
        flags.append(
            f"涨停炸板率 {broken:.1f}%，达到 {OVERLAY_RULES['broken_ratio_max_pct']:.0f}% 警戒线"
        )
    median = breadth.get("median_change_pct")
    if median is not None and _f(median) <= OVERLAY_RULES["median_change_min_pct"]:
        flags.append(
            f"涨跌中位数 {_f(median):.2f}%，个股普遍下跌"
        )
    amount_up = _f(breadth.get("amount_up_ratio"))
    if amount_up > 0 and amount_up < OVERLAY_RULES["amount_up_ratio_min"]:
        flags.append(
            f"涨额占比 {amount_up:.1f}%，成交额偏向下跌股"
        )
    large_up = _f(breadth.get("large_amount_up_ratio"))
    if large_up > 0 and large_up < OVERLAY_RULES["large_amount_up_ratio_min"]:
        flags.append(
            f"大额股上涨占比 {large_up:.1f}%，大资金偏弱"
        )
    return flags


def _fund_flags(fund: dict[str, Any] | None) -> list[str]:
    """资金背景（日频主力资金）降档信号。"""
    if not fund:
        return []
    flags: list[str] = []
    ratio5 = fund.get("main_ratio_5d_pct")
    if ratio5 is not None and _f(ratio5) <= FUND_RULES["main_ratio_5d_min_pct"]:
        flags.append(
            f"近5日主力净流出占成交额 {abs(_f(ratio5)):.2f}%，大资金持续净流出"
        )
    inflow5 = fund.get("inflow_breadth_5d_pct")
    if inflow5 is not None and _f(inflow5) < FUND_RULES["inflow_breadth_5d_min_pct"]:
        flags.append(
            f"主力净流入家数占比 {_f(inflow5):.1f}%，低于 {FUND_RULES['inflow_breadth_5d_min_pct']:.0f}%"
        )
    return flags


def compute_regime(
    *,
    dates: list[str],
    closes: list[float],
    breadth: dict[str, Any] | None,
    config: dict[str, Any] | None = None,
    realtime: dict[str, Any] | None = None,
    fund: dict[str, Any] | None = None,
    breadth_scores: list[float | None] | None = None,
    fund_scores: list[float | None] | None = None,
    reference: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """计算市场环境（v2 多维评分，主口径为全市场等权合成指数）。

    维度：趋势、动量（合成指数）＋广度、资金（市场结构）＋波动、回撤（合成指数），
    加权求和后映射为 attack / shock / defense / crisis；宽度与资金的极端信号仍
    保留“硬闸门”降一档保护。返回精简版 RegimeState（前端展示由前端同口径计算）。
    """
    cfg = normalize_config(config)
    n = len(closes)
    if n < MIN_HISTORY + 1 or len(dates) < n:
        return None
    points = _build_index_points(closes, breadth_scores, fund_scores)
    latest = points[n - 1]
    if not latest:
        return None
    as_of = str(dates[n - 1])[:10]

    # 最新一日广度分：盘中实时优先用实时快照重算；否则沿用历史分序列
    latest_b = latest.get("breadth")
    if realtime and breadth:
        live_b = breadth_score_from_dict(breadth)
        if live_b is not None:
            latest_b = round(_clamp(live_b, -1.0, 1.0), 4)
    latest_f = latest.get("fund")
    if fund and fund.get("score") is not None:
        latest_f = round(_clamp(_f(fund.get("score")), -1.0, 1.0), 4)

    latest = dict(latest)
    latest["breadth"] = latest_b
    latest["fund"] = latest_f
    latest["score"] = _compose_score(
        latest["trend"], latest["momentum"], latest_b, latest_f, latest["volatility"], latest["drawdown"]
    )
    latest["regime"] = regime_from_score(latest["score"], latest["dd60"])

    flags = _breadth_flags(breadth) + _fund_flags(fund)
    trade_date = str((breadth or {}).get("trade_date") or "")[:10]
    overlay_applied = bool(breadth) and trade_date == as_of
    overlay_triggered = overlay_applied and len(flags) >= OVERLAY_RULES["min_flags"]
    regime = _downgrade(latest["regime"]) if overlay_triggered else latest["regime"]

    # 维度依据文案
    adv_ratio = None
    if breadth:
        adv = _f(breadth.get("advance"))
        dec = _f(breadth.get("decline"))
        adv_ratio = adv / (adv + dec) if (adv + dec) > 0 else None
    median_pct = (breadth or {}).get("median_change_pct")
    breadth_summary_parts: list[str] = []
    if adv_ratio is not None:
        breadth_summary_parts.append(f"上涨占比 {adv_ratio * 100:.1f}%")
    if median_pct is not None:
        breadth_summary_parts.append(f"涨跌中位数 {_f(median_pct):+.2f}%")
    breadth_summary = " · ".join(breadth_summary_parts) if breadth_summary_parts else "宽度数据暂不可用"
    breadth_detail_parts: list[str] = []
    if breadth and breadth.get("amount_up_ratio") is not None:
        breadth_detail_parts.append(f"涨额占比 {_f(breadth.get('amount_up_ratio')):.1f}%")
    if breadth and breadth.get("large_amount_up_ratio") is not None:
        breadth_detail_parts.append(f"大额股上涨 {_f(breadth.get('large_amount_up_ratio')):.1f}%")
    breadth_detail = " · ".join(breadth_detail_parts)

    if fund and fund.get("window_days"):
        fund_summary = (
            f"近{int(fund.get('window_days') or 0)}日主力 {_f(fund.get('main_net_5d_yi')):+.1f} 亿"
            f"（占成交额 {_f(fund.get('main_ratio_5d_pct')):+.2f}%）"
        )
        fund_detail = (
            f"单日主力 {_f(fund.get('latest_main_net_yi')):+.1f} 亿"
            f" · 净流入家数 {_f(fund.get('latest_inflow_breadth_pct')):.1f}%"
        )
    else:
        fund_summary = "资金数据暂不可用"
        fund_detail = ""

    schedule = [
        (
            "trend",
            "趋势",
            latest["trend"],
            REGIME_WEIGHTS["trend"],
            f"等权指数较 MA20 {(closes[n - 1] / latest['ma20'] - 1) * 100:+.1f}%",
            f"MA20 {latest['ma20']:.2f} · MA60 {latest['ma60']:.2f} · MA20 五日斜率 {latest['slope5'] * 100:+.2f}%",
        ),
        ("momentum", "动量", latest["momentum"], REGIME_WEIGHTS["momentum"], f"20 日涨跌幅 {latest['ret20'] * 100:+.1f}%", ""),
        (
            "breadth",
            "广度",
            latest_b if latest_b is not None else 0.0,
            REGIME_WEIGHTS["breadth"] if latest_b is not None else 0.0,
            breadth_summary,
            breadth_detail,
        ),
        (
            "fund",
            "资金",
            latest_f if latest_f is not None else 0.0,
            REGIME_WEIGHTS["fund"] if latest_f is not None else 0.0,
            fund_summary,
            fund_detail,
        ),
        (
            "volatility",
            "波动",
            latest["volatility"],
            REGIME_WEIGHTS["volatility"],
            f"20 日年化波动率 {latest['vol20'] * 100:.1f}%",
            f"近 250 日分位 {latest['vol_pct'] * 100:.0f}%",
        ),
        ("drawdown", "回撤", latest["drawdown"], REGIME_WEIGHTS["drawdown"], f"距 60 日高点 {latest['dd60'] * 100:+.1f}%", ""),
    ]
    dimensions = [
        {"key": k, "label": label, "score": round(score, 6), "weight": weight, "summary": summary, "detail": detail}
        for k, label, score, weight, summary, detail in schedule
    ]
    result = {
        "index_code": "ALL_A_EQ",
        "index_name": "全市场等权指数",
        "model_version": REGIME_MODEL_VERSION,
        "as_of": as_of,
        "latest_close": closes[n - 1],
        "ma20": latest["ma20"],
        "ma60": latest["ma60"],
        "score": round(latest["score"], 6),
        "index_regime": latest["regime"],
        "regime": regime,
        "overlay_flags": flags,
        "overlay_applied": overlay_applied,
        "dimensions": dimensions,
        "breadth_score": latest_b,
        "fund_score": latest_f,
        "weights": dict(REGIME_WEIGHTS),
        "exposure_target": cfg["exposure"].get(regime, 0.4),
        "fund_background": fund,
        "reference": reference,
    }
    if realtime:
        result.update(
            {
                "realtime": True,
                "quote_time": str(realtime.get("quote_time") or ""),
                "index_name": "全市场等权指数",
                "index_pct": realtime.get("index_pct"),
                "breadth_source": str((breadth or {}).get("source") or "realtime"),
            }
        )
    else:
        result["realtime"] = False
    return result


# ── 委托与计划闸门（policy.ts 移植） ─────────────────────────────


def _worst(statuses: list[str]) -> str:
    if "block" in statuses:
        return "block"
    if "warn" in statuses:
        return "warn"
    return "pass"


def limit_pct_for(symbol: str, name: str | None = None, is_st: bool | None = None) -> float:
    st = (
        bool(is_st)
        if is_st is not None
        else (
            bool(re.match(r"^(?:S?\*?ST)", name or "", flags=re.IGNORECASE))
            or "退" in (name or "")
        )
    )
    if st:
        return 0.05
    code = str(symbol or "").split(".")[0]
    if re.match(r"^(300|301|688)", code):
        return 0.2
    if re.match(r"^(8|4|92)", code):
        return 0.3
    return 0.1


def _average_amount(bars: list[dict[str, Any]], days: int = 20) -> float | None:
    amounts = [float(b.get("amount") or 0) for b in bars[-days:] if _f(b.get("amount")) > 0]
    if not amounts:
        return None
    return (sum(amounts) / len(amounts)) * 10_000


def _lookup(mapping: dict[str, Any], symbol: str) -> Any:
    if symbol in mapping:
        return mapping[symbol]
    code = str(symbol or "").split(".")[0]
    if code and code in mapping:
        return mapping[code]
    return None


def judge_order(
    *,
    order: dict[str, Any],
    side: str,
    signal: dict[str, Any] | None,
    bars: list[dict[str, Any]],
    position: dict[str, Any] | None,
    total_asset: float,
    config: dict[str, Any],
    st_symbols: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    cfg = config
    symbol = str(order.get("symbol") or "").strip()
    quantity = _f(order.get("quantity"), 0.0)
    price = _f(order.get("price") or order.get("reference_price"), 0.0)
    notional = _f(order.get("estimated_notional"), price * quantity)
    name = str(order.get("name") or (signal or {}).get("stock_name") or symbol or "--")
    current_volume = _f(order.get("current_volume"), _f((position or {}).get("volume"), 0.0))
    available_volume = _f((position or {}).get("available_volume"), current_volume)
    weight_pct = (notional / total_asset) * 100 if total_asset > 0 else 0.0
    post_qty = current_volume + quantity if side == "BUY" else max(0.0, current_volume - quantity)
    post_weight_pct = ((post_qty * price) / total_asset) * 100 if total_asset > 0 else 0.0

    last = bars[-1] if bars else None
    prev = bars[-2] if len(bars) >= 2 else None
    close = _f(last.get("close")) if last else None
    change_pct = (
        (close / _f(prev.get("close")) - 1)
        if last and prev and _f(prev.get("close")) > 0 and close
        else None
    )
    avg_amount20 = _average_amount(bars)
    liquidity_ratio = (notional / avg_amount20) if avg_amount20 and notional > 0 else None

    checks: list[dict[str, str]] = []
    _sym_key = symbol.strip().upper()
    _st_set = st_symbols or frozenset()
    is_st = (
        bool(re.match(r"^(?:S?\*?ST)", name or "", flags=re.IGNORECASE))
        or "退" in (name or "")
        or _sym_key in _st_set
        or _sym_key.split(".")[0] in _st_set
    )
    limit = limit_pct_for(symbol, name, is_st=is_st)

    def pct_text(v: float, digits: int = 1) -> str:
        return f"{v * 100:.{digits}f}%"

    def signed_pct(v: float, digits: int = 2) -> str:
        return f"{v * 100:+.{digits}f}%"

    if change_pct is None:
        checks.append({"id": "limit", "label": "涨跌停", "status": "warn", "detail": "无近期 K 线，涨跌停未校验"})
    elif side == "BUY" and change_pct >= limit - 0.005:
        checks.append({"id": "limit", "label": "涨跌停", "status": "block", "detail": f"最近交易日涨幅 {signed_pct(change_pct)}，接近涨停，次日买入成交不确定"})
    elif side == "SELL" and change_pct <= -(limit - 0.005):
        checks.append({"id": "limit", "label": "涨跌停", "status": "block", "detail": f"最近交易日跌幅 {signed_pct(change_pct)}，接近跌停，卖出可能无法成交"})
    elif abs(change_pct) >= limit * 0.8:
        checks.append({"id": "limit", "label": "涨跌停", "status": "warn", "detail": f"最近交易日涨跌 {signed_pct(change_pct)}，接近停板（限 {limit * 100:.0f}%）"})
    else:
        checks.append({"id": "limit", "label": "涨跌停", "status": "pass", "detail": f"最近交易日涨跌 {signed_pct(change_pct)}"})

    exclude_st = cfg.get("exclude_st", DEFAULT_CONFIG["exclude_st"]) is not False
    if side == "BUY" and is_st and exclude_st:
        checks.append({"id": "st", "label": "ST 过滤", "status": "block", "detail": "风险警示股禁止买入（配置已开启剔除 ST）"})
    elif side == "BUY" and is_st:
        checks.append({"id": "st", "label": "ST 过滤", "status": "pass", "detail": "配置已关闭剔除 ST，按策略信号执行"})
    else:
        checks.append({"id": "st", "label": "ST 过滤", "status": "pass", "detail": "卖出不受限制" if is_st else "非风险警示股"})

    if side == "SELL":
        if current_volume <= 0 or quantity > available_volume:
            checks.append({"id": "sellable", "label": "可卖数量", "status": "block", "detail": f"计划卖出 {int(quantity)}，可卖 {int(available_volume)}"})
        else:
            checks.append({"id": "sellable", "label": "可卖数量", "status": "pass", "detail": f"计划卖出 {int(quantity)}，可卖 {int(available_volume)}"})

    if side == "BUY":
        cap = cfg["max_single_weight"] * 100
        if post_weight_pct > cap:
            checks.append({"id": "weight", "label": "单票上限", "status": "block", "detail": f"成交后权重 {post_weight_pct:.2f}%，超过 {cap:.0f}%"})
        else:
            checks.append({"id": "weight", "label": "单票上限", "status": "pass", "detail": f"成交后权重 {post_weight_pct:.2f}%"})

    if liquidity_ratio is None:
        checks.append({"id": "liquidity", "label": "流动性", "status": "warn", "detail": "无成交额数据，流动性未校验"})
    elif liquidity_ratio >= cfg["liquidity_block_ratio"]:
        checks.append({"id": "liquidity", "label": "流动性", "status": "block", "detail": f"委托金额占 20 日均成交额 {pct_text(liquidity_ratio)}，超过 {pct_text(cfg['liquidity_block_ratio'], 0)}"})
    elif liquidity_ratio >= cfg["liquidity_warn_ratio"]:
        checks.append({"id": "liquidity", "label": "流动性", "status": "warn", "detail": f"委托金额占 20 日均成交额 {pct_text(liquidity_ratio)}，建议分批"})
    else:
        checks.append({"id": "liquidity", "label": "流动性", "status": "pass", "detail": f"委托金额占 20 日均成交额 {pct_text(liquidity_ratio)}"})

    if close and price > 0:
        gap = price / close - 1
        if abs(gap) > cfg["price_gap_warn"]:
            checks.append({"id": "price_gap", "label": "价格偏离", "status": "warn", "detail": f"参考价较最新收盘 {signed_pct(gap)}"})
        else:
            checks.append({"id": "price_gap", "label": "价格偏离", "status": "pass", "detail": f"参考价较最新收盘 {signed_pct(gap)}"})

    if not signal:
        checks.append({"id": "signal", "label": "模型信号", "status": "warn", "detail": "未匹配到模型信号明细"})
    else:
        checks.append({"id": "signal", "label": "模型信号", "status": "pass", "detail": f"全市场排名 #{signal.get('display_rank', '--')}"})

    return {
        "key": f"{side}:{symbol}",
        "symbol": symbol,
        "name": name,
        "side": side,
        "action_label": "买入" if side == "BUY" else "卖出",
        "quantity": quantity,
        "price": price,
        "notional": notional,
        "weight_pct": weight_pct,
        "post_weight_pct": post_weight_pct,
        "close": close,
        "change_pct": change_pct,
        "avg_amount20": avg_amount20,
        "liquidity_ratio": liquidity_ratio,
        "fusion_score": (signal or {}).get("fusion_score", order.get("fusion_score")),
        "display_rank": (signal or {}).get("display_rank"),
        "industry": (signal or {}).get("industry"),
        "status": _worst([c["status"] for c in checks]),
        "checks": checks,
    }


def evaluate_plan(
    *,
    preview: dict[str, Any],
    account: dict[str, Any] | None,
    klines: dict[str, list[dict[str, Any]]],
    signals: dict[str, dict[str, Any]],
    regime: dict[str, Any],
    config: dict[str, Any] | None = None,
    drawdown_pct: float | None = None,
    now: datetime | None = None,
    st_symbols: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    cfg = normalize_config(config)
    now = now or datetime.now(CN_TZ)
    ctx = preview.get("strategy_context") or {}
    snap = preview.get("account_snapshot") or {}
    account = account or {}
    total_asset = _f(account.get("total_asset") or snap.get("total_asset"), 0.0) or 1.0
    market_value = _f(account.get("market_value", snap.get("market_value")), 0.0)
    available_cash = _f(account.get("available_cash", snap.get("available_cash")), 0.0)

    positions: dict[str, dict[str, float]] = {}
    raw_positions = account.get("positions") or {}
    if isinstance(raw_positions, dict):
        pos_items = [dict(v or {}, symbol=k) for k, v in raw_positions.items()]
    elif isinstance(raw_positions, list):
        pos_items = [dict(p or {}) for p in raw_positions]
    else:
        pos_items = []
    for pos in pos_items:
        symbol = str(pos.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        value = {
            "volume": _f(pos.get("volume") or pos.get("quantity"), 0.0),
            "available_volume": _f(pos.get("available_volume", pos.get("volume")), 0.0),
        }
        positions.setdefault(symbol, value)
        code = symbol.split(".")[0]
        if code:
            positions.setdefault(code, value)

    raw_orders = [
        (o, "SELL") for o in (preview.get("sell_orders") or [])
    ] + [
        (o, "BUY") for o in (preview.get("buy_orders") or [])
    ]
    judged: list[dict[str, Any]] = []
    for order, side in raw_orders:
        symbol = str(order.get("symbol") or "")
        code = symbol.split(".")[0]
        judged.append(
            judge_order(
                order=order,
                side=side,
                signal=_lookup(signals, symbol) or _lookup(signals, code),
                bars=_lookup(klines, symbol) or _lookup(klines, code) or [],
                position=_lookup(positions, symbol) or _lookup(positions, code),
                total_asset=total_asset,
                config=cfg,
                st_symbols=st_symbols,
            )
        )
    judged.sort(key=lambda o: (0 if o["side"] == "SELL" else 1, -o["notional"]))

    order_keys = {o["key"] for o in judged}
    skipped_by_key: dict[str, dict[str, Any]] = {}
    for item in preview.get("skipped_items") or []:
        symbol = str(item.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        side = "SELL" if str(item.get("action") or "").upper() == "SELL" else "BUY"
        key = f"{side}:{symbol}"
        if key in order_keys:
            continue
        reason = str(item.get("reason") or "未生成委托").strip() or "未生成委托"
        existing = skipped_by_key.get(key)
        if existing:
            if reason not in (existing.get("skip_reason") or ""):
                existing["skip_reason"] = f"{existing['skip_reason']}；{reason}"
            continue
        code = symbol.split(".")[0]
        signal = _lookup(signals, symbol) or _lookup(signals, code)
        skipped_by_key[key] = {
            "key": f"skipped:{key}",
            "symbol": symbol,
            "name": str((signal or {}).get("stock_name") or symbol),
            "side": side,
            "action_label": "买入" if side == "BUY" else "卖出",
            "quantity": 0,
            "price": 0.0,
            "notional": 0.0,
            "weight_pct": 0.0,
            "post_weight_pct": 0.0,
            "fusion_score": (signal or {}).get("fusion_score"),
            "display_rank": (signal or {}).get("display_rank"),
            "industry": (signal or {}).get("industry"),
            "status": "skipped",
            "checks": [],
            "skip_reason": reason,
            "skip_source": str(item.get("source") or ""),
        }
    skipped_orders = sorted(
        skipped_by_key.values(),
        key=lambda o: (0 if o["side"] == "SELL" else 1, -(_f(o.get("fusion_score"), -1e9))),
    )

    buys = [o for o in judged if o["side"] == "BUY"]
    sells = [o for o in judged if o["side"] == "SELL"]
    buy_amount = sum(o["notional"] for o in buys)
    sell_amount = sum(o["notional"] for o in sells)
    now_exposure = market_value / total_asset if total_asset else 0.0
    post_exposure = (market_value + buy_amount - sell_amount) / total_asset if total_asset else 0.0
    target = _f(regime.get("exposure_target"), 0.4)
    tolerance = cfg["exposure_tolerance"]
    scaling = preview.get("risk_scaling") or {}
    scaled_applied = bool(scaling.get("applied"))
    raw_post_exposure = (
        _f(scaling.get("raw_post_exposure"), post_exposure)
        if scaling
        else post_exposure
    )

    expected = expected_data_date(now)
    checks: list[dict[str, str]] = []

    prediction_date = str(ctx.get("prediction_trade_date") or "")
    if not prediction_date:
        checks.append({"id": "signal_fresh", "label": "信号时效", "status": "block", "detail": "预案缺少预测交易日"})
    else:
        lag = weekdays_between(prediction_date, expected)
        if lag > cfg["stale_trading_days"]:
            checks.append({"id": "signal_fresh", "label": "信号时效", "status": "block", "detail": f"预测日 {prediction_date} 落后应有数据日 {expected} {lag} 个交易日"})
        else:
            checks.append({"id": "signal_fresh", "label": "信号时效", "status": "pass", "detail": f"预测日 {prediction_date}，应有数据日 {expected}"})

    index_as_of = str(regime.get("as_of") or "")
    index_lag = weekdays_between(index_as_of, expected)
    if index_lag > cfg["stale_trading_days"]:
        checks.append({"id": "index_fresh", "label": "行情时效", "status": "block", "detail": f"{regime.get('index_name') or regime.get('index_code', '')} 最新 {index_as_of}，落后 {index_lag} 个交易日"})
    elif regime.get("realtime"):
        name_text = f"{regime.get('index_name', '')}，" if regime.get("index_name") else ""
        checks.append(
            {
                "id": "index_fresh",
                "label": "行情时效",
                "status": "pass",
                "detail": f"{regime.get('index_name') or regime.get('index_code', '')} 盘中实时（{name_text}{regime.get('quote_time', '')}）",
            }
        )
    else:
        checks.append({"id": "index_fresh", "label": "行情时效", "status": "pass", "detail": f"{regime.get('index_name') or regime.get('index_code', '')} 最新 {index_as_of}"})

    regime_key = str(regime.get("regime") or "shock")
    if buys:
        if regime_key == "crisis":
            checks.append({"id": "regime_gate", "label": "环境准入", "status": "pass", "detail": f"危机环境限仓 {target * 100:.0f}%，目标仓位内允许建仓，由仓位闸门约束"})
        elif regime_key == "defense":
            checks.append({"id": "regime_gate", "label": "环境准入", "status": "warn", "detail": "防守环境新开仓需人工确认"})
        else:
            checks.append({"id": "regime_gate", "label": "环境准入", "status": "pass", "detail": f"{REGIME_LABEL.get(regime_key, regime_key)}环境允许开仓"})
    else:
        checks.append({"id": "regime_gate", "label": "环境准入", "status": "pass", "detail": "本次仅卖出，不增加风险敞口"})

    if buys and post_exposure > target + tolerance:
        detail = (
            f"按环境目标 {target * 100:.0f}% 调仓后仓位仍为 {post_exposure * 100:.1f}%（原始预案 {raw_post_exposure * 100:.1f}%），超过目标 + 容差 {tolerance * 100:.0f}%，已拦截"
            if scaled_applied
            else f"策略原始预案后仓位 {post_exposure * 100:.0f}%，超过目标 {target * 100:.0f}% + 容差 {tolerance * 100:.0f}%，已拦截"
        )
        checks.append({"id": "exposure", "label": "仓位目标", "status": "block", "detail": detail})
    else:
        detail = (
            f"策略原始预案后仓位 {raw_post_exposure * 100:.1f}%，已按环境目标 {target * 100:.0f}% 自动调仓至 {post_exposure * 100:.1f}%"
            if scaled_applied
            else f"策略原始预案后仓位 {post_exposure * 100:.0f}%，目标 {target * 100:.0f}%"
        )
        checks.append({"id": "exposure", "label": "仓位目标", "status": "pass", "detail": detail})

    if buys:
        if drawdown_pct is None:
            checks.append({"id": "drawdown", "label": "回撤熔断", "status": "warn", "detail": "无净值历史，回撤熔断未校验"})
        elif drawdown_pct >= cfg["drawdown_limit"]:
            checks.append({"id": "drawdown", "label": "回撤熔断", "status": "block", "detail": f"账户自峰值回撤 {drawdown_pct * 100:.1f}%，达到 {cfg['drawdown_limit'] * 100:.0f}% 熔断线"})
        else:
            checks.append({"id": "drawdown", "label": "回撤熔断", "status": "pass", "detail": f"账户自峰值回撤 {drawdown_pct * 100:.1f}%"})
    else:
        checks.append({"id": "drawdown", "label": "回撤熔断", "status": "pass", "detail": "本次仅卖出，不触发熔断"})

    remaining_raw = (preview.get("summary") or {}).get("estimated_remaining_cash")
    remaining = _f(remaining_raw, 0.0) if remaining_raw is not None else None
    if remaining is not None and remaining < -1:
        checks.append({"id": "cash", "label": "资金充足", "status": "block", "detail": f"预计缺口 {fmt_money(-remaining)}"})
    else:
        checks.append({"id": "cash", "label": "资金充足", "status": "pass", "detail": f"可用资金 {fmt_money(available_cash)}"})

    plan_block = next((c for c in checks if c["status"] == "block"), None)
    review_warn = next((c for c in checks if c["id"] == "regime_gate" and c["status"] == "warn"), None)
    order_blocks = [o for o in judged if o["status"] == "block"]

    if not judged:
        decision = "HOLD"
        headline = (
            f"策略未产生委托，{len(skipped_orders)} 只标的未生成委托"
            if skipped_orders
            else "策略未产生委托，无需执行"
        )
    elif plan_block:
        decision = "HOLD"
        headline = f"暂缓执行：{plan_block['detail']}"
    elif review_warn or order_blocks:
        decision = "REVIEW"
        headline = (
            f"需人工确认：{review_warn['detail']}"
            if review_warn
            else f"需人工确认：{len(order_blocks)} 笔委托触发风控拦截"
        )
    else:
        decision = "EXECUTE"
        headline = f"{REGIME_LABEL.get(regime_key, regime_key)}环境，买入 {len(buys)} 笔、卖出 {len(sells)} 笔，全部通过风控闸门"

    gap = max(0.0, target - post_exposure) if target > 0 else 0.0
    # 整手取整后剩余预算通常在一个最小手数以内；差额超过 0.2% 即视为整手约束导致未达目标
    lot_limited = bool(scaling.get("lot_limited")) or (gap > 0.002 and bool(scaling.get("lot_capped")))

    return {
        "decision": decision,
        "headline": headline,
        "checks": checks,
        "plan_blocks": [c for c in checks if c["status"] == "block"],
        "warns": [c for c in checks if c["status"] == "warn"],
        "order_blocks": [
            {
                "key": o["key"],
                "symbol": o["symbol"],
                "name": o["name"],
                "action_label": o["action_label"],
                "details": [c["detail"] for c in o["checks"] if c["status"] == "block"],
            }
            for o in order_blocks
        ],
        "orders": judged + skipped_orders,
        "exposure": {
            "now": now_exposure,
            "post": post_exposure,
            "raw_post": raw_post_exposure,
            "target": target,
            "tolerance": tolerance,
            "scaled": scaled_applied,
            "scale": _f(scaling.get("scale"), 1.0),
            "applied_target": (
                _f(scaling.get("target_exposure"), target) if scaling else None
            ),
            "lot_limited": lot_limited,
            "target_gap": round(gap, 6),
        },
        "totals": {
            "total_asset": total_asset,
            "available_cash": available_cash,
            "market_value": market_value,
            "buy_amount": buy_amount,
            "sell_amount": sell_amount,
            "buy_count": len(buys),
            "sell_count": len(sells),
            "skipped_count": len(skipped_orders),
            "drawdown_pct": drawdown_pct,
        },
        "preview_hash": str(preview.get("preview_hash") or ""),
        "prediction_date": prediction_date,
        "run_id": str(ctx.get("run_id") or ""),
        "model_id": str(ctx.get("model_id") or ""),
        "strategy_id": str(ctx.get("strategy_id") or ""),
        "strategy_name": str(ctx.get("strategy_name") or ""),
    }


def fmt_money(value: float | None) -> str:
    if value is None:
        return "--"
    n = float(value)
    a = abs(n)
    if a >= 100_000_000:
        return f"{n / 100_000_000:.2f} 亿"
    if a >= 10_000:
        return f"{n / 10_000:.2f} 万"
    return f"{n:,.0f}"
