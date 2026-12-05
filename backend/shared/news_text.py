"""新闻文本预处理（纯函数，无 IO / 无重依赖）。

FinBERT 输入口径的唯一出处：
- ``title``：只送标题（旧行为，默认）；
- ``title_lead``：标题 + 正文前 2 句（剥 HTML、去占位串、截断 600 字）。

只改输入，不改融合权重；上线前先影子 A/B。
"""

from __future__ import annotations

import os
import re

FINBERT_INPUT_ENV = "NEWS_FINBERT_INPUT"
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])\s*")
_PLACEHOLDER_BODY_RE = re.compile(
    r"^(?:\[[^\]]{1,20}\]\s*)?"
    r"(?:点击标题查看详细内容|点击查看详细内容|查看全文|点击查看全文|阅读全文|阅读更多)$"
)


def build_finbert_input(
    title: str | None,
    content: str | None,
    *,
    mode: str | None = None,
) -> str:
    """标题优先的 FinBERT 输入；默认 ``title`` 保持线上行为不变。"""
    title_text = str(title or "").strip()
    resolved = str(mode or os.getenv(FINBERT_INPUT_ENV, "title")).strip().lower()
    if resolved != "title_lead":
        return title_text

    body = re.sub(r"<[^>]+>", " ", str(content or ""))
    body = re.sub(r"\s+", " ", body).strip()
    if not body or _PLACEHOLDER_BODY_RE.match(body):
        return title_text
    sentences = [s for s in _SENTENCE_SPLIT_RE.split(body) if s.strip()]
    lead = "".join(sentences[:2])[:300].strip()
    return (title_text + "\n" + lead).strip()[:600]
