-- upgrade_v1.5.1: 行业/市场级新闻日频读数（P1.1，覆盖无 ticker 文章）
-- 2026-12-06
--
-- 只建表/索引，幂等；不修改 news_stock_daily / 决策链。

BEGIN;

CREATE TABLE IF NOT EXISTS news_industry_daily (
    market            VARCHAR(8)  NOT NULL,
    industry          VARCHAR(64) NOT NULL,
    trade_date        DATE        NOT NULL,
    n_articles        INT         NOT NULL DEFAULT 0,
    n_pos             INT,
    n_neg             INT,
    n_neu             INT,
    sentiment_mean    DOUBLE PRECISION,
    bullishness       DOUBLE PRECISION,
    n_risk            INT,
    n_pos_strong      INT,
    n_sources         INT,
    risk_ratio        DOUBLE PRECISION,
    as_of             TIMESTAMPTZ NOT NULL DEFAULT now(),
    payload           JSONB       NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (market, industry, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_news_industry_daily_date
    ON news_industry_daily (trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_news_industry_daily_market_date
    ON news_industry_daily (market, trade_date DESC);

CREATE TABLE IF NOT EXISTS news_market_daily (
    market            VARCHAR(8)  NOT NULL,
    trade_date        DATE        NOT NULL,
    n_articles        INT         NOT NULL DEFAULT 0,
    n_pos             INT,
    n_neg             INT,
    n_neu             INT,
    sentiment_mean    DOUBLE PRECISION,
    bullishness       DOUBLE PRECISION,
    n_risk            INT,
    n_pos_strong      INT,
    n_sources         INT,
    risk_ratio        DOUBLE PRECISION,
    as_of             TIMESTAMPTZ NOT NULL DEFAULT now(),
    payload           JSONB       NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (market, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_news_market_daily_date
    ON news_market_daily (trade_date DESC);

COMMIT;
