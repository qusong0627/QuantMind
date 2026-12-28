"""回归测试：Qlib 指数池 instruments/*.txt 按 V1 Enddt 构建 PIT 多段区间。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from backend.services.engine.qlib_data_builder import QlibDataBuilder


def _make_builder(tmp_path: Path) -> QlibDataBuilder:
    builder = QlibDataBuilder.__new__(QlibDataBuilder)
    builder._market = "CN"
    builder._qlib_dir = tmp_path / "qlib"
    builder._hub = SimpleNamespace(data_dir=tmp_path / "quantdb")
    return builder


def test_build_pit_index_lines_merges_and_splits_and_extends_latest(tmp_path: Path):
    builder = _make_builder(tmp_path)
    iw_dir = tmp_path / "quantdb" / "2_base_sector" / "index_weights"
    iw_dir.mkdir(parents=True, exist_ok=True)

    # 交易日历领先 index_weights 最新日（2026-12-28 > 2026-12-25），且早于 min(Enddt)（2026-12-18）
    cal_dates = [
        "2026-12-17",
        "2026-12-18",
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-24",
        "2026-12-25",
        "2026-12-28",
    ]
    rows = [
        # 600000.SH: 12-18, 12-21（剔除）, 12-24, 12-25（重新纳入，应延展到 12-28）
        ("20261218", "600000.SH"),
        ("20261221", "600000.SH"),
        ("20261224", "600000.SH"),
        ("20261225", "600000.SH"),
        # 600001.SH: 12-18, 12-21, 12-22（剔除后不应延展）
        ("20261218", "600001.SH"),
        ("20261221", "600001.SH"),
        ("20261222", "600001.SH"),
        # 600002.SH: 12-22..12-25（在榜，应延展到 12-28）
        ("20261222", "600002.SH"),
        ("20261223", "600002.SH"),
        ("20261224", "600002.SH"),
        ("20261225", "600002.SH"),
        # 609999.SH: 不在 known 中，应被过滤
        ("20261225", "609999.SH"),
    ]
    df = pd.DataFrame(rows, columns=["Enddt", "Symbol"])
    df.to_parquet(iw_dir / "000300.SH.parquet", index=False)

    known = {"sh600000", "sh600001", "sh600002"}
    lines, sym_count, min_dt, max_dt = builder._build_pit_index_lines(
        "000300.SH", cal_dates, known
    )

    assert sym_count == 3
    assert min_dt == "2026-12-18"
    assert max_dt == "2026-12-28"
    assert lines == [
        "sh600000\t2026-12-18\t2026-12-21\n",
        "sh600000\t2026-12-24\t2026-12-28\n",
        "sh600001\t2026-12-18\t2026-12-22\n",
        "sh600002\t2026-12-22\t2026-12-28\n",
    ]


def test_build_pit_index_lines_handles_missing_date_col(tmp_path: Path):
    builder = _make_builder(tmp_path)
    iw_dir = tmp_path / "quantdb" / "2_base_sector" / "index_weights"
    iw_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"Symbol": ["600000.SH"]}).to_parquet(
        iw_dir / "000300.SH.parquet", index=False
    )

    lines, sym_count, min_dt, max_dt = builder._build_pit_index_lines(
        "000300.SH", ["2026-12-25"], {"sh600000"}
    )
    assert lines == []
    assert sym_count == 0
    assert min_dt is None
    assert max_dt is None
