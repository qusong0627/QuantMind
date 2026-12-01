"""因子行业/规模中性化（P1-1）：残差 IC 与信息保留率。

**回答的问题**：因子的 RankIC 是不是只是「小市值 + 某行业」的代理？
做法：每个抽样截面把因子对 ``log(流通市值) + 行业哑变量`` 回归，取残差再算
RankIC；与原始 IC 比较得到 ``retention = |IC_resid| / |IC_raw|``。

口径与局限（如实写进结果）：
- 抽样最近 ≤250 个交易日中的 ≤12 个截面（不跑全历史，成本可控）；
- 行业映射用本地申万映射（**当前快照，非 PIT**）——只能回答「现在是不是行业
  代理」，不能回答「历史上每个时点」；结果带 ``industry_pit=False``；
- 市值用同日 valuation.parquet 的 ``float_mv``；缺当日文件时向前找 ≤7 天；
- 任一截面样本 < 30 只或行业 < 5 个 → 跳过该截面并计数；有效截面 < 5 → 缺省。

缓存：``<dataset>/report/neutral_ic_cache.json``，签名含数据集 + 抽样日 + 公式版本。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

NEUTRAL_FORMULA_VERSION = 2  # v2：收益改从 daily_forward 读（因子面板无 close 列）
NEUTRAL_CACHE_NAME = "neutral_ic_cache.json"
MAX_SAMPLE_DAYS = 12
LOOKBACK_DAYS = 250
MIN_CROSS_SECTION = 30
MIN_INDUSTRIES = 5
MIN_VALID_DATES = 5


def _dataset_quantdb_root(dataset_dir: Path | str) -> Path:
    return Path(dataset_dir).parents[1]


def _partitions(root: Path, view: str) -> list[Path]:
    base = root / view
    if not base.is_dir():
        return []
    return sorted(p for p in base.glob("dt=*") if (p / "data.parquet").is_file())


def sample_days(partitions: list[Path], *, lookback: int = LOOKBACK_DAYS, n: int = MAX_SAMPLE_DAYS) -> list[Path]:
    """最近 ``lookback`` 个分区内等距抽 ``n`` 个（保持时间序）。"""
    tail = partitions[-int(lookback) :]
    if len(tail) <= n:
        return tail
    idx = np.linspace(0, len(tail) - 1, num=int(n)).round().astype(int)
    return [tail[i] for i in sorted(set(idx.tolist()))]


def _valuation_for_day(valuation_parts: list[Path], day: str) -> Path | None:
    """同日 valuation；缺则向前找 ≤7 个自然日内的最近分区。"""
    same = [p for p in valuation_parts if p.name == f"dt={day}"]
    if same:
        return same[0]
    earlier = [p for p in valuation_parts if p.name < f"dt={day}"]
    if not earlier:
        return None
    candidate = earlier[-1]
    try:
        gap = (
            pd.Timestamp(day) - pd.Timestamp(candidate.name[3:])
        ).days
    except ValueError:
        return None
    return candidate if 0 <= gap <= 7 else None


def neutralize_cross_section(
    factor: np.ndarray,
    forward_return: np.ndarray,
    log_mcap: np.ndarray,
    industry: np.ndarray,
) -> dict[str, Any]:
    """单截面：因子 ~ log(mcap) + 行业哑变量 → 残差 IC 与原始 IC（纯函数）。"""
    mask = (
        np.isfinite(factor)
        & np.isfinite(forward_return)
        & np.isfinite(log_mcap)
        & pd.notna(industry)
    )
    f = np.asarray(factor, dtype=float)[mask]
    y = np.asarray(forward_return, dtype=float)[mask]
    m = np.asarray(log_mcap, dtype=float)[mask]
    ind = np.asarray(industry, dtype=object)[mask]
    if f.size < MIN_CROSS_SECTION or np.unique(ind).size < MIN_INDUSTRIES:
        return {
            "sufficient": False,
            "reason": f"截面样本不足（{f.size} 只 / {np.unique(ind).size} 行业）",
        }
    if np.unique(f).size <= 1:
        return {"sufficient": False, "reason": "因子截面为常数"}

    dummies = pd.get_dummies(pd.Series(ind), drop_first=True, dtype=float).to_numpy()
    x = np.column_stack([np.ones(f.size), m, dummies])
    try:
        coef, *_ = np.linalg.lstsq(x, f, rcond=None)
    except np.linalg.LinAlgError:
        return {"sufficient": False, "reason": "回归矩阵奇异"}
    resid = f - x @ coef
    if np.unique(resid).size <= 1:
        return {"sufficient": False, "reason": "残差为常数（因子完全由规模/行业解释）"}
    raw_ic = float(pd.Series(f).corr(pd.Series(y), method="spearman"))
    res_ic = float(pd.Series(resid).corr(pd.Series(y), method="spearman"))
    if not (math.isfinite(raw_ic) and math.isfinite(res_ic)):
        return {"sufficient": False, "reason": "相关系数不可计算"}
    return {
        "sufficient": True,
        "raw_ic": raw_ic,
        "neutral_ic": res_ic,
        "n": int(f.size),
        "n_industries": int(np.unique(ind).size),
    }


def _signature(dataset: str, days: list[str]) -> str:
    payload = json.dumps(
        {"v": NEUTRAL_FORMULA_VERSION, "dataset": dataset, "days": days},
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_neutral_ic(
    dataset: str,
    factors: list[str],
    *,
    refresh: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """→ (``{factor: 中性化证据}``, evidence)。任何取数失败只影响本维，不抛。"""
    from backend.services.engine.factor_report.datasets import dataset_dir

    base = Path(dataset_dir(dataset))
    report_dir = base / "report"
    evidence: dict[str, Any] = {
        "dataset": dataset,
        "formula_version": NEUTRAL_FORMULA_VERSION,
        "industry_pit": False,
        "note": None,
    }
    factor_parts = sorted(p for p in base.glob("dt=*") if (p / "data.parquet").is_file())
    if not factor_parts:
        evidence["note"] = f"因子面板无 dt=* 分区：{base}"
        return {}, evidence
    picked = sample_days(factor_parts)
    days = [p.name[3:] for p in picked]
    signature = _signature(dataset, days)
    cache_path = report_dir / NEUTRAL_CACHE_NAME
    if not refresh and cache_path.is_file():
        try:
            body = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                int(body.get("version") or 0) == NEUTRAL_FORMULA_VERSION
                and body.get("signature") == signature
            ):
                cached = body.get("values") or {}
                have = {f: cached[f] for f in factors if f in cached}
                if len(have) == len([f for f in factors if f]):
                    evidence.update({"cache": "hit", "days": days, "n_factors": len(have)})
                    return have, evidence
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("中性化缓存不可读（按未命中）: %s", exc)

    qroot = _dataset_quantdb_root(base)
    forward_parts = _partitions(qroot, "1_kline_data/daily_forward")
    valuation_parts = _partitions(qroot, "5_technical_derived/valuation")
    if not forward_parts or not valuation_parts:
        evidence["note"] = (
            f"行情/估值分区缺失（forward {len(forward_parts)}，valuation {len(valuation_parts)}）"
        )
        return {}, evidence
    forward_index = {p.name[3:]: i for i, p in enumerate(forward_parts)}
    industry_map: dict[str, str] = {}
    try:
        from backend.services.engine.inference.shenwan_industry import (
            load_shenwan_industry_map,
        )

        industry_map = load_shenwan_industry_map() or {}
    except Exception as exc:  # noqa: BLE001 — 行业缺失 → 该维缺省
        evidence["note"] = f"申万行业映射不可用：{type(exc).__name__}: {exc}"
        return {}, evidence

    wanted = [str(f) for f in factors if f]
    results: dict[str, list[dict[str, Any]]] = {f: [] for f in wanted}
    skipped_days = 0
    for part in picked:
        day = part.name[3:]
        idx = forward_index.get(day)
        if idx is None or idx + 1 >= len(forward_parts):
            skipped_days += 1
            continue
        try:
            panel = pd.read_parquet(part / "data.parquet")
            cur = pd.read_parquet(
                forward_parts[idx] / "data.parquet", columns=["symbol", "close"]
            )
            nxt = pd.read_parquet(
                forward_parts[idx + 1] / "data.parquet", columns=["symbol", "close"]
            )
        except (OSError, ValueError) as exc:
            logger.warning("中性化读面板失败 %s: %s", day, exc)
            skipped_days += 1
            continue
        if "symbol" not in panel.columns:
            evidence["note"] = "因子面板缺 symbol 列，无法与行情对齐"
            return {}, evidence
        present = [f for f in wanted if f in panel.columns]
        if not present:
            evidence["note"] = "待评因子均不在面板列中"
            return {}, evidence
        val_part = _valuation_for_day(valuation_parts, day)
        if val_part is None:
            skipped_days += 1
            continue
        try:
            val = pd.read_parquet(
                val_part / "data.parquet", columns=["symbol", "float_mv"]
            )
        except (OSError, ValueError):
            skipped_days += 1
            continue
        frame = panel[["symbol", *present]].copy()
        frame["symbol"] = frame["symbol"].astype(str)
        close_cols = cur.rename(columns={"close": "close_cur"})[
            ["symbol", "close_cur"]
        ].assign(symbol=lambda d: d["symbol"].astype(str))
        next_cols = nxt.rename(columns={"close": "next_close"})[
            ["symbol", "next_close"]
        ].assign(symbol=lambda d: d["symbol"].astype(str))
        frame = frame.merge(close_cols, on="symbol", how="inner")
        frame = frame.merge(next_cols, on="symbol", how="inner")
        frame["forward_return"] = (
            pd.to_numeric(frame["next_close"], errors="coerce")
            / pd.to_numeric(frame["close_cur"], errors="coerce")
            - 1.0
        )
        frame = frame.merge(
            val.assign(symbol=val["symbol"].astype(str))[["symbol", "float_mv"]],
            on="symbol",
            how="left",
        )
        frame["log_mcap"] = np.log(
            pd.to_numeric(frame["float_mv"], errors="coerce").clip(lower=1.0)
        )
        frame["industry"] = frame["symbol"].map(industry_map)
        for factor in present:
            stat = neutralize_cross_section(
                pd.to_numeric(frame[factor], errors="coerce").to_numpy(dtype=float),
                frame["forward_return"].to_numpy(dtype=float),
                frame["log_mcap"].to_numpy(dtype=float),
                frame["industry"].to_numpy(dtype=object),
            )
            if stat.get("sufficient"):
                results[factor].append(stat)

    out: dict[str, Any] = {}
    for factor, rows in results.items():
        if len(rows) < MIN_VALID_DATES:
            out[factor] = {
                "sufficient": False,
                "reason": f"有效截面不足（{len(rows)} < {MIN_VALID_DATES}）",
                "n_dates": len(rows),
            }
            continue
        raw = float(np.mean([r["raw_ic"] for r in rows]))
        neutral = float(np.mean([r["neutral_ic"] for r in rows]))
        retention = (
            abs(neutral) / abs(raw) if abs(raw) > 1e-12 else None
        )
        out[factor] = {
            "sufficient": True,
            "raw_ic": round(raw, 6),
            "neutral_ic": round(neutral, 6),
            "retention": round(retention, 4) if retention is not None else None,
            "n_dates": len(rows),
            "avg_names": int(np.mean([r["n"] for r in rows])),
            "industry_pit": False,
            "note": (
                "行业映射为当前申万快照（非 PIT）；保留率=|残差IC|/|原始IC|，"
                "<0.3 说明大部分预测力可由规模/行业解释"
            ),
        }
    evidence.update(
        {
            "cache": "miss",
            "days": days,
            "n_factors": len(out),
            "skipped_days": skipped_days,
            "signature": signature,
            "forward": "T+1 日收益（close→next close）",
        }
    )
    try:
        report_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "version": NEUTRAL_FORMULA_VERSION,
                    "signature": signature,
                    "values": out,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp.replace(cache_path)
    except OSError as exc:
        logger.warning("中性化缓存写入失败（不影响评分）: %s", exc)
    return out, evidence
