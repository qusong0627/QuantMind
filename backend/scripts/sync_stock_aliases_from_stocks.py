"""从 ``stocks`` 表派生 A 股新闻匹配别名，修复旧盘恢复后 ``stock_aliases`` 空表。

背景：``stocks`` 可由 ``sync_stocks_from_quantdb.py`` 离线恢复，但 ``stock_aliases``
没有独立恢复入口，导致新闻匹配不到股票、资讯中心筛选/推荐全空。

写入：
- ``stock_aliases``：公司名 / 去 ST / 去后缀 / 全角字母归一 / 纯代码；
- ``finance_lexicon``：``stocks.industry`` 去重后写入 ``event_tag='股票行业'``，
  让「半导体」「房地产开发」等行业词命中新闻后能反向召回板块。

幂等：UPSERT；重复运行安全。
运行：
  POSTGRES_HOST=127.0.0.1 python3 backend/scripts/sync_stock_aliases_from_stocks.py
"""

from __future__ import annotations

import logging
import os

import psycopg2
from psycopg2.extras import execute_batch

logger = logging.getLogger("sync_stock_aliases")
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
)

_NAME_SUFFIX_STRIP = ["股份有限公司", "有限公司", "（集团）", "(集团)", "集团股份"]
_NAME_PREFIX_MARKERS = ["*ST", "ST", "SST", "S*ST"]


def _conn():
    return psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "quantmind-db"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "quantmind"),
        password=os.getenv("POSTGRES_PASSWORD", "quantmind2026"),
        dbname=os.getenv("POSTGRES_DB", "quantmind"),
    )


def _normalize_name(raw: str) -> str:
    return (
        str(raw or "")
        .replace(" ", "")
        .replace("　", "")
        .replace("Ａ", "A")
        .replace("Ｂ", "B")
        .strip()
    )


def derive_aliases(name: str, ticker: str) -> list[tuple[str, str, int]]:
    """公司名 → [(alias, alias_type, priority)]，口径与 seed_a_share_stocks 一致。"""
    aliases: list[tuple[str, str, int]] = []
    clean = _normalize_name(name)
    if not clean:
        return aliases

    if len(clean) >= 2:
        aliases.append((clean, "name", 90))

        for prefix in _NAME_PREFIX_MARKERS:
            if clean.startswith(prefix):
                bare = clean[len(prefix) :].strip()
                if len(bare) >= 2:
                    aliases.append((bare, "name_clean", 85))
                break

        short = clean
        for suffix in _NAME_SUFFIX_STRIP:
            if suffix in short:
                short = short.split(suffix, 1)[0]
        short = short.strip()
        if short and short != clean and len(short) >= 2:
            aliases.append((short, "short", 75))

        # 万科Ａ / 招商银行A：去掉尾部 A/B 再入一条，标题里通常只写「万科」
        if len(clean) > 2 and clean[-1] in ("A", "B"):
            bare = clean[:-1].strip()
            if len(bare) >= 2:
                aliases.append((bare, "name_clean", 80))

    # 完整后缀代码 600519.SH + 纯 6 位代码
    aliases.append((ticker, "code", 60))
    code = ticker.split(".")[0] if "." in ticker else ""
    if code and code != ticker:
        aliases.append((code, "code", 50))

    dedup: dict[str, tuple[str, str, int]] = {}
    for alias, alias_type, priority in aliases:
        if len(alias) < 2:
            continue
        prev = dedup.get(alias)
        if prev is None or prev[2] < priority:
            dedup[alias] = (alias, alias_type, priority)
    return list(dedup.values())


def load_stocks(conn) -> list[tuple[str, str, str]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, name, COALESCE(industry, '')
            FROM stocks
            WHERE is_active IS DISTINCT FROM FALSE
              AND symbol IS NOT NULL AND symbol <> ''
              AND name IS NOT NULL AND name <> ''
            ORDER BY symbol
            """
        )
        return [(str(s), str(n), str(i)) for s, n, i in cur.fetchall()]


def upsert_aliases(conn, rows: list[tuple]) -> None:
    sql = """
        INSERT INTO stock_aliases (ticker, alias, alias_type, priority, industry, sector)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (ticker, alias) DO UPDATE
        SET alias_type = EXCLUDED.alias_type,
            priority = EXCLUDED.priority,
            industry = COALESCE(EXCLUDED.industry, stock_aliases.industry),
            sector = COALESCE(EXCLUDED.sector, stock_aliases.sector)
    """
    with conn.cursor() as cur:
        execute_batch(cur, sql, rows, page_size=1000)
    conn.commit()


def upsert_industry_lexicon(conn, industries: list[str]) -> None:
    if not industries:
        return
    sql = """
        INSERT INTO finance_lexicon (term, kind, event_tag, weight, note, enabled)
        VALUES (%s, 'event', '股票行业', 0.5, 'QuantDB rs_hyname 行业', TRUE)
        ON CONFLICT (term, kind) DO UPDATE
        SET event_tag = EXCLUDED.event_tag,
            weight = EXCLUDED.weight,
            note = EXCLUDED.note,
            enabled = TRUE
    """
    with conn.cursor() as cur:
        execute_batch(cur, sql, [(x,) for x in industries], page_size=500)
    conn.commit()


def main() -> int:
    with _conn() as conn:
        stocks = load_stocks(conn)
        if not stocks:
            logger.error("stocks 为空：先运行 sync_stocks_from_quantdb.py")
            return 1

        rows: list[tuple] = []
        industries: set[str] = set()
        for symbol, name, industry in stocks:
            ind = industry or None
            if industry.strip():
                industries.add(industry.strip())
            for alias, alias_type, priority in derive_aliases(name, symbol):
                rows.append((symbol, alias, alias_type, priority, ind, ind))

        upsert_aliases(conn, rows)
        upsert_industry_lexicon(conn, sorted(industries))

        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*), COUNT(DISTINCT ticker) FROM stock_aliases")
            aliases_n, tickers_n = cur.fetchone()
            cur.execute(
                "SELECT COUNT(*) FROM finance_lexicon WHERE event_tag = '股票行业'"
            )
            industry_n = cur.fetchone()[0]
    logger.info(
        "完成：stocks=%d, aliases=%d, tickers=%d, 行业词=%d",
        len(stocks),
        aliases_n,
        tickers_n,
        industry_n,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
