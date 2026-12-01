"""北向季度事件脚本的单元测试（合成数据）。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from backend.scripts.northbound_event_study import add_events


def _frame():
    return pd.DataFrame(
        {
            "symbol": ["A", "A", "A", "B", "B", "C", "C", "D", "D", "E", "E"],
            "qi": [1, 2, 3, 1, 2, 1, 2, 1, 2, 1, 3],
            "ratio": [
                0.01,
                0.02,
                0.04,  # A: 连续大加仓（2%→4% 才过 +50% 阈值）
                0.02,
                0.005,  # B: 大幅减仓
                0.0005,
                0.01,  # C: 新进
                0.01,
                0.0005,  # D: 退出
                0.01,
                0.02,  # E: 非相邻季度，不能算 d1
            ],
        }
    )


def test_event_flags():
    out = add_events(_frame()).set_index(["symbol", "qi"])

    assert out.loc[("A", 2), "big_add"]
    assert out.loc[("A", 3), "consec_add"]
    assert out.loc[("B", 2), "big_cut"]
    assert out.loc[("C", 2), "new_entry"]
    assert out.loc[("D", 2), "exit"]
    assert np.isnan(out.loc[("E", 3), "d1"])
    assert not out.loc[("E", 3), "big_add"]
