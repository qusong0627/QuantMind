"""外部标题数据集解析 / 二分类指标 / 金标 id 口径。"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.scripts.news_gold_import import _article_id
from backend.scripts.news_headline_eval import (
    Headline,
    _binary_metrics,
    _norm_label,
    load_headline_dataset,
)


def test_load_txt_parses_dict_lines(tmp_path: Path):
    p = tmp_path / "train.txt"
    p.write_text(
        "\n".join(
            [
                "{'title': '恒瑞医药创新药获批', 'label': '1'}",
                "{'title': '某公司被立案调查', 'label': '0'}",
                "not a dict",
            ]
        ),
        encoding="utf-8",
    )

    items = load_headline_dataset(p)

    assert items == [
        Headline("恒瑞医药创新药获批", 1),
        Headline("某公司被立案调查", 0),
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", 1),
        (1, 1),
        ("positive", 1),
        ("积极", 1),
        ("0", 0),
        ("negative", 0),
        ("?", None),
    ],
)
def test_norm_label(raw, expected):
    assert _norm_label(raw) == expected


def test_binary_metrics_perfect_classifier():
    metrics = _binary_metrics(
        y_true=[0, 1, 0, 1],
        y_pred=[0, 1, 0, 1],
        probs=[0.1, 0.9, 0.1, 0.9],
    )

    assert metrics["n"] == 4
    assert metrics["accuracy"] == 1.0
    assert metrics["macro_f1"] == 1.0
    assert metrics["abstain_rate"] == 0.0


def test_binary_metrics_abstain_is_excluded():
    metrics = _binary_metrics(
        y_true=[0, 1, 0, 1],
        y_pred=[0, None, 0, 1],
        probs=[0.1, None, 0.1, 0.9],
    )

    assert metrics["n"] == 3
    assert metrics["abstain_rate"] == pytest.approx(0.25)


def test_gold_article_id_is_stable_and_namespaced():
    a = _article_id("某公司被立案调查")
    b = _article_id("某公司被立案调查")
    assert a == b
    assert a.startswith("ext-bert-")
    assert len(a) == len("ext-bert-") + 16
