"""QuantDB 字段中文名/单位字典的契约测试。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.shared.quantdb_field_meta import FIELD_META, field_meta

VALID_KINDS = {"num", "money", "pct", "ratio", "bool", "int", "text", "date"}


def test_every_entry_is_well_formed():
    for key, meta in FIELD_META.items():
        assert isinstance(meta, tuple) and len(meta) == 3, key
        label, unit, kind = meta
        assert label and isinstance(label, str), key
        assert isinstance(unit, str), key
        assert kind in VALID_KINDS, f"{key}: 未知 kind={kind}"


def test_known_fields_have_label_and_unit():
    assert field_meta("close") == {"label": "收盘价", "unit": "元", "kind": "num"}
    assert field_meta("total_mv") == {"label": "总市值", "unit": "元", "kind": "money"}
    assert field_meta("pe_ttm")["kind"] == "ratio"
    assert field_meta("J_jly")["label"] == "净利润"
    assert field_meta("ZTPrice")["unit"] == "元"


def test_unknown_field_returns_none_never_guesses():
    assert field_meta("some_unknown_column") is None
    assert field_meta("SafeValue") is None  # 未登记的 F10 字段不猜中文名


def test_no_duplicate_conflicting_kinds():
    """同一 key 只登记一次（dict 天然去重，这里防未来改成列表时的漂移）。"""
    keys = list(FIELD_META)
    assert len(keys) == len(set(keys))
