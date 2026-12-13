"""中文名提取回退锁：description 前缀【中文名：XXX】→ 展示名，无前缀/坏前缀一律回退英文 key。"""

from backend.services.engine.rd_agent.rd_loop_wrapper import split_chinese_name


def test_split_chinese_name_fullwidth_colon():
    name, rest = split_chinese_name("【中文名：5日反转】过去5日收益率反转效应。")
    assert name == "5日反转"
    assert rest == "过去5日收益率反转效应。"


def test_split_chinese_name_halfwidth_colon_and_spaces():
    name, rest = split_chinese_name("【中文名: 20日动量】动量延续。")
    assert name == "20日动量"
    assert rest == "动量延续。"


def test_split_chinese_name_fallback_no_marker():
    name, rest = split_chinese_name("A plain English description.")
    assert name is None
    assert rest == "A plain English description."


def test_split_chinese_name_fallback_no_hanzi():
    name, rest = split_chinese_name("【中文名：ABC】no hanzi inside.")
    assert name is None
    assert rest == "【中文名：ABC】no hanzi inside."


def test_split_chinese_name_fallback_empty():
    assert split_chinese_name("") == (None, "")
    assert split_chinese_name(None) == (None, "")
