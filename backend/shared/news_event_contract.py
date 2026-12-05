"""新闻中台 3.0 — 事件 / 信号 / 决策日志契约（唯一出处）。

纪律：
- 纯函数、无 IO；schema 与校验只在这里定义；
- 版本不可变：字段或语义变更必须升 ``*_SCHEMA_VERSION``，旧记录仍可校验/回放；
- 事件是一等公民：article 只是证据，决策只对事件做一次；
- 缺失/非法字段返回错误列表，由调用方决定降级、丢弃或拒答。

与 ``docs/资讯中心3.0_机构级新闻中台_设计与规划_20261205.md`` 对齐。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

EVENT_SCHEMA_VERSION = "news_event.v1"
SIGNAL_SCHEMA_VERSION = "news_signal.v1"
DECISION_LOG_SCHEMA_VERSION = "news_decision_log.v1"

MARKETS = ("CN", "HK", "US", "FUTURES", "UNKNOWN")
CATEGORIES = ("硬利空", "软利空", "硬利好", "治理利好", "泛利好", "泛利空", "中性")
DIRECTIONS = ("利好", "利空", "中性")
CERTAINTIES = ("rumor", "reported", "confirmed", "official")
STATUSES = ("developing", "confirmed", "retracted")
MATCH_LEVELS = ("L1", "L2", "L3", "L4")
ENTITY_ROLES = (
    "subject",
    "peer",
    "supplier",
    "customer",
    "parent",
    "subsidiary",
    "sector",
    "commodity",
)
HORIZONS = ("intraday", "T+1", "T+5", "T+20")
DECISION_LEVELS = ("P0", "P1", "P2", "WATCH", "INFO")
DECISION_ACTIONS = (
    "block_new",
    "reduce",
    "weak_reduce",
    "no_chase",
    "tilt",
    "watch",
    "none",
)

#: 既有规则/LLM 产出的中文事件类型 → 机构口径 snake_case。
#: 未登记的类型保留原值（校验只要求非空），避免历史数据被硬拒。
LEGACY_EVENT_TYPE_MAP: dict[str, str] = {
    "财务造假": "financial_fraud",
    "立案调查": "regulatory_investigation",
    "退市风险": "delisting_risk",
    "债务风险": "debt_default",
    "事故停产": "accident_outage",
    "制裁关税": "sanction_tariff",
    "监管处罚": "regulatory_penalty",
    "业绩风险": "earnings_risk",
    "减持解禁": "share_reduction",
    "质押": "share_pledge",
    "诉讼": "litigation",
    "舆情": "public_opinion_risk",
    "中标": "contract_award",
    "订单": "order_win",
    "业绩预增": "earnings_guidance_up",
    "净利润增长": "profit_growth",
    "扭亏": "turnaround",
    "扭亏为盈": "turnaround",
    "回购": "buyback",
    "增持": "insider_buy",
    "分红": "dividend",
    "并购": "mna",
    "重组": "restructuring",
    "股权激励": "equity_incentive",
    "战略合作": "strategic_cooperation",
    "问询处罚": "regulatory_inquiry",
    "减持": "share_reduction",
    "解禁": "lockup_expiry",
    "业绩": "earnings",
    "回购增持": "buyback_or_insider_buy",
    "中标订单": "contract_award",
    "涨价": "price_increase",
    "并购重组": "mna",
    "政策监管": "policy_regulation",
    "涨停": "limit_up",
    "大涨异动": "abnormal_rise",
    "跌停": "limit_down",
    "大跌异动": "abnormal_fall",
    "股东变动": "shareholder_change",
}


def canonical_event_type(value: Any) -> str:
    """中文旧类型 → 机构 snake_case；未知类型原样返回（去空白）。"""
    text = str(value or "").strip()
    return LEGACY_EVENT_TYPE_MAP.get(text, text)


def _f(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and abs(out) != float("inf") else None


def _s(value: Any) -> str:
    return str(value or "").strip()


def _parse_iso(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def canonical_json(doc: Mapping[str, Any]) -> str:
    """稳定序列化（键排序、紧凑），用于指纹/回放比对。"""
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class EventEntity:
    instrument: str
    role: str = "subject"
    match_level: str = "L2"
    name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "role": self.role,
            "match_level": self.match_level,
            "name": self.name,
        }


@dataclass(frozen=True, slots=True)
class Evidence:
    article_id: str
    quote: str
    char_start: int | None = None
    char_end: int | None = None
    source_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "article_id": self.article_id,
            "quote": self.quote,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "source_id": self.source_id,
        }


@dataclass(frozen=True, slots=True)
class NewsEvent:
    """事件簇（合同对象）。``entities`` 与 ``evidence`` 至少各一条。"""

    event_id: str
    market: str
    event_type: str
    category: str
    direction: str
    certainty: str
    status: str
    first_source: str
    first_published_at: str
    novelty: float
    severity_prior: float
    entities: tuple[EventEntity, ...] = ()
    evidence: tuple[Evidence, ...] = ()
    corroboration: Mapping[str, Any] = field(default_factory=dict)
    as_of: str = ""
    schema_version: str = EVENT_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "market": self.market,
            "event_type": self.event_type,
            "category": self.category,
            "direction": self.direction,
            "certainty": self.certainty,
            "status": self.status,
            "first_source": self.first_source,
            "first_published_at": self.first_published_at,
            "novelty": round(float(self.novelty), 4),
            "severity_prior": round(float(self.severity_prior), 4),
            "entities": [e.to_dict() for e in self.entities],
            "evidence": [e.to_dict() for e in self.evidence],
            "corroboration": dict(self.corroboration),
            "as_of": self.as_of,
            "schema_version": self.schema_version,
        }


@dataclass(frozen=True, slots=True)
class NewsSignal:
    """证券 × 交易日 × 周期 的双轨信号（风险/机会不合并）。"""

    instrument: str
    trade_date: str
    horizon: str
    risk_score: float
    opp_score: float
    confidence: float
    components: Mapping[str, Any] = field(default_factory=dict)
    model_versions: Mapping[str, str] = field(default_factory=dict)
    schema_version: str = SIGNAL_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "trade_date": self.trade_date,
            "horizon": self.horizon,
            "risk_score": round(float(self.risk_score), 4),
            "opp_score": round(float(self.opp_score), 4),
            "confidence": round(float(self.confidence), 4),
            "components": dict(self.components),
            "model_versions": dict(self.model_versions),
            "schema_version": self.schema_version,
        }


def event_fingerprint(
    *,
    market: str,
    event_type: str,
    instruments: Sequence[str],
    first_published_at: str,
    window_key: str = "",
) -> str:
    """事件稳定指纹（同一事件跨批处理得到同一 event_id）。"""
    key = canonical_json(
        {
            "market": _s(market).upper(),
            "event_type": canonical_event_type(event_type),
            "instruments": sorted({_s(x) for x in instruments if _s(x)}),
            "first_published_at": _s(first_published_at),
            "window_key": _s(window_key),
        }
    )
    return "evt_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def validate_event(doc: Mapping[str, Any]) -> list[str]:
    """校验事件合同；返回空列表表示合法。"""
    errs: list[str] = []
    for key in (
        "event_id",
        "market",
        "event_type",
        "category",
        "direction",
        "certainty",
        "status",
        "first_source",
        "first_published_at",
        "novelty",
        "severity_prior",
        "entities",
    ):
        if key not in doc:
            errs.append(f"missing:{key}")
    if errs:
        return errs

    if _s(doc.get("event_id")) == "":
        errs.append("event_id:empty")
    market = _s(doc.get("market")).upper()
    if market not in MARKETS:
        errs.append(f"market:invalid:{market}")
    if _s(doc.get("category")) not in CATEGORIES:
        errs.append(f"category:invalid:{doc.get('category')}")
    if _s(doc.get("direction")) not in DIRECTIONS:
        errs.append(f"direction:invalid:{doc.get('direction')}")
    if _s(doc.get("certainty")) not in CERTAINTIES:
        errs.append(f"certainty:invalid:{doc.get('certainty')}")
    if _s(doc.get("status")) not in STATUSES:
        errs.append(f"status:invalid:{doc.get('status')}")
    if not canonical_event_type(doc.get("event_type")):
        errs.append("event_type:empty")
    if not _s(doc.get("first_source")):
        errs.append("first_source:empty")
    if _parse_iso(doc.get("first_published_at")) is None:
        errs.append("first_published_at:invalid_iso")

    novelty = _f(doc.get("novelty"))
    if novelty is None or not 0.0 <= novelty <= 1.0:
        errs.append(f"novelty:out_of_range:{doc.get('novelty')}")
    severity = _f(doc.get("severity_prior"))
    if severity is None or not 0.0 <= severity <= 1.0:
        errs.append(f"severity_prior:out_of_range:{doc.get('severity_prior')}")

    entities = doc.get("entities")
    if not isinstance(entities, Sequence) or isinstance(entities, (str, bytes)):
        errs.append("entities:not_list")
    elif not entities:
        errs.append("entities:empty")
    else:
        for i, ent in enumerate(entities):
            if not isinstance(ent, Mapping):
                errs.append(f"entities[{i}]:not_object")
                continue
            if not _s(ent.get("instrument")):
                errs.append(f"entities[{i}]:instrument_empty")
            if _s(ent.get("role")) not in ENTITY_ROLES:
                errs.append(f"entities[{i}]:role_invalid:{ent.get('role')}")
            if _s(ent.get("match_level")) not in MATCH_LEVELS:
                errs.append(
                    f"entities[{i}]:match_level_invalid:{ent.get('match_level')}"
                )

    evidence = doc.get("evidence", [])
    if not isinstance(evidence, Sequence) or isinstance(evidence, (str, bytes)):
        errs.append("evidence:not_list")
    else:
        for i, ev in enumerate(evidence):
            if not isinstance(ev, Mapping):
                errs.append(f"evidence[{i}]:not_object")
                continue
            if not _s(ev.get("article_id")):
                errs.append(f"evidence[{i}]:article_id_empty")
            if not _s(ev.get("quote")):
                errs.append(f"evidence[{i}]:quote_empty")
    return errs


def validate_signal(doc: Mapping[str, Any]) -> list[str]:
    """校验双轨信号；risk/opp 各自 0..1，永不合并。"""
    errs: list[str] = []
    if not _s(doc.get("instrument")):
        errs.append("instrument:empty")
    date = _s(doc.get("trade_date"))
    if len(date) != 8 or not date.isdigit():
        errs.append(f"trade_date:invalid:{date}")
    if _s(doc.get("horizon")) not in HORIZONS:
        errs.append(f"horizon:invalid:{doc.get('horizon')}")
    for key in ("risk_score", "opp_score", "confidence"):
        val = _f(doc.get(key))
        if val is None or not 0.0 <= val <= 1.0:
            errs.append(f"{key}:out_of_range:{doc.get(key)}")
    return errs


def validate_decision_record(doc: Mapping[str, Any]) -> list[str]:
    """校验 append-only 决策日志记录。"""
    errs: list[str] = []
    for key in ("decision_id", "as_of", "action", "level", "instrument"):
        if not _s(doc.get(key)):
            errs.append(f"{key}:empty")
    if _s(doc.get("level")) not in DECISION_LEVELS:
        errs.append(f"level:invalid:{doc.get('level')}")
    if _s(doc.get("action")) not in DECISION_ACTIONS:
        errs.append(f"action:invalid:{doc.get('action')}")
    if _parse_iso(doc.get("as_of")) is None:
        errs.append("as_of:invalid_iso")
    conf = _f(doc.get("confidence"))
    if conf is not None and not 0.0 <= conf <= 1.0:
        errs.append(f"confidence:out_of_range:{doc.get('confidence')}")
    for key in ("event_ids", "input_article_ids"):
        val = doc.get(key, [])
        if not isinstance(val, Sequence) or isinstance(val, (str, bytes)):
            errs.append(f"{key}:not_list")
    evidence = doc.get("evidence", [])
    if not isinstance(evidence, Sequence) or isinstance(evidence, (str, bytes)):
        errs.append("evidence:not_list")
    if not isinstance(doc.get("model_versions", {}), Mapping):
        errs.append("model_versions:not_object")
    return errs


def assert_valid_event(doc: Mapping[str, Any]) -> None:
    errs = validate_event(doc)
    if errs:
        raise ValueError("invalid news event: " + "; ".join(errs))


def assert_valid_signal(doc: Mapping[str, Any]) -> None:
    errs = validate_signal(doc)
    if errs:
        raise ValueError("invalid news signal: " + "; ".join(errs))


def assert_valid_decision_record(doc: Mapping[str, Any]) -> None:
    errs = validate_decision_record(doc)
    if errs:
        raise ValueError("invalid news decision log: " + "; ".join(errs))
