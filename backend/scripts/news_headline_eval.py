#!/usr/bin/env python3
"""外部金融新闻标题情感数据集的离线评测（不写库）。

用途（P0）：
- 用 7,575 条 A 股公告标题（积极/消极）评估现有 FinBERT、词典法、融合分，
  回答「现有模型与外部标签的领域一致性」；
- 用同一批标题跑 Aho-Corasick matcher，量 ticker 命中率/多票率/无命中样例，
  找 ``stock_aliases`` 的别名缺口。

**不宣称时序泛化**：外部数据集是随机 8:2 切分，没有发布时间；这里只做
领域一致性/覆盖率诊断，不当作模型上线依据。写生产金标由
``news_gold_import.py`` 单独执行（带来源字段、adjudicated=false）。

用法（容器内）::

    python backend/scripts/news_headline_eval.py --data /path/train_dict.txt
    python backend/scripts/news_headline_eval.py --data data.xlsx --limit 500
"""

from __future__ import annotations

import argparse
import ast
import json
import logging
import random
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger("news_headline_eval")

LABEL_POS = {"1", "1.0", "positive", "pos", "积极", "利好", "true"}
LABEL_NEG = {"0", "0.0", "negative", "neg", "消极", "利空", "false"}


@dataclass(frozen=True)
class Headline:
    title: str
    label: int  # 1=积极/利好, 0=消极/利空


def _norm_label(value: Any) -> int | None:
    text = str(value).strip().lower()
    if text in LABEL_POS:
        return 1
    if text in LABEL_NEG:
        return 0
    return None


def load_headline_dataset(path: str | Path) -> list[Headline]:
    """读 .txt（每行 Python dict）/ .xlsx（train/test sheet）/ .csv。"""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"数据集不存在: {p}")
    suffix = p.suffix.lower()
    items: list[Headline] = []
    if suffix == ".txt":
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                row = ast.literal_eval(text)
            except (ValueError, SyntaxError):
                continue
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or row.get("comment") or "").strip()
            label = _norm_label(row.get("label", row.get("sentiment")))
            if title and label is not None:
                items.append(Headline(title, label))
    elif suffix == ".xlsx":
        import pandas as pd

        xls = pd.ExcelFile(p)
        frames = []
        for sheet in ("train", "test"):
            if sheet in xls.sheet_names:
                frames.append(pd.read_excel(xls, sheet_name=sheet))
        if not frames:
            frames = [pd.read_excel(xls)]
        df = pd.concat(frames, ignore_index=True)
        for _, row in df.iterrows():
            title = str(row.get("comment") or row.get("title") or "").strip()
            label = _norm_label(row.get("sentiment", row.get("label")))
            if title and label is not None:
                items.append(Headline(title, label))
    elif suffix == ".csv":
        import pandas as pd

        df = pd.read_csv(p)
        for _, row in df.iterrows():
            title = str(row.get("comment") or row.get("title") or "").strip()
            label = _norm_label(row.get("sentiment", row.get("label")))
            if title and label is not None:
                items.append(Headline(title, label))
    else:
        raise ValueError(f"不支持的数据格式: {suffix}（支持 .txt/.xlsx/.csv）")
    if not items:
        raise ValueError(
            f"没有解析出样本（检查列名 title/comment + label/sentiment）: {p}"
        )
    return items


def _prf(true: list[int], pred: list[int], label: int) -> tuple[float, float, float]:
    tp = sum(1 for t, p in zip(true, pred, strict=True) if t == label and p == label)
    fp = sum(1 for t, p in zip(true, pred, strict=True) if t != label and p == label)
    fn = sum(1 for t, p in zip(true, pred, strict=True) if t == label and p != label)
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    return precision, recall, f1


