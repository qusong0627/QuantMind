"""P1.3 退市股 L1 回填合并测试。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from backend.scripts.backfill_delisted_l1 import merge_day  # noqa: E402


def test_merge_delisted_rows_only(tmp_path: Path):
    main = tmp_path / "l1" / "dt=20200102" / "data.parquet"
    main.parent.mkdir(parents=True)
    pd.DataFrame({
        "symbol": ["000001.SZ", "000004.SZ"],
        "date": pd.to_datetime(["2020-01-02", "2020-01-02"]),
        "x": [1.0, 999.0],
    }).to_parquet(main)
    tmp = tmp_path / "tmp" / "dt=20200102" / "data.parquet"
    tmp.parent.mkdir(parents=True)
    pd.DataFrame({
        "symbol": ["000001.SZ", "000004.SZ", "000005.SZ"],
        "date": pd.to_datetime(["2020-01-02", "2020-01-02", "2020-01-02"]),
        "x": [111.0, 2.0, 3.0],
    }).to_parquet(tmp)
    out = merge_day(main, tmp, {"000004.SZ"}, backup_root=tmp_path / "backup", apply=True)
    assert out["added"] == 1
    assert out["replaced"] == 1
    merged = pd.read_parquet(main)
    assert len(merged) == 2
    assert float(merged.loc[merged.symbol == "000001.SZ", "x"].iloc[0]) == 1.0
    assert float(merged.loc[merged.symbol == "000004.SZ", "x"].iloc[0]) == 2.0
    assert not (merged.symbol == "000005.SZ").any()
    assert (tmp_path / "backup" / "dt=20200102" / "data.parquet").is_file()
