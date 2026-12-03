"""市场事件数据回填包（涨停/龙虎榜/板块成员/情绪）。

落盘目录默认 ``<repo>/data/quantcustom/events``（不写官方只读的 ``data/quantdb``）。
"""

__all__ = [
    "store",
    "limit_up",
    "lhb",
    "ths_members",
    "zzshare_jobs",
    "plates_proxy",
    "delisted_supplement",
]
