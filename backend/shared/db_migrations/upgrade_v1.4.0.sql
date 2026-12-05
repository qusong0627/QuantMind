-- upgrade_v1.4.0: 新闻中台 3.0 — 事件 / 信号 / 决策日志 / 结果 / 来源可靠性
-- 2026-12-05
--
-- 纪律：
-- * 只建表/索引/触发器，幂等（IF NOT EXISTS），可重复执行；
-- * 不修改现有 news_article_enrichment（文章级特征源保留）；
-- * 决策日志 append-only（触发器禁止 UPDATE/DELETE），回放/审计的唯一事实源。

BEGIN;

-- 1) 来源注册表 ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS news_source (
    source_id       TEXT PRIMARY KEY,
    display_name    TEXT,
    tier            VARCHAR(8) NOT NULL DEFAULT 'C',
    domain          TEXT,
    license         TEXT,
    prior_alpha     DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    prior_beta      DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 2) 原始快照（不可变；Huntly 仍是主档，这里存审计副本/内容哈希） ----------
CREATE TABLE IF NOT EXISTS news_raw_page (
    raw_id          TEXT PRIMARY KEY,
    url_hash        TEXT NOT NULL,
    content_hash    TEXT NOT NULL,
    url             TEXT,
    source_id       TEXT,
    title           TEXT,
    body            TEXT,
    published_at    TIMESTAMPTZ,
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    ingested_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    payload         JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_news_raw_page_url_hash
    ON news_raw_page (url_hash);
CREATE INDEX IF NOT EXISTS idx_news_raw_page_published
    ON news_raw_page (published_at DESC);

-- 3) 事件簇 ----------------------------------------------------------------
CREATE TABLE IF NOT EXISTS news_event (
    event_id            TEXT PRIMARY KEY,
    market              VARCHAR(8) NOT NULL DEFAULT 'CN',
    event_type          VARCHAR(48) NOT NULL,
    category            VARCHAR(24) NOT NULL,
    direction           VARCHAR(8) NOT NULL DEFAULT '中性',
    certainty           VARCHAR(16) NOT NULL DEFAULT 'reported',
    status              VARCHAR(16) NOT NULL DEFAULT 'developing',
    first_source        TEXT,
    first_published_at  TIMESTAMPTZ,
    novelty             DOUBLE PRECISION,
    severity_prior      DOUBLE PRECISION,
    schema_version      VARCHAR(24) NOT NULL DEFAULT 'news_event.v1',
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_news_event_certainty
        CHECK (certainty IN ('rumor', 'reported', 'confirmed', 'official')),
    CONSTRAINT ck_news_event_status
        CHECK (status IN ('developing', 'confirmed', 'retracted'))
);
CREATE INDEX IF NOT EXISTS idx_news_event_first_published
    ON news_event (first_published_at DESC);

CREATE TABLE IF NOT EXISTS news_event_article (
    event_id        TEXT NOT NULL,
    article_id      TEXT NOT NULL,
    source_id       TEXT,
    is_first        BOOLEAN NOT NULL DEFAULT FALSE,
    similarity      DOUBLE PRECISION,
    published_at    TIMESTAMPTZ,
    PRIMARY KEY (event_id, article_id)
);
CREATE INDEX IF NOT EXISTS idx_news_event_article_article
    ON news_event_article (article_id);

CREATE TABLE IF NOT EXISTS news_event_entity (
    event_id        TEXT NOT NULL,
    instrument      VARCHAR(32) NOT NULL,
    role            VARCHAR(24) NOT NULL DEFAULT 'subject',
    match_level     VARCHAR(4) NOT NULL DEFAULT 'L2',
    name            TEXT,
    PRIMARY KEY (event_id, instrument, role)
);
CREATE INDEX IF NOT EXISTS idx_news_event_entity_instrument
    ON news_event_entity (instrument);