def _binary_metrics(
    y_true: list[int], y_pred: list[int | None], probs: list[float | None]
) -> dict[str, Any]:
    """只在非弃权样本上算 accuracy / macro-F1 / 每类 P/R / Brier / ECE。"""
    pairs = [
        (t, p, q)
        for t, p, q in zip(y_true, y_pred, probs, strict=True)
        if p is not None
    ]
    if not pairs:
        return {"n": 0, "abstain_rate": 1.0}
    true = [t for t, _, _ in pairs]
    pred = [p for _, p, _ in pairs]
    p0, r0, f0 = _prf(true, pred, 0)
    p1, r1, f1 = _prf(true, pred, 1)
    out: dict[str, Any] = {
        "n": len(pairs),
        "abstain_rate": round(1.0 - len(pairs) / max(1, len(y_true)), 6),
        "accuracy": round(
            sum(1 for t, p in zip(true, pred, strict=True) if t == p) / len(pairs),
            6,
        ),
        "macro_f1": round((f0 + f1) / 2.0, 6),
        "per_class": {
            "0": {
                "precision": round(p0, 6),
                "recall": round(r0, 6),
                "f1": round(f0, 6),
            },
            "1": {
                "precision": round(p1, 6),
                "recall": round(r1, 6),
                "f1": round(f1, 6),
            },
        },
    }
    labelled = [(t, q) for t, _, q in pairs if q is not None]
    if labelled:
        from backend.shared.news_calibration import (
            brier_score,
            expected_calibration_error,
        )

        y = [t for t, _ in labelled]
        q = [p for _, p in labelled]
        out["brier"] = round(float(brier_score(y, q)), 6)
        out["ece"] = round(float(expected_calibration_error(y, q)), 6)
    return out


def _score_to_prob(score: float | None) -> float | None:
    if score is None:
        return None
    return max(0.0, min(1.0, (float(score) + 1.0) / 2.0))


def _finbert_pred(
    label: str | None, conf: float | None
) -> tuple[int | None, float | None]:
    if label == "bullish":
        return 1, conf
    if label == "bearish":
        return 0, None if conf is None else 1.0 - float(conf)
    return None, None


def evaluate(items: list[Headline], *, sample_size: int = 100, seed: int = 42) -> dict:
    from backend.services.api.news import matcher as matcher_mod
    from backend.services.api.news import sentiment as sentiment_mod

    matcher = matcher_mod.get_matcher()
    if sentiment_mod.is_finbert_enabled() and not sentiment_mod.is_available():
        # score() 首次调用会触发后台加载；这里显式热身并等它就绪，
        # 否则 is_available() 一直是 false，FinBERT 三行会永远为 0。
        sentiment_mod.score("预热")
        deadline = time.time() + 60.0
        while time.time() < deadline and not sentiment_mod.is_available():
            time.sleep(0.5)
    finbert_ready = sentiment_mod.is_available()
    if not finbert_ready:
        logger.warning("FinBERT 未启用/未就绪：只跑词典法与 matcher 覆盖率")
    y_true: list[int] = []
    dict_pred: list[int | None] = []
    dict_prob: list[float | None] = []
    fuse_pred: list[int | None] = []
    fuse_prob: list[float | None] = []
    fb_pred: list[int | None] = []
    fb_prob: list[float | None] = []
    hit_counter: Counter[int] = Counter()
    sample_buckets: dict[str, list[dict]] = {"hit": [], "multi": [], "miss": []}
    ticker_counter: Counter[str] = Counter()
    for item in items:
        y_true.append(item.label)
        tickers, _inds, _tags, dict_score, _stats = matcher.match(item.title)
        n_hit = len(tickers)
        hit_counter[n_hit if n_hit <= 1 else 2] += 1
        bucket = "miss" if n_hit == 0 else ("hit" if n_hit == 1 else "multi")
        if len(sample_buckets[bucket]) < sample_size:
            sample_buckets[bucket].append(
                {"title": item.title, "label": item.label, "tickers": sorted(tickers)}
            )
        for t in tickers:
            ticker_counter[t] += 1
        d_pred = 1 if dict_score > 0.05 else 0 if dict_score < -0.05 else None
        dict_pred.append(d_pred)
        dict_prob.append(_score_to_prob(dict_score))
        fb_label, fb_conf = (
            sentiment_mod.score(item.title) if finbert_ready else (None, None)
        )
        f_pred, f_prob = _finbert_pred(fb_label, fb_conf)
        fb_pred.append(f_pred)
        fb_prob.append(f_prob)
        if f_pred is not None and fb_conf is not None and fb_conf >= 0.55:
            sign = 1.0 if f_pred == 1 else -1.0
            fused = 0.6 * dict_score + 0.4 * sign * float(fb_conf)
        else:
            fused = dict_score
        z_pred = 1 if fused > 0.25 else 0 if fused < -0.25 else None
        fuse_pred.append(z_pred)
        fuse_prob.append(_score_to_prob(fused))
    total = len(items)
    return {
        "dataset": {
            "n": total,
            "positive": sum(1 for x in items if x.label == 1),
            "negative": sum(1 for x in items if x.label == 0),
            "finbert_ready": finbert_ready,
            "note": "随机切分外部数据；只能看领域一致性，不能宣称时序泛化",
        },
        "dict": _binary_metrics(y_true, dict_pred, dict_prob),
        "finbert": _binary_metrics(y_true, fb_pred, fb_prob),
        "fusion": _binary_metrics(y_true, fuse_pred, fuse_prob),
        "matcher": {
            "miss": hit_counter.get(0, 0),
            "single": hit_counter.get(1, 0),
            "multi": hit_counter.get(2, 0),
            "hit_rate": round((total - hit_counter.get(0, 0)) / max(1, total), 6),
            "multi_rate": round(hit_counter.get(2, 0) / max(1, total), 6),
            "top_tickers": ticker_counter.most_common(20),
            "samples": sample_buckets,
        },
    }


