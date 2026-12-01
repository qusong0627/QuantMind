"""QMT 数据面工具箱：统一调用层、字段探测、全市场导出、文档同步。

对外入口：

* ``python -m backend.scripts.qmt_api.cli http <method> '<json>'``  —— 直调 HTTP 桥
* ``python -m backend.scripts.qmt_api.cli rpc <method> '<json>'``   —— 直调 Redis RPC
* ``python -m backend.scripts.qmt_api.probe``                       —— 字段探测矩阵
* ``python -m backend.scripts.qmt_api.export_market``               —— 全市场导出
* ``python -m backend.scripts.qmt_api.doc_sync``                    —— 文档同步/变更检测
"""

from .client import HttpBridge, QmtError, RedisRpc, client  # noqa: F401
from .models import Bar, as_float, is_placeholder, split_batches  # noqa: F401