-- 4) 模型抽取结果（证据门：quote 必须能在原文中命中） ----------------------
CREATE TABLE IF NOT EXISTS news_extraction (
    id              BIGSERIAL PRIMARY KEY,
    event_id        TEXT NOT NULL,
    field_name      VARCHAR(48) NOT NULL,
    value           JSONB NOT NULL DEFAULT 'null'::jsonb,
    quote           TEXT,
    quote_start     INTEGER,
    quote_end       INTEGER,
    model_version   VARCHAR(64) NOT NULL,
    confidence      DOUBLE PRECISION,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_news_extraction_event
    ON news_extraction (event_id, field_name);

-- 5) 双轨信号（风险/机会分开；按周期） ------------------------------------
CREATE TABLE IF NOT EXISTS news_signal (
    id              BIGSERIAL PRIMARY KEY,
    instrument      VARCHAR(32) NOT NULL,
    trade_date      DATE NOT NULL,
    horizon         VARCHAR(12) NOT NULL,
    risk_score      DOUBLE PRECISION,
    opp_score       DOUBLE PRECISION,
    confidence      DOUBLE PRECISION,
    components      JSONB NOT NULL DEFAULT '{}'::jsonb,
    model_versions  JSONB NOT NULL DEFAULT '{}'::jsonb,
    schema_version  VARCHAR(24) NOT NULL DEFAULT 'news_signal.v1',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (instrument, trade_date, horizon),
    CONSTRAINT ck_news_signal_horizon
        CHECK (horizon IN ('intraday', 'T+1', 'T+5', 'T+20'))
);
CREATE INDEX IF NOT EXISTS idx_news_signal_date
    ON news_signal (trade_date DESC);

-- 6) 决策日志（append-only） ----------------------------------------------
CREATE TABLE IF NOT EXISTS news_decision_log (
    decision_id         TEXT PRIMARY KEY,
    as_of               TIMESTAMPTZ NOT NULL,
    market              VARCHAR(8) NOT NULL DEFAULT 'CN',
    instrument          VARCHAR(32) NOT NULL,
    action              VARCHAR(24) NOT NULL,
    level               VARCHAR(12) NOT NULL,
    confidence          DOUBLE PRECISION,
    event_ids           JSONB NOT NULL DEFAULT '[]'::jsonb,
    input_article_ids   JSONB NOT NULL DEFAULT '[]'::jsonb,
    score_components    JSONB NOT NULL DEFAULT '{}'::jsonb,
    model_versions      JSONB NOT NULL DEFAULT '{}'::jsonb,
    evidence            JSONB NOT NULL DEFAULT '[]'::jsonb,
    latency_ms          INTEGER,
    schema_version      VARCHAR(32) NOT NULL DEFAULT 'news_decision_log.v1',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_news_decision_log_as_of
    ON news_decision_log (as_of DESC);
CREATE INDEX IF NOT EXISTS idx_news_decision_log_instrument
    ON news_decision_log (instrument, as_of DESC);

CREATE OR REPLACE FUNCTION news_decision_log_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' OR TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'news_decision_log is append-only';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_news_decision_log_append_only
    ON news_decision_log;
CREATE TRIGGER trg_news_decision_log_append_only
    BEFORE UPDATE OR DELETE ON news_decision_log
    FOR EACH ROW EXECUTE FUNCTION news_decision_log_append_only();

-- 7) 结果标签（T+1/T+5/T+20） --------------------------------------------
CREATE TABLE IF NOT EXISTS news_outcome (
    decision_id     TEXT PRIMARY KEY,
    instrument      VARCHAR(32),
    trade_date      DATE,
    car_t1          DOUBLE PRECISION,
    car_t5          DOUBLE PRECISION,
    car_t20         DOUBLE PRECISION,
    max_drawdown    DOUBLE PRECISION,
    hit             BOOLEAN,
    label           VARCHAR(24),
    payload         JSONB NOT NULL DEFAULT '{}'::jsonb,
    computed_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_news_outcome_date
    ON news_outcome (trade_date DESC);

-- 8) 来源可靠性（Beta 先验 + EWMA） ---------------------------------------
CREATE TABLE IF NOT EXISTS news_source_reliability (
    source_id       TEXT NOT NULL,
    event_family    VARCHAR(48) NOT NULL,
    horizon         VARCHAR(12) NOT NULL,
    hits            INTEGER NOT NULL DEFAULT 0,
    n               INTEGER NOT NULL DEFAULT 0,
    weight          DOUBLE PRECISION,
    sample          JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, event_family, horizon)
);

-- 9) 人工金标（晋级门槛与校准的唯一标签源） ------------------------------
CREATE TABLE IF NOT EXISTS news_gold_label (
    id              BIGSERIAL PRIMARY KEY,
    article_id      TEXT,
    event_id        TEXT,
    labels          JSONB NOT NULL DEFAULT '{}'::jsonb,
    annotator       TEXT,
    adjudicated     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_news_gold_label_event
    ON news_gold_label (event_id);

COMMIT;