def _md(report: dict) -> str:
    ds = report["dataset"]
    lines = [
        "# 外部金融标题情感评测",
        "",
        f"- 样本：{ds['n']}（积极 {ds['positive']} / 消极 {ds['negative']}）",
        f"- FinBERT 就绪：{ds['finbert_ready']}",
        f"- 口径：{ds['note']}",
        "",
        "| 方法 | n | 弃权率 | Accuracy | Macro-F1 | 消极 P/R | 积极 P/R | Brier | ECE |",
        "|---|---:|---:|---:|---:|---|---|---:|---:|",
    ]
    for key, name in (("dict", "词典法"), ("finbert", "FinBERT"), ("fusion", "融合分")):
        m = report[key]
        if not m.get("n"):
            lines.append(f"| {name} | 0 | - | - | - | - | - | - | - |")
            continue
        pc = m.get("per_class", {})
        lines.append(
            f"| {name} | {m['n']} | {m['abstain_rate']:.3f} | {m['accuracy']:.4f} | "
            f"{m['macro_f1']:.4f} | {pc.get('0', {}).get('precision', 0):.3f}/"
            f"{pc.get('0', {}).get('recall', 0):.3f} | "
            f"{pc.get('1', {}).get('precision', 0):.3f}/"
            f"{pc.get('1', {}).get('recall', 0):.3f} | "
            f"{m.get('brier', '-')} | {m.get('ece', '-')} |"
        )
    mt = report["matcher"]
    lines += [
        "",
        "## matcher 覆盖率",
        "",
        f"- ticker 命中率：{mt['hit_rate']:.3f}（单票 {mt['single']} / 多票 {mt['multi']} / "
        f"无命中 {mt['miss']}）",
        f"- 多票率：{mt['multi_rate']:.3f}",
        f"- Top tickers：{', '.join(f'{k}({v})' for k, v in mt['top_tickers'][:10])}",
        "",
        "> 无命中/多票样例见 `report.json` 的 `matcher.samples`，用于人工核别名缺口。",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="外部金融标题情感评测（离线）")
    parser.add_argument("--data", required=True, help=".txt/.xlsx/.csv")
    parser.add_argument("--limit", type=int, default=0, help="只取前 N 条（0=全部）")
    parser.add_argument("--out", default="data/news_eval", help="输出目录")
    parser.add_argument("--sample-size", type=int, default=100)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    items = load_headline_dataset(args.data)
    # 数据集按标签成段排列；先固定种子打乱，--limit 的样本才不是“全积极”。
    random.Random(args.seed).shuffle(items)
    if args.limit > 0:
        items = items[: args.limit]
    report = evaluate(items, sample_size=args.sample_size, seed=args.seed)
    out = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    md = _md(report)
    (out / "report.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"\n→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
