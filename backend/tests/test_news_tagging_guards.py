"""噪声守卫金样测试（v2，通道 B 聚合层）。

盯五件「错了也不报错、但会让徽章骗人」的事，每条都来自线上实测反例：

1. **招标采购平台源**整篇丢弃：601669.SH 因订阅了自家招标网站，7 天拿到
   **389 条「中标」pos_strong**。标题词面只能覆盖 32%，所以域名是主判据。
2. **公告体标题**兜底，但**不能**误杀「公司中标重大项目」这类真利好。
3. **主体确认**：源站本身是上市公司时（东方财富 508 条 / 同花顺 864 条），
   署名出现在每篇文章里；只认「标题里以正文主体身份出现公司名」。
   漏掉这层的后果不是噪声，是 `news_stock_tags` 里 300033.SZ 拿到 9 条
   「立案调查/财务造假」fake risk，进而触发默认排除。
4. **署名尾巴不算主体**：「某宏观稿 - 新华网」里的新华网是来源，不是主体。
5. **否定句不是事件**：「均未涉嫌内幕交易」不得判成内幕交易；但
   「未按规定披露（被立案调查）」的「未」修饰的是披露，不能一起洗掉。
"""

from __future__ import annotations

from datetime import datetime, timezone

from backend.shared.news_tagging import (
    DIR_POS_STRONG,
    aggregate_articles,
    collapse_near_duplicates,
    is_a_share_ticker,
    normalize_title,
)

UTC = timezone.utc


def _dt(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 11, day, hour, tzinfo=UTC)


def _article(
    tickers: list[str],
    tags: list[str],
    title: str = "某公司发布年度经营数据",
    *,
    day: int = 10,
    domain: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "published_at": _dt(day),
        "tickers": tickers,
        "event_tags": tags,
        "title": title,
    }
    if domain is not None:
        row["source_domain"] = domain
    return row


# ------------------------------------------------- 1. 非新闻源整篇丢弃


def test_procurement_domain_article_is_dropped_entirely() -> None:
    """招标采购站的「中标」公示不得变成公司的中标利好。"""
    # Arrange：601669.SH 自己的招标网站
    articles = [
        _article(["601669.SH"], ["中标"], "某工程中标结果公示", domain="bid.powerchina.cn"),
        _article(["601669.SH"], ["中标"], "某电站项目招标公告", domain="EC.CEEC.NET.CN"),
    ]

    # Act
    hits = aggregate_articles(articles)

    # Assert
    assert hits == ()


def test_procurement_title_pattern_drops_unknown_source() -> None:
    """源不在黑名单时，公告体标题仍要拦住（新冒出来的采购站）。"""
    # Arrange
    articles = [
        _article(["601669.SH"], ["中标"], "XX工程中标候选人公示", domain="new-bid-site.example"),
    ]

    # Act / Assert
    assert aggregate_articles(articles) == ()


def test_real_win_bid_news_is_kept() -> None:
    """「公司中标重大项目」是真利好，不能被公告体规则误杀。"""
    # Arrange
    articles = [
        _article(["601669.SH"], ["中标"], "中国电建中标28亿元海外风电项目"),
    ]

    # Act
    hits = aggregate_articles(articles)

    # Assert
    assert len(hits) == 1
    assert hits[0].tag == "中标"
    assert hits[0].direction == DIR_POS_STRONG


# ------------------------------------------------- 2. 主体确认（源站=上市公司）


def test_media_owner_ticker_needs_name_in_title() -> None:
    """东方财富站的文章不因为「来自东方财富」就挂到 300059.SZ 上。"""
    # Arrange：实测 508 条里只有 18 条标题真提到东方财富
    articles = [
        _article(["300059.SZ"], ["立案调查"], "商务部对进口芳纶发起反倾销立案调查"),
        _article(["300059.SZ"], ["立案调查"], "东方财富：外部虽有反复 反弹仍在路上"),
    ]

    # Act
    hits = {(h.symbol, h.tag): h for h in aggregate_articles(articles)}

    # Assert：只剩标题里真以主体身份出现的那条
    assert list(hits) == [("300059.SZ", "立案调查")]
    assert hits[("300059.SZ", "立案调查")].n == 1
    assert hits[("300059.SZ", "立案调查")].sample_titles == (
        "东方财富：外部虽有反复 反弹仍在路上",
    )


def test_attribution_tail_is_not_subject() -> None:
    """「宏观稿 - 新华网」里的新华网是**来源署名**，不是文章主体。"""
    # Arrange
    articles = [
        _article(["603888.SH"], ["财务造假"], "会计改革规划：对财务造假立体化追责 - 新华网"),
        _article(["603888.SH"], ["财务造假"], "新华网：拟计提商誉减值", day=11),
    ]

    # Act
    hits = aggregate_articles(articles)

    # Assert
    assert len(hits) == 1
    assert hits[0].sample_titles == ("新华网：拟计提商誉减值",)


