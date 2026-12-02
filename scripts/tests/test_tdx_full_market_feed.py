"""全市场快照循环的桥响应解包回归（纯函数，不导入行情任务/桥客户端）。

2026-12-02 实锤 bug：``tdx_pusher.tdx_call`` 已返回内层 ``{"ErrorId","Value"}``，
旧代码再取 ``res["result"]["Value"]`` → 恒空 → 全市场循环 universe=0/rounds=0。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # 仓库根

from backend.shared.tdx_result import value_of  # noqa: E402


def test_value_of_pusher_inner_result():
    rows = [{"Code": "000001.SZ", "Name": "平安银行"}]
    assert value_of({"ErrorId": 0, "Value": rows}) == rows


def test_value_of_outer_response_compat():
    assert value_of({"result": {"ErrorId": 0, "Value": [1, 2]}}) == [1, 2]


def test_value_of_bad_shapes():
    assert value_of(None) is None
    assert value_of({"ErrorId": 1}) is None
    assert value_of({"result": []}) is None
