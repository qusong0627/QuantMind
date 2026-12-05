-- upgrade_v1.5.0: 新闻 → 个股日频特征（P0）
-- 2026-12-05
--
-- 纪律：
-- * 只建表/索引，幂等（IF NOT EXISTS），可重复执行；
-- * 不修改 news_article_enrichment / news_stock_tags / 决策链任何表；
-- * 本表是“特征出口”，不是决策入口：新闻层仍由 3.0 契约约束。

BEGIN;

-- 1) 个股 × 交易日 日频新闻特征 -------------------------------------------
CREATE TABLE IF NOT EXISTS news_stock_daily (
    market              VARCHAR(8)  NOT NULL,
    symbol              VARCHAR(32) NOT NULL,
    trade_date          DATE        NOT NULL,
    feature_version     VARCHAR(24) NOT NULL,
    n_articles          INT         NOT NULL DEFAULT 0,
    n_pre_open          INT         NOT NULL DEFAULT 0,
    n_intraday          INT         NOT NULL DEFAULT 0,
    n_pos               INT,
    n_neg               INT,
    n_neu               INT,
    sentiment_mean      DOUBLE PRECISION,
    sentiment_max_abs   DOUBLE PRECISION,
    sentiment_conf_mean DOUBLE PRECISION,
    bullishness         DOUBLE PRECISION,
    n_risk              INT,
    n_weak              INT,
    n_warn              INT,
    n_pos_strong        INT,
    n_pos_move          INT,
    event_tag_counts    JSONB       NOT NULL DEFAULT '{}'::jsonb,
    n_sources           INT,
    source_hhi          DOUBLE PRECISION,
    n_pre_open_risk     INT,
    n_pre_open_pos      INT,
    as_of               TIMESTAMPTZ NOT NULL DEFAULT now(),
    payload             JSONB       NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (market, symbol, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_news_stock_daily_date
    ON news_stock_daily (trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_news_stock_daily_market_date
    ON news_stock_daily (market, trade_date DESC);

-- 2) 构建审计（每次 run × 交易日）-----------------------------------------
CREATE TABLE IF NOT EXISTS news_feature_run (
    run_id          BIGSERIAL PRIMARY KEY,
    market          VARCHAR(8)  NOT NULL,
    trade_date      DATE        NOT NULL,
    feature_version VARCHAR(24) NOT NULL,
    status          VARCHAR(16) NOT NULL,   -- ok / blocked / failed
    n_articles      INT,
    n_symbols       INT,
    guard_counts    JSONB       NOT NULL DEFAULT '{}'::jsonb,
    error           TEXT,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_news_feature_run_market_date
    ON news_feature_run (market, trade_date DESC);

-- 3) 增量水位（迟到 enrichment 的补偿重建用）-------------------------------
CREATE TABLE IF NOT EXISTS news_feature_state (
    market            VARCHAR(8) PRIMARY KEY,
    feature_version   VARCHAR(24) NOT NULL,
    last_enriched_at  TIMESTAMPTZ,
    last_success_at   TIMESTAMPTZ,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 4) 外部标题金标：同一 article_id 只允许一条外部金标 -----------------------
-- 导入脚本先删「未复核」的旧行，再插入；已复核行不覆盖。
CREATE UNIQUE INDEX IF NOT EXISTS uq_news_gold_label_external_article
    ON news_gold_label (article_id)
    WHERE annotator = 'external_bert_headlines';

COMMIT;