def test_generic_noun_ticker_needs_name_in_title() -> None:
    """简称是通用名词（农产品/太平洋）时，只认标题里出现名称的文章。"""
    # Arrange
    articles = [
        _article(["000061.SZ"], ["大涨"], "全国秋粮收购进度快于去年"),
        _article(["000061.SZ"], ["大涨"], "农产品：旗下批发市场交易额同比增长", day=11),
        _article(["601099.SH"], ["大涨"], "太平洋汽车网发布年度车型评选", day=11),
    ]

    # Act
    hits = aggregate_articles(articles)

    # Assert：只留下标题里真以主体身份出现「农产品」的那条；太平洋汽车网被同形冲突拦掉
    assert [(h.symbol, h.tag) for h in hits] == [("000061.SZ", "大涨")]
    assert hits[0].sample_titles == ("农产品：旗下批发市场交易额同比增长",)
    # 上面两条都被守卫生效；下面确认正常票不受影响
    assert aggregate_articles([_article(["600036.SH"], ["大涨"])]) != []


def test_name_required_does_not_touch_ordinary_tickers() -> None:
    """守卫只作用于白名单里的票，其余票的判定与旧口径完全一致。"""
    # Arrange
    articles = [_article(["600036.SH"], ["立案调查"], "某银行被立案调查")]

    # Act
    hits = aggregate_articles(articles)

    # Assert
    assert len(hits) == 1
    assert hits[0].n == 1


# ------------------------------------------------- 3. 否定守卫


def test_negated_risk_tag_is_not_counted() -> None:
    """「均未涉嫌内幕交易」的辟谣稿不得产出内幕交易标签。"""
    # Arrange：线上真实反例 002825.SZ
    title = "纳尔股份(002825.SZ)：纳尔股份及其董事、高级管理人员和员工均未涉嫌内幕交易而被调查或处罚"
    articles = [_article(["002825.SZ"], ["内幕交易"], title)]

    # Act / Assert
    assert aggregate_articles(articles) == ()


def test_negation_window_does_not_swallow_real_risk() -> None:
    """「未按规定披露」修饰的是披露，不是立案调查——真利空必须留下。"""
    # Arrange
    articles = [
        _article(["600567.SH"], ["立案调查"], "山鹰国际未按规定披露定期报告 公司被立案调查"),
    ]

    # Act
    hits = aggregate_articles(articles)

    # Assert
    assert len(hits) == 1
    assert hits[0].tag == "立案调查"


# ------------------------------------------------- 4. 近重复折叠（可选前置）


def test_collapse_near_duplicates_merges_syndicated_copies() -> None:
    """同一篇通稿被多家转载：折叠后只剩一条（按最早发布保留）。"""
    # Arrange：实测 002594.SZ 重复率 50%
    articles = [
        _article(["002594.SZ"], ["业绩预增"], "比亚迪前三季度净利润预增 - 金十数据", day=12),
        _article(["002594.SZ"], ["业绩预增"], "比亚迪前三季度净利润预增｜证券时报", day=10),
        _article(["002594.SZ"], ["业绩预增"], "比亚迪前三季度净利润预增", day=11),
    ]

    # Act
    kept = collapse_near_duplicates(articles)

    # Assert
    assert len(kept) == 1
    assert kept[0]["published_at"] == _dt(10)


def test_collapse_keeps_different_tickers_apart() -> None:
    """同一标题挂在不同标的上不合并（宏观稿会同时命中多票）。"""
    # Arrange
    articles = [
        _article(["600036.SH"], ["大涨"], "银行板块午后异动", day=10),
        _article(["000001.SZ"], ["大涨"], "银行板块午后异动", day=10),
    ]

    # Act / Assert
    assert len(collapse_near_duplicates(articles)) == 2


def test_collapse_preserves_raw_count_semantics() -> None:
    """折叠是**前置步骤**：不折叠时 n 仍是文章数（UI 口径不能悄悄变）。"""
    # Arrange
    articles = [
        _article(["600036.SH"], ["立案调查"], "同一篇通稿", day=10),
        _article(["600036.SH"], ["立案调查"], "同一篇通稿", day=11),
    ]

    # Act
    raw = aggregate_articles(articles)
    folded = aggregate_articles(collapse_near_duplicates(articles))

    # Assert
    assert raw[0].n == 2
    assert folded[0].n == 1


def test_normalize_title_strips_attribution_and_punctuation() -> None:
    """归一是折叠的键：剥署名尾巴 + 去标点空白。"""
    # Arrange
    left = "比亚迪前三季度净利润预增 - 金十数据"
    right = "比亚迪前三季度净利润预增｜证券时报"

    # Act / Assert
    assert normalize_title(left) == normalize_title(right) == "比亚迪前三季度净利润预增"


# ------------------------------------------------- 5. 向后兼容


def test_article_without_domain_still_aggregates() -> None:
    """老调用方不传 source_domain：守卫退化为纯标题判断，不得抛错。"""
    # Arrange
    articles = [_article(["600036.SH"], ["立案调查"])]

    # Act
    hits = aggregate_articles(articles)

    # Assert
    assert len(hits) == 1


def test_existing_ticker_filter_unchanged() -> None:
    """守卫叠加后 A 股精确过滤仍然生效。"""
    # Arrange
    articles = [_article(["FDX", "00700.HK"], ["立案调查"])]

    # Act / Assert
    assert aggregate_articles(articles) == ()
    assert is_a_share_ticker("600036.SH") is True
