-- ============================================================
-- QuantMind OSS Database Initialization Script
-- Creates all missing tables for a fresh deployment
-- 含默认管理员 seed（admin / admin123，幂等 ON CONFLICT DO NOTHING）
-- Run: docker exec -i quantmind-db psql -U quantmind -d quantmind < /tmp/quantmind_init.sql
-- ============================================================

-- ========================
-- 1. STRATEGIES (核心表 - 报错的表)
-- ========================
CREATE TABLE IF NOT EXISTS strategies (
    id                SERIAL PRIMARY KEY,
    user_id           INTEGER NOT NULL,
    name              TEXT NOT NULL,
    description       TEXT,
    strategy_type     TEXT DEFAULT 'CUSTOM',
    status            TEXT DEFAULT 'DRAFT',
    config            JSONB DEFAULT '{}',
    parameters        JSONB DEFAULT '{}',
    execution_config  JSONB DEFAULT '{}',
    code              TEXT,
    cos_url           TEXT,
    cos_key           TEXT,
    code_hash         VARCHAR(64),
    file_size         INTEGER DEFAULT 0,
    tags              TEXT[] DEFAULT '{}',
    is_public         BOOLEAN DEFAULT FALSE,
    shared_users      JSONB DEFAULT '[]',
    backtest_count    INTEGER DEFAULT 0,
    view_count        INTEGER DEFAULT 0,
    like_count        INTEGER DEFAULT 0,
    version           INTEGER DEFAULT 1,
    is_verified       BOOLEAN DEFAULT FALSE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_strategies_user_id ON strategies (user_id);
CREATE INDEX IF NOT EXISTS idx_strategies_status ON strategies (status);
CREATE INDEX IF NOT EXISTS idx_strategies_is_public ON strategies (is_public) WHERE is_public = TRUE;

-- ========================
-- 2. STOCK_DAILY_LATEST (行情数据 - 分区表)
-- ========================
CREATE TABLE IF NOT EXISTS stock_daily_latest (
    trade_date        DATE NOT NULL,
    symbol            VARCHAR(20) NOT NULL,
    open              DOUBLE PRECISION,
    high              DOUBLE PRECISION,
    low               DOUBLE PRECISION,
    close             DOUBLE PRECISION,
    volume            DOUBLE PRECISION,
    amount            DOUBLE PRECISION,
    adj_factor        DOUBLE PRECISION,
    stock_name        VARCHAR(100),
    industry          VARCHAR(100),
    pe_ttm            DOUBLE PRECISION,
    pb                DOUBLE PRECISION,
    bp                DOUBLE PRECISION,
    ep_ttm            DOUBLE PRECISION,
    roe               DOUBLE PRECISION,
    ln_mv_total       DOUBLE PRECISION,
    total_mv          DOUBLE PRECISION,
    float_mv          DOUBLE PRECISION,
    turnover_rate     DOUBLE PRECISION,
    pct_change        DOUBLE PRECISION,
    is_st             INTEGER DEFAULT 0,
    idx_hs300         INTEGER DEFAULT 0,
    idx_zz1000        INTEGER DEFAULT 0,
    idx_chinext       INTEGER DEFAULT 0,
    idx_margin        INTEGER DEFAULT 0,
    idx_all           INTEGER DEFAULT 0,
    ma5               DOUBLE PRECISION,
    ma10              DOUBLE PRECISION,
    ma20              DOUBLE PRECISION,
    ma60              DOUBLE PRECISION,
    ma_gap_5          DOUBLE PRECISION,
    ma_gap_10         DOUBLE PRECISION,
    ma_gap_20         DOUBLE PRECISION,
    return_1d         DOUBLE PRECISION,
    return_3d         DOUBLE PRECISION,
    return_5d         DOUBLE PRECISION,
    return_10d        DOUBLE PRECISION,
    return_20d        DOUBLE PRECISION,
    return_60d        DOUBLE PRECISION,
    vol_std_5         DOUBLE PRECISION,
    vol_std_20        DOUBLE PRECISION,
    vol_std_60        DOUBLE PRECISION,
    vol_atr_14        DOUBLE PRECISION,
    rsi_14            DOUBLE PRECISION,
    rsi_6             DOUBLE PRECISION,
    kdj_k             DOUBLE PRECISION,
    macd_hist         DOUBLE PRECISION,
    beta_20           DOUBLE PRECISION,
    volume_ratio_5    DOUBLE PRECISION,
    volume_ratio_20   DOUBLE PRECISION,
    volume_ma_5       DOUBLE PRECISION,
    amount_ma_5       DOUBLE PRECISION,
    -- v1.1.0（data/upgrade_v1.1.0.sql）起是**数值**趋势值（正=递增/负=递减），
    -- 前端 rVolumeTrend 也按符号渲染。这里长期误留 BOOLEAN：活库经 upgrade 脚本
    -- 已是 double precision，但全新库由本文件建表会建成 boolean，投研平台候选池
    -- 的 COALESCE(volume_trend_3d, 0) 随即抛 DatatypeMismatchError —— 即
    -- 2026-09 那次「候选池接口 500」在纯净部署上的复现。
    volume_trend_3d   DOUBLE PRECISION,
    main_flow         DOUBLE PRECISION,
    flow_net_amount   DOUBLE PRECISION,
    inst_ownership    DOUBLE PRECISION,
    profit_growth     DOUBLE PRECISION,
    listing_market    VARCHAR(20),
    listed_days       INTEGER,
    concept_ai        DOUBLE PRECISION,
    concept_chip      DOUBLE PRECISION,
    concept_new_energy DOUBLE PRECISION,
    concept_pv        DOUBLE PRECISION,
    concept_lithium   DOUBLE PRECISION,
    concept_military  DOUBLE PRECISION,
    concept_medical   DOUBLE PRECISION,
    concept_fintech   DOUBLE PRECISION,
    concept_consumption DOUBLE PRECISION,
    concept_state_owned DOUBLE PRECISION,
    consecutive_limit_up_days INTEGER DEFAULT 0,
    PRIMARY KEY (trade_date, symbol)
);

CREATE INDEX IF NOT EXISTS idx_sdl_symbol ON stock_daily_latest (symbol);
CREATE INDEX IF NOT EXISTS idx_sdl_date ON stock_daily_latest (trade_date DESC);

-- ========================
-- 3. STOCKS (股票主表)
-- NOTE: 兼容 seed_a_share_stocks.py(symbol/name/is_active) 与
--       stream Symbol / engine StockBasicInfo 模型(stock_code/stock_name/status/market_cap)
-- ========================
CREATE TABLE IF NOT EXISTS stocks (
    id              SERIAL PRIMARY KEY,
    symbol          VARCHAR(20) NOT NULL UNIQUE,
    name            VARCHAR(200),
    stock_code      VARCHAR(20),
    stock_name      VARCHAR(200),
    exchange        VARCHAR(20),
    market          VARCHAR(20),
    industry        VARCHAR(200),
    sector          VARCHAR(200),
    market_cap      VARCHAR(50),
    status          INTEGER DEFAULT 1,
    is_active       BOOLEAN DEFAULT TRUE,
    list_date       DATE,
    created_at      TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_stocks_name ON stocks (name);
CREATE INDEX IF NOT EXISTS idx_stocks_exchange ON stocks (exchange);

-- ========================
-- 3.5 USERS (用户主表)
-- NOTE: 列定义与 backend/services/api/user_app/models/user.py 的 User 模型一致
--       （此前缺失导致认证/社区/策略存储等模块查询失败）
-- ========================
CREATE TABLE IF NOT EXISTS users (
    id              SERIAL PRIMARY KEY,
    user_id         VARCHAR(64) NOT NULL UNIQUE,
    tenant_id       VARCHAR(64) NOT NULL,
    username        VARCHAR(128) NOT NULL,
    email           VARCHAR(255),
    phone_number    VARCHAR(32),
    password_hash   VARCHAR(255) NOT NULL,
    is_active       BOOLEAN DEFAULT TRUE,
    is_verified     BOOLEAN DEFAULT FALSE,
    is_admin        BOOLEAN DEFAULT FALSE,
    is_locked       BOOLEAN DEFAULT FALSE,
    last_login_at   TIMESTAMPTZ,
    last_login_ip   VARCHAR(64),
    login_count     INTEGER DEFAULT 0,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW(),
    is_deleted      BOOLEAN DEFAULT FALSE,
    deleted_at      TIMESTAMPTZ,
    CONSTRAINT uq_users_tenant_username UNIQUE (tenant_id, username),
    CONSTRAINT uq_users_tenant_email UNIQUE (tenant_id, email),
    CONSTRAINT uq_users_tenant_phone UNIQUE (tenant_id, phone_number)
);
CREATE INDEX IF NOT EXISTS idx_users_tenant_id ON users (tenant_id);
CREATE INDEX IF NOT EXISTS idx_users_user_id ON users (user_id);
CREATE INDEX IF NOT EXISTS idx_users_username ON users (username);
CREATE INDEX IF NOT EXISTS idx_users_is_deleted ON users (is_deleted);


-- ========================
-- 4. STOCK_INDUSTRY
-- ========================
CREATE TABLE IF NOT EXISTS stock_industry (
    id              SERIAL PRIMARY KEY,
    stock_code      VARCHAR(20) NOT NULL,
    industry_name   VARCHAR(200),
    industry_code   VARCHAR(50),
    sector_name     VARCHAR(200),
    sector_code     VARCHAR(50),
    concept_tags    TEXT,
    created_at      TIMESTAMP DEFAULT NOW(),
    updated_at      TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_stock_industry_code ON stock_industry (stock_code);

-- ========================
-- 5. STOCK_ALIASES (from 2026_05_25 SQL)
-- ========================
CREATE TABLE IF NOT EXISTS stock_aliases (
    id          BIGSERIAL    PRIMARY KEY,
    ticker      VARCHAR(16)  NOT NULL,
    alias       VARCHAR(64)  NOT NULL,
    alias_type  VARCHAR(16)  NOT NULL,
    priority    SMALLINT     NOT NULL DEFAULT 50,
    industry    VARCHAR(64),
    sector      VARCHAR(64),
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (ticker, alias)
);

CREATE INDEX IF NOT EXISTS idx_stock_aliases_alias ON stock_aliases (alias);
CREATE INDEX IF NOT EXISTS idx_stock_aliases_ticker ON stock_aliases (ticker);

-- ========================
-- 6. NEWS_ARTICLE_ENRICHMENT (from 2026_05_25 SQL)
-- ========================
CREATE TABLE IF NOT EXISTS news_article_enrichment (
    huntly_page_id      BIGINT      PRIMARY KEY,
    tickers             TEXT[]      NOT NULL DEFAULT '{}',
    industries          TEXT[]      NOT NULL DEFAULT '{}',
    event_tags          TEXT[]      NOT NULL DEFAULT '{}',
    sentiment_score     REAL,
    sentiment_label     VARCHAR(16),
    sentiment_confidence REAL,
    enriched_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    model_version       VARCHAR(64) NOT NULL,
    title_hash          BIGINT,
    title               TEXT,
    error               TEXT,
    -- extended columns from migrations
    countries           TEXT[]      NOT NULL DEFAULT '{}',
    regions             TEXT[]      NOT NULL DEFAULT '{}',
    key_terms           TEXT[]      NOT NULL DEFAULT '{}',
    date_entities       TEXT[]      NOT NULL DEFAULT '{}',
    entity_sentiments   JSONB       NOT NULL DEFAULT '{}',
    provinces           TEXT[]      NOT NULL DEFAULT '{}',
    cities              TEXT[]      NOT NULL DEFAULT '{}',
    politicians         TEXT[]      NOT NULL DEFAULT '{}',
    visits              TEXT[]      NOT NULL DEFAULT '{}',
    departments         TEXT[]      NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_news_enrichment_tickers
    ON news_article_enrichment USING GIN (tickers);
CREATE INDEX IF NOT EXISTS idx_news_enrichment_industries
    ON news_article_enrichment USING GIN (industries);
CREATE INDEX IF NOT EXISTS idx_news_enrichment_event_tags
    ON news_article_enrichment USING GIN (event_tags);
CREATE INDEX IF NOT EXISTS idx_news_enrichment_label
    ON news_article_enrichment (sentiment_label, enriched_at DESC);
CREATE INDEX IF NOT EXISTS idx_news_enrichment_score
    ON news_article_enrichment (sentiment_score DESC NULLS LAST);

-- ========================
-- 6.5 QM_NEWS_SUBSCRIPTION（资讯中心 2.0：订阅个股新闻置顶）
-- ========================
CREATE TABLE IF NOT EXISTS qm_news_subscription (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       TEXT NOT NULL DEFAULT 'default',
    user_id         TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    name            TEXT,
    pinned          BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    source          TEXT NOT NULL DEFAULT 'manual',
    last_synced_at  TIMESTAMPTZ,
    last_read_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, user_id, symbol)
);
CREATE INDEX IF NOT EXISTS idx_news_sub_user
    ON qm_news_subscription (tenant_id, user_id, pinned DESC, sort_order);

-- ========================
-- 7. FINANCE_LEXICON (from 2026_05_25 SQL)
-- ========================
CREATE TABLE IF NOT EXISTS finance_lexicon (
    id          BIGSERIAL    PRIMARY KEY,
    term        VARCHAR(64)  NOT NULL,
    kind        VARCHAR(16)  NOT NULL,
    event_tag   VARCHAR(32),
    weight      REAL         NOT NULL DEFAULT 1.0,
    note        TEXT,
    enabled     BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (term, kind)
);

CREATE INDEX IF NOT EXISTS idx_lexicon_kind_enabled ON finance_lexicon (kind, enabled);

-- ========================
-- 8. STOCK_POOL_FILES
-- ========================
CREATE TABLE IF NOT EXISTS stock_pool_files (
    id              SERIAL PRIMARY KEY,
    tenant_id       VARCHAR(50) DEFAULT 'default',
    user_id         VARCHAR(50) NOT NULL,
    pool_name       VARCHAR(200),
    session_id      VARCHAR(100),
    file_key        VARCHAR(500) NOT NULL,
    file_url        VARCHAR(1000),
    relative_path   VARCHAR(500),
    format          VARCHAR(10) DEFAULT 'csv',
    file_size       INTEGER,
    code_hash       VARCHAR(64),
    stock_count     INTEGER,
    is_active       BOOLEAN DEFAULT TRUE,
    created_at      TIMESTAMP DEFAULT NOW(),
    updated_at      TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_spf_user_id ON stock_pool_files (user_id);

-- ========================
-- 9. STRATEGY_LOOP_TASKS
-- ========================
CREATE TABLE IF NOT EXISTS strategy_loop_tasks (
    task_id         TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL,
    tenant_id       TEXT NOT NULL DEFAULT 'default',
    status          TEXT NOT NULL,
    error_message   TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_json    JSONB,
    result_json     JSONB
);

-- ========================
-- 10. PIPELINE_RUNS
-- ========================
CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id          TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL,
    tenant_id       TEXT NOT NULL DEFAULT 'default',
    status          TEXT NOT NULL,
    stage           TEXT NOT NULL,
    error_message   TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_json    JSONB,
    result_json     JSONB
);

-- ========================
-- 11. ENGINE_FEATURE_RUNS
-- ========================
CREATE TABLE IF NOT EXISTS engine_feature_runs (
    run_id          TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL DEFAULT 'default',
    user_id         TEXT NOT NULL,
    trade_date      DATE NOT NULL,
    model_name      TEXT,
    model_version   TEXT,
    feature_version TEXT,
    feature_dim     INTEGER,
    window_start    TIMESTAMPTZ,
    window_end      TIMESTAMPTZ,
    status          TEXT NOT NULL,
    expected_symbols INTEGER,
    ready_symbols   INTEGER,
    missing_symbols INTEGER,
    source          TEXT,
    checksum        TEXT,
    quality         JSONB,
    error_message   TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW()
);

-- ========================
-- 12. ENGINE_SIGNAL_SCORES
-- ========================
CREATE TABLE IF NOT EXISTS engine_signal_scores (
    id              BIGSERIAL PRIMARY KEY,
    run_id          TEXT NOT NULL,
    tenant_id       TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    trade_date      DATE NOT NULL,
    symbol          TEXT NOT NULL,
    model_version   TEXT,
    feature_version TEXT,
    light_score     DOUBLE PRECISION,
    tft_score       DOUBLE PRECISION,
    fusion_score    DOUBLE PRECISION NOT NULL,
    risk_weight     DOUBLE PRECISION DEFAULT 1.0,
    regime          TEXT DEFAULT 'normal',
    score_rank      INTEGER,
    universe_tag    TEXT,
    signal_side     TEXT,
    expected_price  DOUBLE PRECISION,
    quality         JSONB,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    -- T-P1-01 Signal 契约列（历史 NULL：market→CN, source→batch）
    market          TEXT,
    rank_pct        DOUBLE PRECISION,
    source          TEXT,
    signal_ts       TIMESTAMPTZ,
    -- expected_price 的取价来源：live=盘中实时快照 / prev_close=盘前兜底上一交易日收盘
    -- （自动推理 08:00 时行情快照尚未开始写，历史 NULL 视为来源未知）
    expected_price_source TEXT,
    UNIQUE (tenant_id, user_id, trade_date, symbol, model_version, feature_version, run_id)
);

CREATE INDEX IF NOT EXISTS idx_ess_run_id ON engine_signal_scores (run_id);
CREATE INDEX IF NOT EXISTS idx_ess_trade_date ON engine_signal_scores (trade_date DESC);
-- 研究总控 dossier 的「每 (market,source) 最新批次」查询靠这条索引做 index scan 首行；
-- 缺它时 2,200 万行走 parallel seq scan + sort，20s statement_timeout 直接 QueryCanceled
-- （2026-10-30 实测，连续四天模型分数不可读）。查询侧已改为 VALUES × LATERAL。
CREATE INDEX IF NOT EXISTS idx_ess_market_source_date_ts
    ON engine_signal_scores (market, source, trade_date DESC, signal_ts DESC NULLS LAST);

-- ========================
-- 13. ENGINE_DISPATCH_BATCHES
-- ========================
CREATE TABLE IF NOT EXISTS engine_dispatch_batches (
    batch_id            TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL,
    tenant_id           TEXT NOT NULL DEFAULT 'default',
    user_id             TEXT NOT NULL,
    trade_date          DATE NOT NULL,
    strategy_id         TEXT,
    trading_mode        TEXT,
    stage               TEXT NOT NULL,
    stage_updated_at    TIMESTAMPTZ,
    total_signals       INTEGER,
    dispatched_signals  INTEGER,
    acked_signals       INTEGER,
    order_submitted_count INTEGER,
    order_filled_count  INTEGER,
    failed_count        INTEGER,
    trace_id            TEXT,
    last_error          TEXT,
    created_at          TIMESTAMPTZ DEFAULT NOW(),
    updated_at          TIMESTAMPTZ DEFAULT NOW()
);

-- ========================
-- 14. ENGINE_DISPATCH_ITEMS
-- ========================
CREATE TABLE IF NOT EXISTS engine_dispatch_items (
    id                  BIGSERIAL PRIMARY KEY,
    batch_id            TEXT NOT NULL,
    run_id              TEXT NOT NULL,
    signal_id           TEXT,
    client_order_id     TEXT UNIQUE,
    tenant_id           TEXT NOT NULL DEFAULT 'default',
    user_id             TEXT NOT NULL,
    trade_date          DATE NOT NULL,
    symbol              TEXT NOT NULL,
    action              TEXT NOT NULL,
    quantity            DOUBLE PRECISION,
    price               DOUBLE PRECISION,
    score               DOUBLE PRECISION,
    dispatch_status     TEXT NOT NULL,
    order_id            UUID,
    exchange_order_id   TEXT,
    exchange_trade_id   TEXT,
    exec_message        TEXT,
    created_at          TIMESTAMPTZ DEFAULT NOW(),
    updated_at          TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_edi_batch_id ON engine_dispatch_items (batch_id);
CREATE INDEX IF NOT EXISTS idx_edi_symbol ON engine_dispatch_items (symbol);

-- ========================
-- 15. QM_RESEARCH_CANDIDATE_SNAPSHOT
-- ========================
CREATE TABLE IF NOT EXISTS qm_research_candidate_snapshot (
    id                      BIGSERIAL PRIMARY KEY,
    tenant_id               TEXT NOT NULL,
    user_id                 TEXT NOT NULL,
    run_id                  TEXT NOT NULL,
    model_id                TEXT,
    data_trade_date         DATE,
    prediction_trade_date   DATE,
    symbol                  TEXT NOT NULL,
    fusion_score            DOUBLE PRECISION,
    score_rank              INTEGER,
    signal_side             TEXT,
    expected_price          DOUBLE PRECISION,
    universe_tag            TEXT,
    confidence_level        TEXT,
    thesis_summary          TEXT,
    created_at              TIMESTAMPTZ DEFAULT NOW(),
    updated_at              TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (tenant_id, user_id, run_id, symbol)
);

-- ========================
-- 16. QM_TRADING_AGENTS_HISTORY
-- ========================
CREATE TABLE IF NOT EXISTS qm_trading_agents_history (
    analysis_id     TEXT PRIMARY KEY,
    ticker          TEXT,
    trade_date      TEXT,
    signal          TEXT,
    llm_provider    TEXT,
    deep_think_llm  TEXT,
    quick_think_llm TEXT,
    stage_reports   JSONB,
    final_state     JSONB,
    stats           JSONB,
    elapsed_seconds DOUBLE PRECISION,
    error           TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_tah_ticker ON qm_trading_agents_history (ticker);
CREATE INDEX IF NOT EXISTS idx_tah_trade_date ON qm_trading_agents_history (trade_date);

-- ========================
-- 17. QM_USER_WATCHLIST
-- ========================
CREATE TABLE IF NOT EXISTS qm_user_watchlist (
    id                  BIGSERIAL PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    symbol              TEXT NOT NULL,
    stock_name          TEXT,
    added_at            TIMESTAMPTZ DEFAULT NOW(),
    source_run_id       TEXT,
    features_snapshot   JSONB,
    updated_at          TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (tenant_id, user_id, symbol)
);

-- ========================
-- 18. QM_USER_RESEARCH_POOL
-- ========================
CREATE TABLE IF NOT EXISTS qm_user_research_pool (
    id                  BIGSERIAL PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    symbol              TEXT NOT NULL,
    stock_name          TEXT,
    added_at            TIMESTAMPTZ DEFAULT NOW(),
    source_run_id       TEXT,
    status              TEXT,
    model_id            TEXT,
    fusion_score        DOUBLE PRECISION,
    thesis_summary      TEXT,
    features_snapshot   JSONB,
    updated_at          TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (tenant_id, user_id, symbol)
);

-- ========================
-- 19. QM_FEATURE_CATEGORY
-- ========================
CREATE TABLE IF NOT EXISTS qm_feature_category (
    category_id     VARCHAR PRIMARY KEY,
    category_name   VARCHAR,
    sort_order      INTEGER,
    description     TEXT
);

-- ========================
-- 20. QM_FEATURE_DEFINITION
-- ========================
CREATE TABLE IF NOT EXISTS qm_feature_definition (
    feature_id          UUID,
    feature_key         VARCHAR PRIMARY KEY,
    feature_name        VARCHAR,
    explanation         TEXT DEFAULT '',
    formula             TEXT,
    category_id         VARCHAR REFERENCES qm_feature_category (category_id),
    source_table_fields TEXT,
    updated_at          TIMESTAMPTZ DEFAULT NOW()
);

-- ========================
-- 21. QM_FEATURE_SET_VERSION
-- ========================
CREATE TABLE IF NOT EXISTS qm_feature_set_version (
    version_id      VARCHAR PRIMARY KEY,
    version_name    VARCHAR,
    status          VARCHAR,
    feature_count   INTEGER,
    effective_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- ========================
-- 22. QM_FEATURE_SET_ITEM
-- ========================
CREATE TABLE IF NOT EXISTS qm_feature_set_item (
    id              SERIAL PRIMARY KEY,
    version_id      VARCHAR REFERENCES qm_feature_set_version (version_id),
    category_id     VARCHAR REFERENCES qm_feature_category (category_id),
    feature_key     VARCHAR REFERENCES qm_feature_definition (feature_key),
    order_no        INTEGER,
    enabled         BOOLEAN DEFAULT TRUE,
    UNIQUE (version_id, feature_key)
);

-- ========================
-- 22.1 QUANTDB TRAINING FACTOR CATALOG (direct-read)
-- ========================
CREATE TABLE IF NOT EXISTS qm_quantdb_factor_field (
    market          VARCHAR(16) NOT NULL DEFAULT 'CN',
    dataset_id      VARCHAR(64) NOT NULL,
    column_name     VARCHAR(128) NOT NULL,
    data_type       VARCHAR(64),
    schema_hash     VARCHAR(128) NOT NULL DEFAULT '',
    min_date        DATE,
    max_date        DATE,
    is_present      BOOLEAN NOT NULL DEFAULT TRUE,
    discovered_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (market, dataset_id, column_name)
);

CREATE TABLE IF NOT EXISTS qm_training_factor_catalog_version (
    version_id      VARCHAR(64) PRIMARY KEY,
    version_name    VARCHAR(128) NOT NULL,
    status          VARCHAR(16) NOT NULL DEFAULT 'draft',
    source_dataset  VARCHAR(64),
    created_by      VARCHAR(128),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    published_at    TIMESTAMPTZ,
    CHECK (status IN ('draft', 'published', 'archived'))
);

CREATE TABLE IF NOT EXISTS qm_training_factor_mapping (
    mapping_id       VARCHAR(64) PRIMARY KEY,
    version_id       VARCHAR(64) NOT NULL REFERENCES qm_training_factor_catalog_version(version_id) ON DELETE CASCADE,
    source_dataset   VARCHAR(64) NOT NULL,
    source_column    VARCHAR(128) NOT NULL,
    feature_key      VARCHAR(128) NOT NULL,
    display_name     VARCHAR(256) NOT NULL,
    category_id      VARCHAR(64) NOT NULL,
    category_name    VARCHAR(128) NOT NULL,
    enabled          BOOLEAN NOT NULL DEFAULT TRUE,
    default_selected BOOLEAN NOT NULL DEFAULT FALSE,
    required         BOOLEAN NOT NULL DEFAULT FALSE,
    sort_order       INTEGER NOT NULL DEFAULT 0,
    UNIQUE(version_id, source_dataset, feature_key),
    UNIQUE(version_id, source_dataset, source_column)
);

CREATE INDEX IF NOT EXISTS idx_qm_training_factor_mapping_version
    ON qm_training_factor_mapping(version_id, source_dataset, category_id, sort_order);

-- ========================
-- 23. QM_MARKET_CALENDAR_DAY
-- ========================
CREATE TABLE IF NOT EXISTS qm_market_calendar_day (
    market          VARCHAR(32) NOT NULL,
    trade_date      DATE NOT NULL,
    is_trading_day  BOOLEAN NOT NULL,
    timezone        VARCHAR(64) NOT NULL DEFAULT 'Asia/Shanghai',
    source          VARCHAR(64) NOT NULL DEFAULT 'manual',
    version         VARCHAR(64),
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL DEFAULT '*',
    metadata_json   JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (market, trade_date, tenant_id, user_id)
);

-- ========================
-- 24. QM_MARKET_TRADING_SESSION
-- ========================
CREATE TABLE IF NOT EXISTS qm_market_trading_session (
    market          VARCHAR(32) NOT NULL,
    session_name    VARCHAR(64) NOT NULL,
    start_time      TIME NOT NULL,
    end_time        TIME NOT NULL,
    cross_day       BOOLEAN NOT NULL DEFAULT FALSE,
    trade_date_rule VARCHAR(64) NOT NULL DEFAULT 'TRADE_DATE',
    timezone        VARCHAR(64) NOT NULL DEFAULT 'Asia/Shanghai',
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL DEFAULT '*',
    metadata_json   JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (market, session_name, tenant_id, user_id)
);

-- ========================
-- 25. QM_MARKET_CALENDAR_EXCEPTION
-- ========================
CREATE TABLE IF NOT EXISTS qm_market_calendar_exception (
    id              BIGSERIAL PRIMARY KEY,
    market          VARCHAR(32) NOT NULL,
    trade_date      DATE NOT NULL,
    action          VARCHAR(16) NOT NULL,
    reason          TEXT,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL DEFAULT '*',
    approved_by     VARCHAR(128),
    metadata_json   JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ========================
-- 26. QM_MARKET_CALENDAR_VERSION
-- ========================
CREATE TABLE IF NOT EXISTS qm_market_calendar_version (
    market          VARCHAR(32) NOT NULL,
    year            INTEGER NOT NULL,
    checksum        VARCHAR(128) NOT NULL,
    status          VARCHAR(32) NOT NULL DEFAULT 'draft',
    source          VARCHAR(64),
    published_at    TIMESTAMPTZ,
    metadata_json   JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (market, year)
);

-- ========================
-- 27. DATA_QUALITY_ALERTS (from 2026_05_24 SQL)
-- ========================
CREATE TABLE IF NOT EXISTS data_quality_alerts (
    id              BIGSERIAL PRIMARY KEY,
    alert_type      VARCHAR(32) NOT NULL,
    severity        VARCHAR(16) NOT NULL,
    market          VARCHAR(8),
    field           VARCHAR(48),
    source          VARCHAR(32),
    symbol          VARCHAR(32),
    trade_date      DATE,
    message         TEXT NOT NULL,
    details         JSONB,
    acknowledged    BOOLEAN NOT NULL DEFAULT FALSE,
    acknowledged_by VARCHAR(64),
    acknowledged_at TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_dqa_created_at ON data_quality_alerts (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_dqa_unack_severity ON data_quality_alerts (acknowledged, severity, created_at DESC) WHERE acknowledged = FALSE;
CREATE INDEX IF NOT EXISTS idx_dqa_market_field ON data_quality_alerts (market, field, created_at DESC);

-- ========================
-- 28. REAL_ACCOUNT_BASELINES
-- ========================
CREATE TABLE IF NOT EXISTS real_account_baselines (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    account_id      TEXT NOT NULL,
    initial_equity  DOUBLE PRECISION,
    first_snapshot_at TIMESTAMPTZ,
    source          TEXT DEFAULT 'qmt_bridge_first_report',
    UNIQUE (tenant_id, user_id, account_id)
);

-- ========================
-- 29. TRADING_CALENDAR (simple version from SQL)
-- ========================
CREATE TABLE IF NOT EXISTS trading_calendar (
    market         VARCHAR(8)  NOT NULL,
    trade_date     DATE        NOT NULL,
    is_trading     BOOLEAN     NOT NULL,
    is_half_day    BOOLEAN     NOT NULL DEFAULT FALSE,
    note           TEXT,
    source         VARCHAR(32),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (market, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_trading_calendar_market_trading ON trading_calendar (market, is_trading, trade_date);

-- ========================
-- 30. AI_STRATEGIES (legacy table)
-- ========================
CREATE TABLE IF NOT EXISTS ai_strategies (
    id              SERIAL PRIMARY KEY,
    strategy_id     VARCHAR(64) UNIQUE,
    user_id         VARCHAR(64),
    name            VARCHAR(255),
    description     TEXT,
    market          VARCHAR(32),
    risk_level      VARCHAR(16),
    provider        VARCHAR(32),
    code            TEXT,
    cos_file_key    VARCHAR(500),
    cos_file_url    VARCHAR(1000),
    factors         TEXT,
    risk_controls   TEXT,
    assumptions     TEXT,
    notes           TEXT,
    created_at      TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ai_strategies_user_id ON ai_strategies (user_id);

-- ========================
-- 31. USER_STRATEGIES (legacy table for migration)
-- ========================
CREATE TABLE IF NOT EXISTS user_strategies (
    id              SERIAL PRIMARY KEY,
    user_id         VARCHAR(64) NOT NULL,
    strategy_name   VARCHAR(255),
    description     TEXT,
    conditions      JSONB,
    stock_pool      JSONB,
    position_config JSONB,
    style           VARCHAR(32),
    risk_config     JSONB,
    cos_url         TEXT,
    file_size       INTEGER,
    code_hash       VARCHAR(64),
    qlib_validated  BOOLEAN DEFAULT FALSE,
    validation_result JSONB,
    tags            TEXT[],
    is_public       BOOLEAN DEFAULT FALSE,
    downloads       INTEGER DEFAULT 0,
    created_at      TIMESTAMP DEFAULT NOW(),
    updated_at      TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_us_user_id ON user_strategies (user_id);

-- ========================
-- TRADE ENUMS (needed for orders/trades tables)
-- ========================
DO $$ BEGIN
    -- Create enums if they don't exist
    -- NOTE: values must match backend/services/trade_shared/models/enums.py 的
    -- values_callable 口径（DB 里存的是 Python 枚举的 value，不是成员名）。
    -- tradeaction/positionside 历史上是 names/小写口径，与代码写库值不一致，
    -- 老库由 data/upgrade_v1.1.1.sql 就地转换；新库从这里起就是正确口径。
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'orderside') THEN
        CREATE TYPE orderside AS ENUM ('buy', 'sell');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'tradeaction') THEN
        CREATE TYPE tradeaction AS ENUM ('OPEN', 'CLOSE', 'OPEN_REVERSE', 'CLOSE_REVERSE');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'positionside') THEN
        CREATE TYPE positionside AS ENUM ('LONG', 'SHORT');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'ordertype') THEN
        CREATE TYPE ordertype AS ENUM ('market', 'limit', 'stop', 'stop_limit');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'tradingmode') THEN
        CREATE TYPE tradingmode AS ENUM ('SIMULATION', 'SHADOW', 'REAL');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'orderstatus') THEN
        CREATE TYPE orderstatus AS ENUM ('pending', 'submitted', 'partially_filled', 'filled', 'cancelled', 'rejected', 'expired');
    END IF;
END $$;

-- ========================
-- 32. ORDERS
-- ========================
CREATE TABLE IF NOT EXISTS orders (
    id              SERIAL PRIMARY KEY,
    order_id        UUID NOT NULL UNIQUE,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(32) NOT NULL,
    portfolio_id    INTEGER NOT NULL,
    strategy_id     INTEGER,
    symbol          VARCHAR(20) NOT NULL,
    symbol_name     VARCHAR(50),
    side            orderside NOT NULL,
    trade_action    tradeaction,
    position_side   positionside NOT NULL,
    is_margin_trade BOOLEAN NOT NULL DEFAULT FALSE,
    order_type      ordertype NOT NULL,
    trading_mode    tradingmode NOT NULL,
    status          orderstatus NOT NULL,
    quantity        FLOAT NOT NULL,
    filled_quantity FLOAT NOT NULL DEFAULT 0,
    price           FLOAT,
    stop_price      FLOAT,
    average_price   FLOAT,
    order_value     FLOAT NOT NULL DEFAULT 0,
    filled_value    FLOAT NOT NULL DEFAULT 0,
    commission      FLOAT NOT NULL DEFAULT 0,
    submitted_at    TIMESTAMP,
    filled_at       TIMESTAMP,
    cancelled_at    TIMESTAMP,
    expired_at      TIMESTAMP,
    client_order_id VARCHAR(100),
    exchange_order_id VARCHAR(100),
    -- T-P1-03 Order 契约列（REAL：成交来源 + 订单来源分类）
    price_source    VARCHAR(64),
    source          VARCHAR(32),
    -- P2.7 分账归属：这条真单是哪家模型（LLM 决策腿）下的。成交回报只带来订单、
    -- 不带决策上下文，回写分账账本的 agent 只能从这一列读。非 LLM 腿恒 NULL。
    agent           VARCHAR(64),
    -- P1.6 TCA 基准价：决策时点的参考价（LLM 腿=决策报价，镜像腿=模拟虚拟成交价）。
    -- 老单为空 → 该笔进"不可定价"，倒推假基准比缺数更坏。写入口径见 order_contract。
    ref_price       DOUBLE PRECISION,
    remarks         VARCHAR(500),
    version         INTEGER NOT NULL DEFAULT 1,
    created_at      TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

-- P2.7-⑧：REAL 订单幂等键唯一索引 —— 与 sim_orders 同口径，租户/账户**限定**唯一
-- （原先列上内联 UNIQUE 是**全库唯一**，与派发层按 (租户,用户) 限定的查重口径不一致：
--  跨租户同键 → INSERT 撞全局唯一 → 兜底反查查不到别家的冲突行 → 500，真单发不出去。
--  `lld-*` 的 round 段不含租户，两个租户在同一决策槽必然算出同一个键）。旧库由
--  `order_contract.ensure_real_order_scope_unique_index_async` 启动期自愈（先建后删）。
CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_scope_client_order_id
    ON orders (tenant_id, user_id, client_order_id)
    WHERE client_order_id IS NOT NULL;

-- ========================
-- 33. TRADES
-- ========================
CREATE TABLE IF NOT EXISTS trades (
    id              SERIAL PRIMARY KEY,
    trade_id        UUID NOT NULL UNIQUE,
    order_id        UUID NOT NULL REFERENCES orders (order_id),
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(32) NOT NULL,
    portfolio_id    INTEGER NOT NULL,
    symbol          VARCHAR(20) NOT NULL,
    symbol_name     VARCHAR(50),
    side            orderside NOT NULL,
    trade_action    tradeaction,
    position_side   positionside NOT NULL,
    is_margin_trade BOOLEAN NOT NULL DEFAULT FALSE,
    trading_mode    tradingmode NOT NULL,
    quantity        FLOAT NOT NULL,
    price           FLOAT NOT NULL,
    trade_value     FLOAT NOT NULL,
    commission      FLOAT NOT NULL DEFAULT 0,
    stamp_duty      FLOAT NOT NULL DEFAULT 0,
    transfer_fee    FLOAT NOT NULL DEFAULT 0,
    total_fee       FLOAT NOT NULL DEFAULT 0,
    executed_at     TIMESTAMP NOT NULL,
    exchange_trade_id VARCHAR(100),
    exchange_name   VARCHAR(50),
    remarks         VARCHAR(500),
    created_at      TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

-- P2.7：一笔成交只允许一行——(租户, 用户, 成交号) 部分唯一。
-- 没有它，「commit 成功但进程以为失败」的重投（SELECT-then-INSERT + 原样 requeue）
-- 会落两条成交行，分账账本随之双记（虚拟现金凭空多一笔）。
-- 券商成交号只在一个账户内唯一 → 必须带租户/用户；状态回调无成交号不落行 → 排除 NULL。
CREATE UNIQUE INDEX IF NOT EXISTS uq_trades_scope_exchange_trade_id
    ON trades (tenant_id, user_id, exchange_trade_id)
    WHERE exchange_trade_id IS NOT NULL;

-- ========================
-- 34. PORTFOLIOS
-- ========================
CREATE TABLE IF NOT EXISTS portfolios (
    id                  SERIAL PRIMARY KEY,
    tenant_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id             VARCHAR(32) NOT NULL,
    name                VARCHAR(100) NOT NULL,
    description         TEXT,
    initial_capital     NUMERIC(20, 2) NOT NULL DEFAULT 0,
    current_capital     NUMERIC(20, 2) NOT NULL DEFAULT 0,
    available_cash      NUMERIC(20, 2) NOT NULL DEFAULT 0,
    frozen_cash         NUMERIC(20, 2) NOT NULL DEFAULT 0,
    total_value         NUMERIC(20, 2) NOT NULL DEFAULT 0,
    total_pnl           NUMERIC(20, 2) NOT NULL DEFAULT 0,
    total_return        NUMERIC(10, 4) NOT NULL DEFAULT 0,
    daily_pnl           NUMERIC(20, 2) NOT NULL DEFAULT 0,
    daily_return        NUMERIC(10, 4) NOT NULL DEFAULT 0,
    yesterday_total_value NUMERIC(20, 2) NOT NULL DEFAULT 0,
    max_drawdown        NUMERIC(10, 4) NOT NULL DEFAULT 0,
    sharpe_ratio        NUMERIC(10, 4),
    volatility          NUMERIC(10, 4),
    status              VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
    trading_mode        tradingmode NOT NULL DEFAULT 'SIMULATION',
    broker_type         VARCHAR(32),
    broker_account_id   VARCHAR(64),
    broker_params       JSONB,
    strategy_id         INTEGER,
    real_trading_id     VARCHAR(50),
    run_status          VARCHAR(20) NOT NULL DEFAULT 'STOPPED',
    is_deleted          BOOLEAN NOT NULL DEFAULT FALSE,
    created_at          TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMP NOT NULL DEFAULT NOW(),
    CONSTRAINT check_initial_capital_positive CHECK (initial_capital >= 0),
    CONSTRAINT check_available_cash_positive CHECK (available_cash >= 0)
);

-- ========================
-- 35. POSITIONS
-- ========================
CREATE TABLE IF NOT EXISTS positions (
    id                  SERIAL PRIMARY KEY,
    portfolio_id        INTEGER NOT NULL REFERENCES portfolios (id),
    symbol              VARCHAR(20) NOT NULL,
    symbol_name         VARCHAR(100),
    exchange            VARCHAR(20),
    side                VARCHAR(20) NOT NULL DEFAULT 'LONG',
    quantity            INTEGER NOT NULL DEFAULT 0,
    available_quantity  INTEGER NOT NULL DEFAULT 0,
    frozen_quantity     INTEGER NOT NULL DEFAULT 0,
    avg_cost            NUMERIC(20, 4) NOT NULL DEFAULT 0,
    total_cost          NUMERIC(20, 2) NOT NULL DEFAULT 0,
    current_price       NUMERIC(20, 4) NOT NULL DEFAULT 0,
    market_value        NUMERIC(20, 2) NOT NULL DEFAULT 0,
    unrealized_pnl      NUMERIC(20, 2) NOT NULL DEFAULT 0,
    unrealized_pnl_rate NUMERIC(10, 4) NOT NULL DEFAULT 0,
    realized_pnl        NUMERIC(20, 2) NOT NULL DEFAULT 0,
    weight              NUMERIC(10, 4) NOT NULL DEFAULT 0,
    status              VARCHAR(20) NOT NULL DEFAULT 'OPEN',
    opened_at           TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMP NOT NULL DEFAULT NOW(),
    closed_at           TIMESTAMP,
    CONSTRAINT check_quantity_positive CHECK (quantity >= 0),
    CONSTRAINT check_available_quantity_positive CHECK (available_quantity >= 0)
);

-- ========================
-- 36. POSITION_HISTORY
-- ========================
CREATE TABLE IF NOT EXISTS position_history (
    id              SERIAL PRIMARY KEY,
    position_id     INTEGER NOT NULL REFERENCES positions (id),
    action          VARCHAR(20) NOT NULL,
    quantity_change INTEGER NOT NULL,
    price           NUMERIC(20, 4) NOT NULL,
    amount          NUMERIC(20, 2) NOT NULL,
    quantity_after  INTEGER NOT NULL,
    avg_cost_after  NUMERIC(20, 4) NOT NULL,
    note            TEXT,
    created_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

-- ========================
-- 37. PORTFOLIO_SNAPSHOTS
-- ========================
CREATE TABLE IF NOT EXISTS portfolio_snapshots (
    id              SERIAL PRIMARY KEY,
    portfolio_id    INTEGER NOT NULL REFERENCES portfolios (id),
    snapshot_date   TIMESTAMP NOT NULL,
    total_value     NUMERIC(20, 2) NOT NULL DEFAULT 0,
    available_cash  NUMERIC(20, 2) NOT NULL DEFAULT 0,
    market_value    NUMERIC(20, 2) NOT NULL DEFAULT 0,
    total_pnl       NUMERIC(20, 2) NOT NULL DEFAULT 0,
    total_return    NUMERIC(10, 4) NOT NULL DEFAULT 0,
    daily_pnl       NUMERIC(20, 2) NOT NULL DEFAULT 0,
    daily_return    NUMERIC(10, 4) NOT NULL DEFAULT 0,
    max_drawdown    NUMERIC(10, 4) NOT NULL DEFAULT 0,
    sharpe_ratio    NUMERIC(10, 4),
    volatility      NUMERIC(10, 4),
    position_count  INTEGER NOT NULL DEFAULT 0,
    is_settlement   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

-- ========================
-- 38. RISK_RULES
-- ========================
CREATE TABLE IF NOT EXISTS risk_rules (
    id              SERIAL PRIMARY KEY,
    rule_name       VARCHAR(100) NOT NULL,
    rule_type       VARCHAR(50) NOT NULL,
    description     VARCHAR(500),
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    parameters      JSONB NOT NULL DEFAULT '{}',
    applies_to_all  BOOLEAN NOT NULL DEFAULT TRUE,
    user_ids        JSONB,
    priority        INTEGER NOT NULL DEFAULT 0,
    created_at      TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

-- ========================
-- 38b. RISK_EVENTS
-- ========================
CREATE TABLE IF NOT EXISTS risk_events (
    id              SERIAL PRIMARY KEY,
    rule_id         INTEGER,
    rule_type       VARCHAR(50) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         INTEGER NOT NULL,
    trade_date      DATE NOT NULL,
    symbol          VARCHAR(32) NOT NULL DEFAULT '*',
    action          VARCHAR(32) NOT NULL,
    status          VARCHAR(32) NOT NULL,
    trigger_price   DOUBLE PRECISION,
    cost_price      DOUBLE PRECISION,
    pnl_pct         DOUBLE PRECISION,
    quantity        DOUBLE PRECISION,
    order_ids       JSONB,
    message         VARCHAR(500),
    created_at      TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_risk_events_user_date
    ON risk_events (tenant_id, user_id, trade_date);
CREATE INDEX IF NOT EXISTS idx_risk_events_rule_date
    ON risk_events (rule_id, trade_date);
CREATE INDEX IF NOT EXISTS idx_risk_events_status
    ON risk_events (status);

-- ========================
-- 39. REAL_ACCOUNT_SNAPSHOTS
-- ========================
CREATE TABLE IF NOT EXISTS real_account_snapshots (
    id              SERIAL PRIMARY KEY,
    tenant_id       VARCHAR(50) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(50) NOT NULL,
    account_id      VARCHAR(64) NOT NULL,
    snapshot_at     TIMESTAMP NOT NULL,
    snapshot_date   DATE NOT NULL,
    snapshot_month  VARCHAR(7) NOT NULL,
    total_asset     FLOAT NOT NULL DEFAULT 0,
    cash            FLOAT NOT NULL DEFAULT 0,
    market_value    FLOAT NOT NULL DEFAULT 0,
    today_pnl_raw   FLOAT NOT NULL DEFAULT 0,
    total_pnl_raw   FLOAT NOT NULL DEFAULT 0,
    floating_pnl_raw FLOAT NOT NULL DEFAULT 0,
    source          VARCHAR(32) NOT NULL DEFAULT 'qmt',
    payload_json    JSONB NOT NULL DEFAULT '{}'
);

-- 账户快照统一展示视图：最新快照 + 日/月/累计基线
--   initial_equity    = 该账户首条快照（累计基线）
--   day_open_equity   = 上一交易日最后一条快照（无则退回当日首条）
--   month_open_equity = 当月首条快照
CREATE OR REPLACE VIEW real_account_snapshot_overview_v AS
 SELECT s.id,
    s.tenant_id,
    s.user_id,
    s.account_id,
    s.snapshot_at,
    s.snapshot_date,
    s.snapshot_month,
    s.total_asset,
    s.cash,
    s.market_value,
    s.today_pnl_raw,
    s.total_pnl_raw,
    s.floating_pnl_raw,
    s.source,
    s.payload_json,
    COALESCE(( SELECT ras.total_asset
           FROM real_account_snapshots ras
          WHERE ((ras.tenant_id)::text = (s.tenant_id)::text AND (ras.user_id)::text = (s.user_id)::text AND (ras.account_id)::text = (s.account_id)::text)
          ORDER BY ras.snapshot_at
         LIMIT 1), s.total_asset) AS initial_equity,
    COALESCE(
        ( SELECT ras.total_asset
           FROM real_account_snapshots ras
          WHERE ((ras.tenant_id)::text = (s.tenant_id)::text AND (ras.user_id)::text = (s.user_id)::text AND (ras.account_id)::text = (s.account_id)::text AND ras.snapshot_date < s.snapshot_date)
          ORDER BY ras.snapshot_at DESC
         LIMIT 1),
        ( SELECT ras.total_asset
           FROM real_account_snapshots ras
          WHERE ((ras.tenant_id)::text = (s.tenant_id)::text AND (ras.user_id)::text = (s.user_id)::text AND (ras.account_id)::text = (s.account_id)::text AND ras.snapshot_date = s.snapshot_date)
          ORDER BY ras.snapshot_at
         LIMIT 1),
        s.total_asset) AS day_open_equity,
    COALESCE(( SELECT ras.total_asset
           FROM real_account_snapshots ras
          WHERE ((ras.tenant_id)::text = (s.tenant_id)::text AND (ras.user_id)::text = (s.user_id)::text AND (ras.account_id)::text = (s.account_id)::text AND (ras.snapshot_month)::text = (s.snapshot_month)::text)
          ORDER BY ras.snapshot_at
         LIMIT 1), s.total_asset) AS month_open_equity
   FROM real_account_snapshots s;

-- ========================
-- 40. REAL_TRADING_PREFLIGHT_SNAPSHOTS
-- ========================
CREATE TABLE IF NOT EXISTS real_trading_preflight_snapshots (
    id                  SERIAL PRIMARY KEY,
    tenant_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id             VARCHAR(64) NOT NULL,
    trading_mode        VARCHAR(16) NOT NULL,
    snapshot_date       DATE NOT NULL,
    ready               BOOLEAN NOT NULL DEFAULT FALSE,
    total_checks        INTEGER NOT NULL DEFAULT 0,
    passed_checks       INTEGER NOT NULL DEFAULT 0,
    required_failed_count INTEGER NOT NULL DEFAULT 0,
    run_count           INTEGER NOT NULL DEFAULT 0,
    failed_required_keys JSONB NOT NULL DEFAULT '[]',
    checks              JSONB NOT NULL DEFAULT '[]',
    source              VARCHAR(32) NOT NULL DEFAULT 'preflight',
    last_checked_at     TIMESTAMP NOT NULL DEFAULT NOW(),
    created_at          TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMP NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, user_id, trading_mode, snapshot_date)
);

-- ========================
-- 41. REAL_ACCOUNT_LEDGER_DAILY_SNAPSHOTS
-- ========================
CREATE TABLE IF NOT EXISTS real_account_ledger_daily_snapshots (
    id              SERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL,
    account_id      VARCHAR(64) NOT NULL,
    snapshot_date   DATE NOT NULL,
    last_snapshot_at TIMESTAMP NOT NULL DEFAULT NOW(),
    initial_equity  FLOAT NOT NULL DEFAULT 0,
    day_open_equity FLOAT NOT NULL DEFAULT 0,
    month_open_equity FLOAT NOT NULL DEFAULT 0,
    total_asset     FLOAT NOT NULL DEFAULT 0,
    cash            FLOAT NOT NULL DEFAULT 0,
    market_value    FLOAT NOT NULL DEFAULT 0,
    today_pnl_raw   FLOAT NOT NULL DEFAULT 0,
    monthly_pnl_raw FLOAT NOT NULL DEFAULT 0,
    total_pnl_raw   FLOAT NOT NULL DEFAULT 0,
    floating_pnl_raw FLOAT NOT NULL DEFAULT 0,
    daily_return_pct FLOAT NOT NULL DEFAULT 0,
    total_return_pct FLOAT NOT NULL DEFAULT 0,
    position_count  INTEGER NOT NULL DEFAULT 0,
    source          VARCHAR(32) NOT NULL DEFAULT 'qmt',
    payload_json    JSONB NOT NULL DEFAULT '{}',
    UNIQUE (tenant_id, user_id, account_id, snapshot_date)
);

-- ========================
-- 42. SIM_ORDERS
-- ========================
CREATE TABLE IF NOT EXISTS sim_orders (
    id              SERIAL PRIMARY KEY,
    order_id        UUID NOT NULL UNIQUE,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         INTEGER NOT NULL,
    portfolio_id    INTEGER NOT NULL,
    strategy_id     INTEGER,
    symbol          VARCHAR(20) NOT NULL,
    side            orderside NOT NULL,
    order_type      ordertype NOT NULL,
    trading_mode    tradingmode NOT NULL DEFAULT 'SIMULATION',
    status          orderstatus NOT NULL,
    quantity        FLOAT NOT NULL,
    filled_quantity FLOAT NOT NULL DEFAULT 0,
    price           FLOAT,
    average_price   FLOAT,
    order_value     FLOAT NOT NULL DEFAULT 0,
    filled_value    FLOAT NOT NULL DEFAULT 0,
    commission      FLOAT NOT NULL DEFAULT 0,
    submitted_at    TIMESTAMPTZ,
    filled_at       TIMESTAMPTZ,
    cancelled_at    TIMESTAMPTZ,
    execution_model VARCHAR(32) NOT NULL DEFAULT 'next_bar_open',
    price_source    VARCHAR(64),
    -- T-P1-03 Order 契约列（client_order_id 落台账；source=rebalance/manual/...）
    client_order_id VARCHAR(100),
    source          VARCHAR(32),
    -- P2.7 分账归属（agent = 哪家模型）：模拟台账是**意图的源头**，真单镜像从这列抄。
    -- 非 LLM 腿（人点/风控/托管）恒 NULL。
    agent           VARCHAR(64),
    -- 融券/空头语义（2026-12-03）：执行引擎透传给保证金分支
    trade_action    VARCHAR(32),
    position_side   VARCHAR(16),
    is_margin_trade BOOLEAN NOT NULL DEFAULT FALSE,
    remarks         VARCHAR(500),
    version         INTEGER NOT NULL DEFAULT 1,
    total_fee       FLOAT NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- T-P2-08：幂等键唯一索引（部分索引；cid 为空的风控直插单不覆盖）
CREATE UNIQUE INDEX IF NOT EXISTS uq_sim_orders_scope_client_order_id
    ON sim_orders (tenant_id, user_id, client_order_id)
    WHERE client_order_id IS NOT NULL;

-- ========================
-- 43. SIM_TRADES
-- ========================
CREATE TABLE IF NOT EXISTS sim_trades (
    id              SERIAL PRIMARY KEY,
    trade_id        UUID NOT NULL UNIQUE,
    order_id        UUID NOT NULL REFERENCES sim_orders (order_id),
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         INTEGER NOT NULL,
    portfolio_id    INTEGER NOT NULL,
    symbol          VARCHAR(20) NOT NULL,
    side            orderside NOT NULL,
    trading_mode    tradingmode NOT NULL DEFAULT 'SIMULATION',
    quantity        FLOAT NOT NULL,
    price           FLOAT NOT NULL,
    trade_value     FLOAT NOT NULL DEFAULT 0,
    commission      FLOAT NOT NULL DEFAULT 0,
    stamp_duty      FLOAT NOT NULL DEFAULT 0,
    transfer_fee    FLOAT NOT NULL DEFAULT 0,
    total_fee       FLOAT NOT NULL DEFAULT 0,
    executed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    price_source    VARCHAR(64),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ========================
-- 44. SIMULATION_FUND_SNAPSHOTS
-- ========================
CREATE TABLE IF NOT EXISTS simulation_fund_snapshots (
    id              SERIAL PRIMARY KEY,
    tenant_id       VARCHAR(50) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(50) NOT NULL,
    snapshot_date   DATE NOT NULL,
    market          VARCHAR(16) NOT NULL DEFAULT 'ALL',
    total_asset     FLOAT NOT NULL DEFAULT 0,
    available_balance FLOAT NOT NULL DEFAULT 0,
    frozen_balance  FLOAT NOT NULL DEFAULT 0,
    market_value    FLOAT NOT NULL DEFAULT 0,
    initial_capital FLOAT NOT NULL DEFAULT 0,
    total_pnl       FLOAT NOT NULL DEFAULT 0,
    today_pnl       FLOAT NOT NULL DEFAULT 0,
    source          VARCHAR(64) NOT NULL DEFAULT 'sim',
    updated_at      TIMESTAMP NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, user_id, snapshot_date, market)
);

-- ========================
-- 45. KLINES
-- ========================
CREATE TABLE IF NOT EXISTS klines (
    id              SERIAL PRIMARY KEY,
    symbol          VARCHAR(20) NOT NULL,
    interval        VARCHAR(10) NOT NULL,
    timestamp       TIMESTAMP NOT NULL,
    open_price      FLOAT NOT NULL,
    high_price      FLOAT NOT NULL,
    low_price       FLOAT NOT NULL,
    close_price     FLOAT NOT NULL,
    volume          INTEGER NOT NULL,
    amount          FLOAT,
    change          FLOAT,
    change_percent  FLOAT,
    turnover_rate   FLOAT,
    data_source     VARCHAR(20),
    created_at      TIMESTAMP DEFAULT NOW(),
    UNIQUE (symbol, interval, timestamp)
);

-- ========================
-- 46. QUOTES
-- ========================
CREATE TABLE IF NOT EXISTS quotes (
    id              SERIAL PRIMARY KEY,
    symbol          VARCHAR(20) NOT NULL,
    timestamp       TIMESTAMPTZ NOT NULL,
    open_price      FLOAT,
    high_price      FLOAT,
    low_price       FLOAT,
    close_price     FLOAT,
    current_price   FLOAT NOT NULL,
    volume          INTEGER,
    amount          FLOAT,
    pre_close       FLOAT,
    change          FLOAT,
    change_percent  FLOAT,
    bid1_price      FLOAT,
    bid1_volume     INTEGER,
    bid2_price      FLOAT,
    bid2_volume     INTEGER,
    bid3_price      FLOAT,
    bid3_volume     INTEGER,
    bid4_price      FLOAT,
    bid4_volume     INTEGER,
    bid5_price      FLOAT,
    bid5_volume     INTEGER,
    ask1_price      FLOAT,
    ask1_volume     INTEGER,
    ask2_price      FLOAT,
    ask2_volume     INTEGER,
    ask3_price      FLOAT,
    ask3_volume     INTEGER,
    ask4_price      FLOAT,
    ask4_volume     INTEGER,
    ask5_price      FLOAT,
    ask5_volume     INTEGER,
    data_source     VARCHAR(20),
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- ========================
-- 47. QUOTE_DAILY_SUMMARIES
-- NOTE: 列定义与 backend/services/stream/main.py 的归档 SQL 保持一致
-- ========================
CREATE TABLE IF NOT EXISTS quote_daily_summaries (
    id              SERIAL PRIMARY KEY,
    trade_date      DATE NOT NULL,
    symbol          VARCHAR(20) NOT NULL,
    data_source     VARCHAR(20),
    open_price      FLOAT,
    high_price      FLOAT,
    low_price       FLOAT,
    close_price     FLOAT,
    avg_price       FLOAT,
    volume_sum      BIGINT,
    amount_sum      FLOAT,
    quote_count     INTEGER DEFAULT 0,
    first_quote_at  TIMESTAMPTZ,
    last_quote_at   TIMESTAMPTZ,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (trade_date, symbol, data_source)
);

-- ========================
-- 48. COMMUNITY_POSTS
-- ========================
CREATE TABLE IF NOT EXISTS community_posts (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    author_id       VARCHAR(64) NOT NULL,
    title           VARCHAR(256) NOT NULL,
    content         TEXT NOT NULL,
    category        VARCHAR(64),
    tags            JSONB DEFAULT '[]',
    media           JSONB DEFAULT '[]',
    excerpt         TEXT,
    views           INTEGER DEFAULT 0,
    likes           INTEGER DEFAULT 0,
    comments        INTEGER DEFAULT 0,
    collections     INTEGER DEFAULT 0,
    pinned          BOOLEAN DEFAULT FALSE,
    featured        BOOLEAN DEFAULT FALSE,
    created_at      TIMESTAMP DEFAULT NOW(),
    updated_at      TIMESTAMP DEFAULT NOW(),
    last_comment_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_cp_tenant_id ON community_posts (tenant_id);
CREATE INDEX IF NOT EXISTS idx_cp_author_id ON community_posts (author_id);
CREATE INDEX IF NOT EXISTS idx_cp_category ON community_posts (tenant_id, category);

-- ========================
-- 49. COMMUNITY_COMMENTS
-- ========================
CREATE TABLE IF NOT EXISTS community_comments (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    post_id         BIGINT NOT NULL REFERENCES community_posts (id),
    author_id       VARCHAR(64) NOT NULL,
    content         TEXT NOT NULL,
    parent_id       BIGINT,
    reply_to_id     BIGINT,
    likes           INTEGER DEFAULT 0,
    created_at      TIMESTAMP DEFAULT NOW(),
    updated_at      TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_cc_post_id ON community_comments (post_id);
CREATE INDEX IF NOT EXISTS idx_cc_author_id ON community_comments (author_id);

-- ========================
-- 50. COMMUNITY_INTERACTIONS
-- ========================
CREATE TABLE IF NOT EXISTS community_interactions (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL,
    post_id         BIGINT,
    comment_id      BIGINT,
    type            VARCHAR(32) NOT NULL,
    created_at      TIMESTAMP DEFAULT NOW(),
    UNIQUE (tenant_id, user_id, post_id, comment_id, type)
);

-- ========================
-- 51. COMMUNITY_AUTHOR_FOLLOWS
-- ========================
CREATE TABLE IF NOT EXISTS community_author_follows (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    follower_user_id VARCHAR(64) NOT NULL,
    author_user_id  VARCHAR(64) NOT NULL,
    created_at      TIMESTAMP DEFAULT NOW(),
    UNIQUE (tenant_id, follower_user_id, author_user_id)
);

-- ========================
-- 52. COMMUNITY_AUDIT_LOGS
-- ========================
CREATE TABLE IF NOT EXISTS community_audit_logs (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL,
    action          VARCHAR(64) NOT NULL,
    entity_type     VARCHAR(64) NOT NULL,
    entity_id       VARCHAR(64),
    ip              VARCHAR(64),
    user_agent      VARCHAR(256),
    meta            JSONB,
    created_at      TIMESTAMP DEFAULT NOW()
);

-- ========================
-- 53. ADMIN_MODELS
-- ========================
CREATE TABLE IF NOT EXISTS admin_models (
    id              SERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL,
    name            VARCHAR(128) NOT NULL,
    description     TEXT,
    source_type     VARCHAR(32) NOT NULL,
    start_date      TIMESTAMP,
    end_date        TIMESTAMP,
    config          JSONB,
    is_active       BOOLEAN DEFAULT TRUE,
    created_at      TIMESTAMP DEFAULT NOW(),
    updated_at      TIMESTAMP DEFAULT NOW()
);

-- ========================
-- 54. ADMIN_DATA_FILES
-- ========================
CREATE TABLE IF NOT EXISTS admin_data_files (
    id              SERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    data_source_id  INTEGER REFERENCES admin_models (id) ON DELETE CASCADE,
    filename        VARCHAR(255) NOT NULL,
    file_size       INTEGER,
    status          VARCHAR(32),
    meta            JSONB,
    created_at      TIMESTAMP DEFAULT NOW()
);

-- ========================
-- 55. ADMIN_TRAINING_JOBS
-- ========================
CREATE TABLE IF NOT EXISTS admin_training_jobs (
    id              VARCHAR(64) PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL,
    status          VARCHAR(32),
    instance_id     VARCHAR(64),
    request_payload JSONB,
    logs            TEXT,
    result          JSONB,
    progress        INTEGER DEFAULT 0,
    created_at      TIMESTAMP DEFAULT NOW(),
    updated_at      TIMESTAMP DEFAULT NOW()
);

-- ========================
-- 55b. TRAINING STRICT REPORTS（WP2 严格评估）
-- ========================
CREATE TABLE IF NOT EXISTS qm_training_strict_reports (
    run_id          TEXT PRIMARY KEY,
    model_id        TEXT,
    market          TEXT NOT NULL DEFAULT 'CN',
    horizon_days    INTEGER NOT NULL DEFAULT 10,
    entry_price     TEXT NOT NULL DEFAULT 'open',
    status          TEXT NOT NULL DEFAULT 'ready',
    report          JSONB NOT NULL,
    error           TEXT NOT NULL DEFAULT '',
    generated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ========================
-- 55c. TRAINING AUDIT REPORTS（WP7 数据审计）
-- ========================
CREATE TABLE IF NOT EXISTS qm_training_audit_reports (
    run_id          TEXT PRIMARY KEY,
    model_id        TEXT,
    status          TEXT NOT NULL DEFAULT 'ready',
    blocked         BOOLEAN NOT NULL DEFAULT FALSE,
    report          JSONB NOT NULL,
    error           TEXT NOT NULL DEFAULT '',
    generated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ========================
-- 56. LOGIN_DEVICES
-- ========================
CREATE TABLE IF NOT EXISTS login_devices (
    id              SERIAL PRIMARY KEY,
    user_id         VARCHAR(64) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    device_id       VARCHAR(128) NOT NULL,
    device_name     VARCHAR(128),
    device_type     VARCHAR(32),
    os              VARCHAR(64),
    browser         VARCHAR(64),
    ip_address      VARCHAR(64),
    location        VARCHAR(128),
    is_trusted      BOOLEAN DEFAULT FALSE,
    is_active       BOOLEAN DEFAULT TRUE,
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at    TIMESTAMPTZ,
    last_location_change TIMESTAMPTZ
);

-- ========================
-- REPLAY (时光回放：模拟盘历史单步推演)
-- 与 sim_orders/sim_trades 刻意分表：会话生命周期独立，
-- 且 trade_date 记录的是「模拟交易日」而非墙钟时间。
-- ========================
CREATE TABLE IF NOT EXISTS replay_sessions (
    session_id      UUID PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         INTEGER NOT NULL,
    name            VARCHAR(128) NOT NULL DEFAULT '',
    model_id        VARCHAR(128),
    strategy_params JSONB NOT NULL DEFAULT '{}'::jsonb,
    initial_cash    FLOAT NOT NULL,
    start_date      DATE NOT NULL,
    end_date        DATE NOT NULL,
    cursor_date     DATE,
    next_date       DATE,
    sessions_total  INTEGER NOT NULL DEFAULT 0,
    sessions_done   INTEGER NOT NULL DEFAULT 0,
    status          VARCHAR(20) NOT NULL DEFAULT 'creating',
    signal_progress JSONB NOT NULL DEFAULT '{}'::jsonb,
    auto_trade      BOOLEAN NOT NULL DEFAULT TRUE,
    stop_loss_pct   FLOAT,
    pending_orders  JSONB,
    error_message   TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_replay_session_scope_status
    ON replay_sessions (tenant_id, user_id, status);

CREATE TABLE IF NOT EXISTS replay_orders (
    id              SERIAL PRIMARY KEY,
    order_id        UUID NOT NULL UNIQUE,
    session_id      UUID NOT NULL REFERENCES replay_sessions(session_id) ON DELETE CASCADE,
    trade_date      DATE NOT NULL,
    symbol          VARCHAR(20) NOT NULL,
    side            VARCHAR(10) NOT NULL,
    order_type      VARCHAR(10) NOT NULL DEFAULT 'market',
    status          VARCHAR(20) NOT NULL DEFAULT 'pending',
    origin          VARCHAR(20) NOT NULL DEFAULT 'signal',
    quantity        FLOAT NOT NULL,
    filled_quantity FLOAT NOT NULL DEFAULT 0,
    price           FLOAT,
    average_price   FLOAT,
    filled_value    FLOAT NOT NULL DEFAULT 0,
    total_fee       FLOAT NOT NULL DEFAULT 0,
    reject_reason   VARCHAR(200),
    price_source    VARCHAR(64),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_replay_order_session_date
    ON replay_orders (session_id, trade_date);

CREATE TABLE IF NOT EXISTS replay_trades (
    id              SERIAL PRIMARY KEY,
    trade_id        UUID NOT NULL UNIQUE,
    session_id      UUID NOT NULL REFERENCES replay_sessions(session_id) ON DELETE CASCADE,
    order_id        UUID NOT NULL REFERENCES replay_orders(order_id) ON DELETE CASCADE,
    trade_date      DATE NOT NULL,
    symbol          VARCHAR(20) NOT NULL,
    side            VARCHAR(10) NOT NULL,
    origin          VARCHAR(20) NOT NULL DEFAULT 'signal',
    quantity        FLOAT NOT NULL,
    price           FLOAT NOT NULL,
    trade_value     FLOAT NOT NULL,
    commission      FLOAT NOT NULL DEFAULT 0,
    stamp_duty      FLOAT NOT NULL DEFAULT 0,
    transfer_fee    FLOAT NOT NULL DEFAULT 0,
    total_fee       FLOAT NOT NULL DEFAULT 0,
    price_source    VARCHAR(64),
    avg_cost_before FLOAT,
    realized_pnl    FLOAT,
    holding_days    INTEGER,
    executed_at     TIMESTAMP NOT NULL DEFAULT NOW(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_replay_trade_session_date
    ON replay_trades (session_id, trade_date);

CREATE TABLE IF NOT EXISTS replay_equity_snapshots (
    id              SERIAL PRIMARY KEY,
    session_id      UUID NOT NULL REFERENCES replay_sessions(session_id) ON DELETE CASCADE,
    trade_date      DATE NOT NULL,
    cash            FLOAT NOT NULL DEFAULT 0,
    market_value    FLOAT NOT NULL DEFAULT 0,
    total_asset     FLOAT NOT NULL DEFAULT 0,
    day_pnl         FLOAT NOT NULL DEFAULT 0,
    cum_pnl         FLOAT NOT NULL DEFAULT 0,
    realized_pnl_cum FLOAT NOT NULL DEFAULT 0,
    unrealized_pnl  FLOAT NOT NULL DEFAULT 0,
    position_count  INTEGER NOT NULL DEFAULT 0,
    positions       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_replay_equity_session_date UNIQUE (session_id, trade_date)
);

CREATE TABLE IF NOT EXISTS replay_signals (
    id              SERIAL PRIMARY KEY,
    session_id      UUID NOT NULL REFERENCES replay_sessions(session_id) ON DELETE CASCADE,
    trade_date      DATE NOT NULL,
    symbol          VARCHAR(20) NOT NULL,
    score           FLOAT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_replay_signal_session_date_symbol UNIQUE (session_id, trade_date, symbol)
);

CREATE INDEX IF NOT EXISTS idx_replay_signal_session_date
    ON replay_signals (session_id, trade_date);

-- ========================
-- 59. USER APP 扩展表（认证/RBAC/订阅/通知/KYC）
-- NOTE: 列定义与 backend/services/api/user_app/models/ 下的模型一致
-- ========================

-- 59.1 ROLES
CREATE TABLE IF NOT EXISTS roles (
    id              SERIAL PRIMARY KEY,
    name            VARCHAR(64) NOT NULL UNIQUE,
    code            VARCHAR(64) NOT NULL UNIQUE,
    description     TEXT,
    is_active       BOOLEAN DEFAULT TRUE,
    is_system       BOOLEAN DEFAULT FALSE,
    priority        INTEGER DEFAULT 0,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_roles_code ON roles (code);

-- 59.2 PERMISSIONS
CREATE TABLE IF NOT EXISTS permissions (
    id              SERIAL PRIMARY KEY,
    name            VARCHAR(128) NOT NULL UNIQUE,
    code            VARCHAR(128) NOT NULL UNIQUE,
    resource        VARCHAR(64) NOT NULL,
    action          VARCHAR(32) NOT NULL,
    description     TEXT,
    is_active       BOOLEAN DEFAULT TRUE,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_permissions_code ON permissions (code);
CREATE INDEX IF NOT EXISTS idx_permissions_resource ON permissions (resource);

-- 59.3 USER_ROLES（用户-角色关联）
CREATE TABLE IF NOT EXISTS user_roles (
    user_id         VARCHAR(64) NOT NULL REFERENCES users(user_id),
    role_id         INTEGER NOT NULL REFERENCES roles(id),
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (user_id, role_id)
);

-- 59.4 ROLE_PERMISSIONS（角色-权限关联）
CREATE TABLE IF NOT EXISTS role_permissions (
    role_id         INTEGER NOT NULL REFERENCES roles(id),
    permission_id   INTEGER NOT NULL REFERENCES permissions(id),
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (role_id, permission_id)
);

-- 59.5 API_KEYS
CREATE TABLE IF NOT EXISTS api_keys (
    id              SERIAL PRIMARY KEY,
    user_id         VARCHAR(64) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL,
    access_key      VARCHAR(64) NOT NULL UNIQUE,
    secret_hash     VARCHAR(255) NOT NULL,
    name            VARCHAR(100),
    permissions     JSONB DEFAULT '[]'::jsonb,
    is_active       BOOLEAN DEFAULT TRUE,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    expires_at      TIMESTAMPTZ,
    last_used_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_api_keys_user_id ON api_keys (user_id);
CREATE INDEX IF NOT EXISTS idx_api_keys_tenant_id ON api_keys (tenant_id);
CREATE INDEX IF NOT EXISTS idx_api_keys_access_key ON api_keys (access_key);

-- 59.6 IDENTITY_VERIFICATIONS（实名认证）
CREATE TABLE IF NOT EXISTS identity_verifications (
    id                  SERIAL PRIMARY KEY,
    user_id             VARCHAR(64) NOT NULL REFERENCES users(user_id),
    tenant_id           VARCHAR(64) NOT NULL,
    real_name           VARCHAR(128) NOT NULL,
    id_number           VARCHAR(128) NOT NULL,
    document_type       VARCHAR(32) DEFAULT 'id_card',
    front_image_url     VARCHAR(512),
    back_image_url      VARCHAR(512),
    handheld_image_url  VARCHAR(512),
    status              VARCHAR(32) DEFAULT 'pending',
    rejection_reason    TEXT,
    submitted_at        TIMESTAMPTZ DEFAULT NOW(),
    verified_at         TIMESTAMPTZ,
    verified_by         VARCHAR(64)
);
CREATE INDEX IF NOT EXISTS idx_identity_verifications_user_id ON identity_verifications (user_id);
CREATE INDEX IF NOT EXISTS idx_identity_verifications_tenant_id ON identity_verifications (tenant_id);
CREATE INDEX IF NOT EXISTS idx_identity_verifications_id_number ON identity_verifications (id_number);
CREATE INDEX IF NOT EXISTS idx_identity_verifications_status ON identity_verifications (status);

-- 59.7 NOTIFICATIONS
CREATE TABLE IF NOT EXISTS notifications (
    id                  SERIAL PRIMARY KEY,
    user_id             VARCHAR(64) NOT NULL REFERENCES users(user_id),
    tenant_id           VARCHAR(64) NOT NULL,
    title               VARCHAR(128) NOT NULL,
    content             TEXT NOT NULL,
    notification_type   VARCHAR(32) DEFAULT 'system',
    level               VARCHAR(16) DEFAULT 'info',
    action_url          VARCHAR(512),
    is_read             BOOLEAN DEFAULT FALSE,
    read_at             TIMESTAMPTZ,
    created_at          TIMESTAMPTZ DEFAULT NOW(),
    expires_at          TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_notifications_user_id ON notifications (user_id);
CREATE INDEX IF NOT EXISTS idx_notifications_tenant_id ON notifications (tenant_id);
CREATE INDEX IF NOT EXISTS idx_notifications_type ON notifications (notification_type);
CREATE INDEX IF NOT EXISTS idx_notifications_is_read ON notifications (is_read);
CREATE INDEX IF NOT EXISTS idx_notifications_created_at ON notifications (created_at);

-- 59.8 PAYMENT_TRANSACTIONS
CREATE TABLE IF NOT EXISTS payment_transactions (
    id              SERIAL PRIMARY KEY,
    user_id         VARCHAR(64) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL,
    amount          FLOAT NOT NULL,
    currency        VARCHAR(16) NOT NULL DEFAULT 'CNY',
    status          VARCHAR(32) NOT NULL DEFAULT 'pending',
    provider        VARCHAR(32) NOT NULL DEFAULT 'alipay',
    transaction_id  VARCHAR(128) NOT NULL UNIQUE,
    description     TEXT,
    metadata_info   JSONB,
    created_at      TIMESTAMP DEFAULT NOW(),
    completed_at    TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_payment_transactions_user_id ON payment_transactions (user_id);
CREATE INDEX IF NOT EXISTS idx_payment_transactions_tenant_id ON payment_transactions (tenant_id);
CREATE INDEX IF NOT EXISTS idx_payment_transactions_tx_id ON payment_transactions (transaction_id);

-- 59.9 USER_AUDIT_LOGS
CREATE TABLE IF NOT EXISTS user_audit_logs (
    id              SERIAL PRIMARY KEY,
    user_id         VARCHAR(64) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL,
    action          VARCHAR(64) NOT NULL,
    resource        VARCHAR(128),
    resource_id     VARCHAR(128),
    description     TEXT,
    request_data    TEXT,
    response_data   TEXT,
    ip_address      VARCHAR(64),
    user_agent      TEXT,
    request_method  VARCHAR(16),
    request_path    VARCHAR(255),
    status_code     INTEGER,
    success         BOOLEAN DEFAULT TRUE,
    error_message   TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    duration_ms     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_user_audit_logs_user_id ON user_audit_logs (user_id);
CREATE INDEX IF NOT EXISTS idx_user_audit_logs_tenant_id ON user_audit_logs (tenant_id);
CREATE INDEX IF NOT EXISTS idx_user_audit_logs_action ON user_audit_logs (action);
CREATE INDEX IF NOT EXISTS idx_user_audit_logs_created_at ON user_audit_logs (created_at);

-- 59.10 EMAIL_VERIFICATIONS
CREATE TABLE IF NOT EXISTS email_verifications (
    id                  SERIAL PRIMARY KEY,
    user_id             VARCHAR(64) NOT NULL,
    tenant_id           VARCHAR(64) NOT NULL,
    email               VARCHAR(255) NOT NULL,
    verification_code   VARCHAR(128) NOT NULL UNIQUE,
    code_type           VARCHAR(32) NOT NULL,
    is_used             BOOLEAN DEFAULT FALSE,
    is_expired          BOOLEAN DEFAULT FALSE,
    created_at          TIMESTAMPTZ DEFAULT NOW(),
    expires_at          TIMESTAMPTZ NOT NULL,
    used_at             TIMESTAMPTZ,
    attempts            INTEGER DEFAULT 0,
    ip_address          VARCHAR(64)
);
CREATE INDEX IF NOT EXISTS idx_email_verifications_user_id ON email_verifications (user_id);
CREATE INDEX IF NOT EXISTS idx_email_verifications_tenant_id ON email_verifications (tenant_id);
CREATE INDEX IF NOT EXISTS idx_email_verifications_email ON email_verifications (email);
CREATE INDEX IF NOT EXISTS idx_email_verifications_code ON email_verifications (verification_code);
CREATE INDEX IF NOT EXISTS idx_email_verifications_is_used ON email_verifications (is_used);
CREATE INDEX IF NOT EXISTS idx_email_verifications_expires_at ON email_verifications (expires_at);

-- 59.11 PASSWORD_RESET_TOKENS
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id              SERIAL PRIMARY KEY,
    user_id         VARCHAR(64) NOT NULL REFERENCES users(user_id),
    tenant_id       VARCHAR(64) NOT NULL,
    email           VARCHAR(255) NOT NULL,
    token           VARCHAR(128) NOT NULL UNIQUE,
    is_used         BOOLEAN DEFAULT FALSE,
    is_expired      BOOLEAN DEFAULT FALSE,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    expires_at      TIMESTAMPTZ NOT NULL,
    used_at         TIMESTAMPTZ,
    ip_address      VARCHAR(64),
    attempts        INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_user_id ON password_reset_tokens (user_id);
CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_tenant_id ON password_reset_tokens (tenant_id);
CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_email ON password_reset_tokens (email);
CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_token ON password_reset_tokens (token);
CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_is_used ON password_reset_tokens (is_used);
CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_expires_at ON password_reset_tokens (expires_at);

-- 59.12 SUBSCRIPTION_PLANS
CREATE TABLE IF NOT EXISTS subscription_plans (
    id              SERIAL PRIMARY KEY,
    name            VARCHAR(100) NOT NULL,
    code            VARCHAR(50) NOT NULL UNIQUE,
    description     VARCHAR(255),
    price           NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    currency        VARCHAR(3) DEFAULT 'CNY',
    "interval"      VARCHAR(20) DEFAULT 'month',
    features        JSONB DEFAULT '[]'::jsonb,
    is_active       BOOLEAN DEFAULT TRUE,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_subscription_plans_code ON subscription_plans (code);

-- 59.13 USER_SUBSCRIPTIONS
CREATE TABLE IF NOT EXISTS user_subscriptions (
    id              SERIAL PRIMARY KEY,
    user_id         VARCHAR(64) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL,
    plan_id         INTEGER NOT NULL REFERENCES subscription_plans(id),
    status          VARCHAR(20) DEFAULT 'active',
    start_date      TIMESTAMPTZ NOT NULL,
    end_date        TIMESTAMPTZ NOT NULL,
    auto_renew      BOOLEAN DEFAULT TRUE,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_user_subscriptions_user_id ON user_subscriptions (user_id);
CREATE INDEX IF NOT EXISTS idx_user_subscriptions_tenant_id ON user_subscriptions (tenant_id);

-- 59.14 USER_PROFILES
CREATE TABLE IF NOT EXISTS user_profiles (
    id                      SERIAL PRIMARY KEY,
    user_id                 VARCHAR(64) NOT NULL UNIQUE,
    tenant_id               VARCHAR(64) NOT NULL,
    display_name            VARCHAR(128),
    avatar_url              VARCHAR(512),
    bio                     TEXT,
    location                VARCHAR(128),
    website                 VARCHAR(255),
    phone                   VARCHAR(32),
    trading_experience      VARCHAR(32) DEFAULT 'intermediate',
    risk_tolerance          VARCHAR(32) DEFAULT 'medium',
    investment_goal         VARCHAR(128),
    github_url              VARCHAR(255),
    twitter_handle          VARCHAR(128),
    linkedin_url            VARCHAR(255),
    preferences             JSONB DEFAULT '{}'::jsonb,
    notification_settings   JSONB DEFAULT '{}'::jsonb,
    api_key                 TEXT,
    created_at              TIMESTAMPTZ DEFAULT NOW(),
    updated_at              TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_user_profiles_user_id ON user_profiles (user_id);
CREATE INDEX IF NOT EXISTS idx_user_profiles_tenant_id ON user_profiles (tenant_id);

-- 59.15 USER_SESSIONS
CREATE TABLE IF NOT EXISTS user_sessions (
    id              VARCHAR(64) PRIMARY KEY,
    session_id      VARCHAR(64) NOT NULL UNIQUE,
    user_id         VARCHAR(64) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL,
    token_jti       VARCHAR(64),
    refresh_token   VARCHAR(1024),
    ip_address      VARCHAR(64),
    user_agent      VARCHAR(255),
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    expires_at      TIMESTAMPTZ NOT NULL,
    last_active_at  TIMESTAMPTZ,
    is_active       BOOLEAN DEFAULT TRUE,
    is_revoked      BOOLEAN DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id ON user_sessions (user_id);
CREATE INDEX IF NOT EXISTS idx_user_sessions_tenant_id ON user_sessions (tenant_id);
CREATE INDEX IF NOT EXISTS idx_user_sessions_token_jti ON user_sessions (token_jti);

-- ========================
-- 60. SIMULATION 账本表（模拟交易重构：账本/日终/公司行为/调仓）
-- NOTE: 列定义与 backend/services/trade/simulation/models/ 下的模型一致
-- ========================

-- 60.1 SIMULATION_ACCOUNTS
CREATE TABLE IF NOT EXISTS simulation_accounts (
    account_id              VARCHAR(96) PRIMARY KEY,
    market                  VARCHAR(16) NOT NULL DEFAULT 'CN',
    tenant_id               VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id                 VARCHAR(64) NOT NULL,
    base_currency           VARCHAR(16) NOT NULL DEFAULT 'CNY',
    account_type            VARCHAR(32) NOT NULL DEFAULT 'cash',
    status                  VARCHAR(32) NOT NULL DEFAULT 'active',
    initial_equity          FLOAT NOT NULL DEFAULT 0,
    day_open_equity         FLOAT NOT NULL DEFAULT 0,
    cash                    FLOAT NOT NULL DEFAULT 0,
    available_cash          FLOAT NOT NULL DEFAULT 0,
    frozen_cash             FLOAT NOT NULL DEFAULT 0,
    long_market_value       FLOAT NOT NULL DEFAULT 0,
    short_market_value      FLOAT NOT NULL DEFAULT 0,
    total_asset             FLOAT NOT NULL DEFAULT 0,
    liabilities             FLOAT NOT NULL DEFAULT 0,
    equity                  FLOAT NOT NULL DEFAULT 0,
    maintenance_margin_ratio FLOAT NOT NULL DEFAULT 0,
    last_trade_at           TIMESTAMP,
    last_projected_at       TIMESTAMP,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_simulation_accounts_tenant_user_market
    ON simulation_accounts (tenant_id, user_id, market);

-- 60.2 SIMULATION_ACCOUNT_DAILY
CREATE TABLE IF NOT EXISTS simulation_account_daily (
    id                  SERIAL PRIMARY KEY,
    account_id          VARCHAR(96) NOT NULL,
    tenant_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id             VARCHAR(64) NOT NULL,
    snapshot_date       DATE NOT NULL,
    snapshot_at         TIMESTAMP NOT NULL,
    cash                FLOAT NOT NULL DEFAULT 0,
    available_cash      FLOAT NOT NULL DEFAULT 0,
    frozen_cash         FLOAT NOT NULL DEFAULT 0,
    long_market_value   FLOAT NOT NULL DEFAULT 0,
    short_market_value  FLOAT NOT NULL DEFAULT 0,
    total_asset         FLOAT NOT NULL DEFAULT 0,
    liabilities         FLOAT NOT NULL DEFAULT 0,
    equity              FLOAT NOT NULL DEFAULT 0,
    daily_pnl           FLOAT NOT NULL DEFAULT 0,
    total_pnl           FLOAT NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sim_account_daily_owner_time
    ON simulation_account_daily (tenant_id, user_id, snapshot_at);
CREATE INDEX IF NOT EXISTS idx_sim_account_daily_owner_date
    ON simulation_account_daily (tenant_id, user_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_sim_account_daily_account_id
    ON simulation_account_daily (account_id);
CREATE INDEX IF NOT EXISTS idx_sim_account_daily_snapshot_date
    ON simulation_account_daily (snapshot_date);

-- 60.3 SIMULATION_CASH_LEDGER
CREATE TABLE IF NOT EXISTS simulation_cash_ledger (
    id              SERIAL PRIMARY KEY,
    account_id      VARCHAR(96) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL,
    -- T-P1-04 Ledger 契约：市场维度（历史行 NULL 按 CN 口径）
    market          VARCHAR(16),
    event_type      VARCHAR(64) NOT NULL,
    ref_type        VARCHAR(32) NOT NULL DEFAULT 'trade',
    ref_id          VARCHAR(96),
    amount          FLOAT NOT NULL DEFAULT 0,
    balance_after   FLOAT,
    trade_date      TIMESTAMP,
    occurred_at     TIMESTAMP NOT NULL,
    currency        VARCHAR(16) NOT NULL DEFAULT 'CNY',
    note            VARCHAR(255),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sim_cash_ledger_owner_time
    ON simulation_cash_ledger (tenant_id, user_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_sim_cash_ledger_account_id
    ON simulation_cash_ledger (account_id);
CREATE INDEX IF NOT EXISTS idx_sim_cash_ledger_event_type
    ON simulation_cash_ledger (event_type);

-- 60.4 SIMULATION_CORPORATE_ACTIONS
CREATE TABLE IF NOT EXISTS simulation_corporate_actions (
    id                      SERIAL PRIMARY KEY,
    symbol                  VARCHAR(20) NOT NULL,
    action_type             VARCHAR(32) NOT NULL,
    ex_date                 TIMESTAMP,
    effective_date          TIMESTAMP,
    cash_dividend_per_share FLOAT NOT NULL DEFAULT 0,
    share_ratio             FLOAT NOT NULL DEFAULT 0,
    rights_price            FLOAT NOT NULL DEFAULT 0,
    source                  VARCHAR(64) NOT NULL DEFAULT 'manual',
    note                    VARCHAR(255),
    status                  VARCHAR(32) NOT NULL DEFAULT 'pending',
    applied_at              TIMESTAMP,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sim_corporate_actions_symbol_dates
    ON simulation_corporate_actions (symbol, ex_date, effective_date);
CREATE INDEX IF NOT EXISTS idx_sim_corporate_actions_status_effective
    ON simulation_corporate_actions (status, effective_date);
CREATE INDEX IF NOT EXISTS idx_sim_corporate_actions_action_type
    ON simulation_corporate_actions (action_type);

-- 60.5 SIMULATION_FILLS
CREATE TABLE IF NOT EXISTS simulation_fills (
    id              SERIAL PRIMARY KEY,
    fill_id         UUID NOT NULL UNIQUE,
    order_id        UUID NOT NULL,
    legacy_trade_id INTEGER,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(32) NOT NULL,
    account_id      VARCHAR(128) NOT NULL,
    strategy_id     VARCHAR(64),
    portfolio_id    INTEGER NOT NULL DEFAULT 0,
    symbol          VARCHAR(20) NOT NULL,
    side            VARCHAR(16) NOT NULL,
    position_side   VARCHAR(16) NOT NULL DEFAULT 'long',
    trade_action    VARCHAR(32),
    fill_price      FLOAT NOT NULL,
    fill_quantity   FLOAT NOT NULL,
    gross_amount    FLOAT NOT NULL,
    commission      FLOAT NOT NULL DEFAULT 0,
    stamp_duty      FLOAT NOT NULL DEFAULT 0,
    transfer_fee    FLOAT NOT NULL DEFAULT 0,
    borrow_fee      FLOAT NOT NULL DEFAULT 0,
    executed_at     TIMESTAMP NOT NULL,
    price_source    VARCHAR(64),
    session_phase   VARCHAR(32),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_simulation_fills_owner_symbol
    ON simulation_fills (tenant_id, user_id, symbol);
CREATE INDEX IF NOT EXISTS idx_simulation_fills_owner_executed
    ON simulation_fills (tenant_id, user_id, executed_at);
CREATE INDEX IF NOT EXISTS idx_simulation_fills_order_id ON simulation_fills (order_id);
CREATE INDEX IF NOT EXISTS idx_simulation_fills_symbol ON simulation_fills (symbol);

-- 60.6 SIMULATION_ORDERS
CREATE TABLE IF NOT EXISTS simulation_orders (
    id                  SERIAL PRIMARY KEY,
    order_id            UUID NOT NULL UNIQUE,
    client_order_id     VARCHAR(64),
    tenant_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id             VARCHAR(32) NOT NULL,
    strategy_id         VARCHAR(64),
    account_id          VARCHAR(128) NOT NULL,
    portfolio_id        INTEGER NOT NULL DEFAULT 0,
    legacy_order_id     INTEGER,
    symbol              VARCHAR(20) NOT NULL,
    side                VARCHAR(16) NOT NULL,
    position_side       VARCHAR(16) NOT NULL DEFAULT 'long',
    trade_action        VARCHAR(32),
    order_type          VARCHAR(16) NOT NULL,
    time_in_force       VARCHAR(16) NOT NULL DEFAULT 'DAY',
    quantity            FLOAT NOT NULL,
    price               FLOAT,
    trigger_source      VARCHAR(32) NOT NULL DEFAULT 'manual',
    status              VARCHAR(32) NOT NULL DEFAULT 'pending',
    rejected_reason     VARCHAR(500),
    trading_session_date DATE,
    submitted_at        TIMESTAMP,
    expires_at          TIMESTAMP,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_simulation_orders_owner_status
    ON simulation_orders (tenant_id, user_id, status);
CREATE INDEX IF NOT EXISTS idx_simulation_orders_owner_created
    ON simulation_orders (tenant_id, user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_simulation_orders_order_id ON simulation_orders (order_id);
CREATE INDEX IF NOT EXISTS idx_simulation_orders_symbol ON simulation_orders (symbol);

-- 60.7 SIMULATION_POSITION_DAILY
CREATE TABLE IF NOT EXISTS simulation_position_daily (
    id                  SERIAL PRIMARY KEY,
    account_id          VARCHAR(96) NOT NULL,
    tenant_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id             VARCHAR(64) NOT NULL,
    snapshot_date       DATE NOT NULL,
    snapshot_at         TIMESTAMP NOT NULL,
    symbol              VARCHAR(20) NOT NULL,
    position_side       VARCHAR(16) NOT NULL DEFAULT 'long',
    quantity            FLOAT NOT NULL DEFAULT 0,
    available_quantity  FLOAT NOT NULL DEFAULT 0,
    frozen_quantity     FLOAT NOT NULL DEFAULT 0,
    cost_price          FLOAT NOT NULL DEFAULT 0,
    close_price         FLOAT NOT NULL DEFAULT 0,
    market_value        FLOAT NOT NULL DEFAULT 0,
    unrealized_pnl      FLOAT NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sim_position_daily_owner_symbol_time
    ON simulation_position_daily (tenant_id, user_id, symbol, snapshot_at);
CREATE INDEX IF NOT EXISTS idx_sim_position_daily_owner_symbol_date
    ON simulation_position_daily (tenant_id, user_id, symbol, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_sim_position_daily_snapshot_date
    ON simulation_position_daily (snapshot_date);

-- 60.8 SIMULATION_POSITION_LOTS
CREATE TABLE IF NOT EXISTS simulation_position_lots (
    id                  SERIAL PRIMARY KEY,
    account_id          VARCHAR(96) NOT NULL,
    tenant_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id             VARCHAR(64) NOT NULL,
    -- T-P1-04 Ledger 契约：市场维度（历史行 NULL 按 CN 口径；修跨市场重建串账）
    market              VARCHAR(16),
    symbol              VARCHAR(20) NOT NULL,
    position_side       VARCHAR(16) NOT NULL DEFAULT 'long',
    open_fill_id        VARCHAR(96),
    open_date           TIMESTAMP,
    quantity_open       FLOAT NOT NULL DEFAULT 0,
    quantity_remaining  FLOAT NOT NULL DEFAULT 0,
    cost_price          FLOAT NOT NULL DEFAULT 0,
    cost_amount         FLOAT NOT NULL DEFAULT 0,
    status              VARCHAR(32) NOT NULL DEFAULT 'open',
    closed_at           TIMESTAMP,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sim_position_lots_owner_symbol_side
    ON simulation_position_lots (tenant_id, user_id, symbol, position_side);
CREATE INDEX IF NOT EXISTS idx_sim_position_lots_symbol
    ON simulation_position_lots (symbol);

-- 60.9 SIMULATION_REBALANCE_JOBS
CREATE TABLE IF NOT EXISTS simulation_rebalance_jobs (
    id                  SERIAL PRIMARY KEY,
    job_id              VARCHAR(96) NOT NULL UNIQUE,
    tenant_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id             VARCHAR(64) NOT NULL,
    strategy_id         VARCHAR(96) NOT NULL,
    job_type            VARCHAR(32) NOT NULL DEFAULT 'rebalance',
    schedule_type       VARCHAR(32) NOT NULL DEFAULT 'interval',
    planned_run_at      TIMESTAMP,
    window_start_at     TIMESTAMP,
    window_end_at       TIMESTAMP,
    status              VARCHAR(32) NOT NULL DEFAULT 'pending',
    attempt_count       INTEGER NOT NULL DEFAULT 0,
    last_error          VARCHAR(500),
    idempotency_key     VARCHAR(128),
    started_at          TIMESTAMP,
    finished_at         TIMESTAMP,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sim_rebalance_jobs_owner_status
    ON simulation_rebalance_jobs (tenant_id, user_id, status);
CREATE INDEX IF NOT EXISTS idx_sim_rebalance_jobs_job_id
    ON simulation_rebalance_jobs (job_id);
CREATE INDEX IF NOT EXISTS idx_sim_rebalance_jobs_idempotency_key
    ON simulation_rebalance_jobs (idempotency_key);

-- ========================
-- 61. QMT_AGENT（QMT Agent 设备绑定与会话）
-- NOTE: 列定义与 backend/services/trade/models/qmt_agent_binding.py / qmt_agent_session.py 一致
-- ========================

-- 61.1 QMT_AGENT_BINDINGS
CREATE TABLE IF NOT EXISTS qmt_agent_bindings (
    id                  VARCHAR(64) PRIMARY KEY,
    tenant_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id             VARCHAR(64) NOT NULL,
    api_key_id          INTEGER NOT NULL,
    agent_type          VARCHAR(32) NOT NULL DEFAULT 'qmt',
    account_id          VARCHAR(64) NOT NULL,
    client_fingerprint  VARCHAR(255) NOT NULL,
    hostname            VARCHAR(255),
    client_version      VARCHAR(64),
    status              VARCHAR(32) NOT NULL DEFAULT 'active',
    last_ip             VARCHAR(64),
    last_seen_at        TIMESTAMPTZ,
    bound_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_qmt_binding_tenant_account_status
    ON qmt_agent_bindings (tenant_id, account_id, status);
CREATE INDEX IF NOT EXISTS idx_qmt_binding_api_key ON qmt_agent_bindings (api_key_id);
CREATE INDEX IF NOT EXISTS idx_qmt_binding_tenant_id ON qmt_agent_bindings (tenant_id);
CREATE INDEX IF NOT EXISTS idx_qmt_binding_user_id ON qmt_agent_bindings (user_id);
CREATE INDEX IF NOT EXISTS idx_qmt_binding_account_id ON qmt_agent_bindings (account_id);
CREATE INDEX IF NOT EXISTS idx_qmt_binding_status ON qmt_agent_bindings (status);

-- 61.2 QMT_AGENT_SESSIONS
CREATE TABLE IF NOT EXISTS qmt_agent_sessions (
    id              VARCHAR(64) PRIMARY KEY,
    binding_id      VARCHAR(64) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id         VARCHAR(64) NOT NULL,
    token_hash      VARCHAR(64) NOT NULL UNIQUE,
    expires_at      TIMESTAMPTZ NOT NULL,
    revoked_at      TIMESTAMPTZ,
    last_used_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_qmt_session_binding ON qmt_agent_sessions (binding_id);
CREATE INDEX IF NOT EXISTS idx_qmt_session_tenant_user ON qmt_agent_sessions (tenant_id, user_id);
CREATE INDEX IF NOT EXISTS idx_qmt_session_tenant_id ON qmt_agent_sessions (tenant_id);
CREATE INDEX IF NOT EXISTS idx_qmt_session_user_id ON qmt_agent_sessions (user_id);
CREATE INDEX IF NOT EXISTS idx_qmt_session_token_hash ON qmt_agent_sessions (token_hash);

-- ========================
-- 62. ENGINE 标签与系统任务表
-- NOTE: 列定义与 backend/services/engine/models/stock_tag.py / task.py 一致
-- ========================

-- 62.1 TAG_DICTIONARY（标签字典）
CREATE TABLE IF NOT EXISTS tag_dictionary (
    tag_code        VARCHAR(64) PRIMARY KEY,
    tag_name        VARCHAR(128) NOT NULL,
    tag_category    VARCHAR(32) NOT NULL,
    source          VARCHAR(64),
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 62.2 STOCK_TAG（股票-标签成员关系）
CREATE TABLE IF NOT EXISTS stock_tag (
    id              BIGSERIAL PRIMARY KEY,
    symbol          VARCHAR(16) NOT NULL,
    tag_code        VARCHAR(64) NOT NULL REFERENCES tag_dictionary(tag_code),
    source          VARCHAR(64),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_stock_tag_symbol_code UNIQUE (symbol, tag_code)
);
CREATE INDEX IF NOT EXISTS ix_stock_tag_tag_code ON stock_tag (tag_code);
CREATE INDEX IF NOT EXISTS ix_stock_tag_symbol ON stock_tag (symbol);

-- 62.3 SYSTEM_TASKS（系统后台任务）
CREATE TABLE IF NOT EXISTS system_tasks (
    task_id         VARCHAR(64) PRIMARY KEY,
    task_type       VARCHAR(32) NOT NULL,
    status          VARCHAR(20) DEFAULT 'PENDING',
    progress        INTEGER DEFAULT 0,
    logs            TEXT,
    result_path     TEXT,
    error_message   TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    finished_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_system_tasks_task_type ON system_tasks (task_type);
CREATE INDEX IF NOT EXISTS ix_system_tasks_status ON system_tasks (status);

-- ========================
-- 63. QM_USER_MODELS & QM_STRATEGY_MODEL_BINDINGS (用户模型注册与策略绑定表)
-- ========================
CREATE TABLE IF NOT EXISTS qm_user_models (
    tenant_id VARCHAR(64) NOT NULL,
    user_id VARCHAR(64) NOT NULL,
    model_id VARCHAR(128) NOT NULL,
    source_run_id VARCHAR(64),
    status VARCHAR(32) NOT NULL DEFAULT 'candidate',
    storage_path TEXT,
    model_file VARCHAR(255),
    metadata_json JSONB,
    metrics_json JSONB,
    is_default BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    activated_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, user_id, model_id)
);

CREATE TABLE IF NOT EXISTS qm_strategy_model_bindings (
    tenant_id VARCHAR(64) NOT NULL,
    user_id VARCHAR(64) NOT NULL,
    strategy_id VARCHAR(128) NOT NULL,
    model_id VARCHAR(128) NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, user_id, strategy_id)
);

CREATE INDEX IF NOT EXISTS idx_qm_user_models_user_status
    ON qm_user_models (tenant_id, user_id, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_qm_strategy_model_bindings_model
    ON qm_strategy_model_bindings (tenant_id, user_id, model_id);

-- 默认模型唯一性**按市场**（§5.5 多市场冠军）：旧全局索引
-- uq_qm_user_models_default_per_user (tenant_id, user_id) 让 CN/HK 默认互相顶掉。
-- 口径 = qm_market_of(metadata_json)（与 model_registry._canonical_market 等价：
-- 别名归一、未知一律 CN——裸值 COALESCE 会把 'CUSTOM' 等未知标记行漏在市场之外，
-- P2 验收③演练实测过这个故障）。函数/迁移同源：data/upgrade_v1.1.4.sql；
-- 老库索引若还是 COALESCE 表达式由该脚本重建。旧全局索引这里也再清一次
-- （旧代码进程内的 ensure_tables 会复活它；全部幂等）。
CREATE OR REPLACE FUNCTION qm_market_of(meta jsonb) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE
        WHEN m IN ('HK', 'HONG_KONG', '港股', 'HKEX', 'XHKG') THEN 'HK'
        WHEN m IN ('US', '美股', 'NYSE', 'XNYS', 'NASDAQ', 'XNAS', 'AMEX') THEN 'US'
        WHEN m IN ('CRYPTO', '加密', '加密货币', '24/7') THEN 'CRYPTO'
        WHEN m IN ('FUTURES', '期货', 'CME', 'SHFE') THEN 'FUTURES'
        ELSE 'CN'
    END
    FROM (
        SELECT upper(btrim(coalesce(
                   nullif(meta ->> 'market', ''),
                   nullif(meta -> 'context' ->> 'market', '')
               , ''))) AS m
    ) t
$$;

DROP INDEX IF EXISTS uq_qm_user_models_default_per_user;

CREATE UNIQUE INDEX IF NOT EXISTS uq_qm_user_models_default_per_market
    ON qm_user_models (tenant_id, user_id, qm_market_of(metadata_json))
    WHERE is_default = TRUE;

-- 彻底清除存量硬编码 model_qlib 与 alpha158 假数据记录
DELETE FROM qm_user_models
WHERE model_id IN ('model_qlib', 'alpha158', 'sys-model_qlib', 'sys-alpha158');

-- ========================
-- 64. QM_STOCK_POOL 全局股票池 v2（回测/训练/推理/模拟盘/实盘唯一事实源）
-- 与 backend/shared/stock_pool/migrations/001_create_stock_pool.sql 保持一致。
-- 成员唯一事实源 = 前缀式 TXT（/data/stock_pool/<code>.txt，一行一个，保存即生效）；
-- 本表只存元信息；qm_stock_pool_binding 记录长生命周期引用（被引用不可删）。
-- ========================
CREATE TABLE IF NOT EXISTS qm_stock_pool (
    pool_id         TEXT PRIMARY KEY,
    code            TEXT NOT NULL,
    name            TEXT NOT NULL,
    description     TEXT,
    market          TEXT NOT NULL DEFAULT 'CN',
    pool_type       TEXT NOT NULL DEFAULT 'static',
    scope           TEXT NOT NULL DEFAULT 'global',
    tenant_id       TEXT,
    owner_user_id   TEXT,
    status          TEXT NOT NULL DEFAULT 'active',
    file_path       TEXT,
    symbol_count    INTEGER NOT NULL DEFAULT 0,
    checksum        TEXT,
    source_kind     TEXT,
    source_ref      TEXT,
    is_system       BOOLEAN NOT NULL DEFAULT FALSE,
    created_by      TEXT,
    updated_by      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_qm_stock_pool_code
    ON qm_stock_pool (scope, COALESCE(tenant_id, ''), code);

CREATE INDEX IF NOT EXISTS idx_qm_stock_pool_list
    ON qm_stock_pool (market, pool_type, status);

CREATE INDEX IF NOT EXISTS idx_qm_stock_pool_scope
    ON qm_stock_pool (scope, tenant_id, owner_user_id);

CREATE TABLE IF NOT EXISTS qm_stock_pool_binding (
    id              BIGSERIAL PRIMARY KEY,
    pool_id         TEXT NOT NULL REFERENCES qm_stock_pool(pool_id) ON DELETE CASCADE,
    target_type     TEXT NOT NULL,
    target_id       TEXT NOT NULL,
    mode            TEXT NOT NULL DEFAULT 'filter',
    priority        INTEGER NOT NULL DEFAULT 100,
    tenant_id       TEXT,
    user_id         TEXT,
    created_by      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (pool_id, target_type, target_id)
);

CREATE INDEX IF NOT EXISTS idx_qm_stock_pool_binding_target
    ON qm_stock_pool_binding (target_type, target_id);

CREATE INDEX IF NOT EXISTS idx_qm_stock_pool_binding_pool
    ON qm_stock_pool_binding (pool_id);

-- ========================
-- 默认管理员（admin / admin123）
-- NOTE: 幂等，仅在不存在时创建，不覆盖用户已改密码；display_name / 头像由启动期 seed_data.py 负责
-- ========================
INSERT INTO users (user_id, tenant_id, username, email, password_hash, is_active, is_admin, is_verified, is_locked, login_count, created_at, updated_at, is_deleted)
SELECT '10000001', 'default', 'admin', 'admin@quantmind.local',
        '$2b$12$B/yjK9cT.wx4BlB9j.r/t.dADjCbmutIXoDM7PdKZmV6ypuYiiUvW',
        TRUE, TRUE, TRUE, FALSE, 0, NOW(), NOW(), FALSE
WHERE NOT EXISTS (
    SELECT 1 FROM users WHERE tenant_id = 'default' AND username = 'admin'
)
ON CONFLICT (user_id) DO NOTHING;

-- ========================
-- DONE - 所有缺失表已创建
-- ========================

-- ========================
-- 33.5 ORDER_HISTORY（历史委托归档表，多交易所）
-- ========================
-- 设计说明：
--   1. 目的：持久化历史委托。桥/券商接口的当日委托列表有上限，历史委托会滚出
--      实时列表（TDX 桥只支持当日委托查询），本表作为不可变归档防丢失。
--   2. 多交易所：market (CN/HK/US/FUTURES/CRYPTO) + exchange (SSE/SZSE/BSE/HKEX/
--      NASDAQ/NYSE/AMEX/SHFE/DCE/CZCE/CFFEX/INE/CRYPTO) 双维度。
--   3. 多券商：broker_type (tdx/futu/tiger/ib/qmt/manual)。
--   4. 幂等：UNIQUE (broker_type, exchange_order_id, trade_date)，重复归档用
--      ON CONFLICT DO NOTHING 跳过。
--   5. raw_payload JSONB 保留券商原始报文，字段差异不丢数据。
CREATE TABLE IF NOT EXISTS order_history (
    id                  SERIAL PRIMARY KEY,
    history_id          UUID NOT NULL UNIQUE,
    tenant_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id             VARCHAR(32) NOT NULL,
    account_id          VARCHAR(64),
    portfolio_id        INTEGER NOT NULL DEFAULT 0,
    strategy_id         INTEGER,

    -- 市场/交易所维度
    market              VARCHAR(16) NOT NULL,
    exchange            VARCHAR(16) NOT NULL,
    currency            VARCHAR(8) NOT NULL DEFAULT 'CNY',
    broker_type         VARCHAR(16) NOT NULL,

    -- 标的
    symbol              VARCHAR(32) NOT NULL,
    symbol_name         VARCHAR(64),

    -- 委托内容
    side                VARCHAR(8) NOT NULL,
    order_type          VARCHAR(16) NOT NULL DEFAULT 'market',
    status              VARCHAR(20) NOT NULL,
    quantity            FLOAT NOT NULL,
    filled_quantity     FLOAT NOT NULL DEFAULT 0,
    price               FLOAT,
    average_price       FLOAT,
    stop_price          FLOAT,

    -- 金额与费用
    order_value         FLOAT NOT NULL DEFAULT 0,
    filled_value        FLOAT NOT NULL DEFAULT 0,
    commission          FLOAT NOT NULL DEFAULT 0,
    stamp_duty          FLOAT NOT NULL DEFAULT 0,
    transfer_fee        FLOAT NOT NULL DEFAULT 0,
    total_fee           FLOAT NOT NULL DEFAULT 0,

    -- 时间
    trade_date          TIMESTAMP NOT NULL,
    submitted_at        TIMESTAMP,
    filled_at           TIMESTAMP,
    cancelled_at        TIMESTAMP,
    expired_at          TIMESTAMP,
    archived_at         TIMESTAMP NOT NULL DEFAULT NOW(),

    -- 溯源
    client_order_id     VARCHAR(100),
    exchange_order_id   VARCHAR(100),
    source              VARCHAR(32) NOT NULL DEFAULT 'bridge',
    remarks             VARCHAR(500),
    raw_payload         JSONB,

    created_at          TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMP NOT NULL DEFAULT NOW(),
    UNIQUE (broker_type, exchange_order_id, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_order_history_market_exchange ON order_history (market, exchange);
CREATE INDEX IF NOT EXISTS idx_order_history_symbol_date ON order_history (symbol, trade_date);
CREATE INDEX IF NOT EXISTS idx_order_history_user_status ON order_history (user_id, status);
CREATE INDEX IF NOT EXISTS idx_order_history_archived ON order_history (archived_at);


-- ---------------------------------------------------------------------------
-- qm_holding_alerts：持仓预警留痕（持仓哨兵 T1/T2/T3 产出）
-- 由 backend/shared/holding_alert_contract.py 在 trade 服务启动期自愈建表；
-- 这里同步一份给全新安装的库（sentinel_alert_contract 同款两层做法）。
-- dedupe_key 含 30 分钟冷却桶：同 (user, symbol, kind) 冷却期内只会有一行，
-- 并发扫描也靠这个唯一索引兜底。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS qm_holding_alerts (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id        VARCHAR(64) NOT NULL,
    symbol         VARCHAR(32) NOT NULL,
    stock_name     VARCHAR(64),
    kind           VARCHAR(32) NOT NULL,
    severity       VARCHAR(16) NOT NULL,
    source         VARCHAR(64) NOT NULL DEFAULT 'holding_sentinel',
    title          VARCHAR(256) NOT NULL,
    content        TEXT NOT NULL DEFAULT '',
    detail         JSONB NOT NULL DEFAULT '{}',
    score_prev     DOUBLE PRECISION,
    score_now      DOUBLE PRECISION,
    score_as_of    DATE,
    dedupe_key     VARCHAR(64) NOT NULL,
    status         VARCHAR(16) NOT NULL DEFAULT 'active',
    notified       BOOLEAN NOT NULL DEFAULT FALSE,
    action_url     VARCHAR(512),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at    TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_holding_alerts_dedupe ON qm_holding_alerts (dedupe_key);
CREATE INDEX IF NOT EXISTS idx_holding_alerts_user ON qm_holding_alerts (tenant_id, user_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_holding_alerts_symbol ON qm_holding_alerts (tenant_id, user_id, symbol, created_at DESC);

-- ---------------------------------------------------------------------------
-- qm_risk_ghost_ledger：影子代价账（P1.6）——被风控拦下的决策 × 规则，一行一条
--
-- 风控留痕（qm:risk:decisions:{date}）是 Redis Stream：会 trim、会过期，没法跨
-- 规则/跨日聚合。"这条闸门该不该留"要的是多年的账，故落 PG 持久化。
-- 与 backend/shared/ghost_ledger_contract.py 同口径（老库由该模块启动期自愈建表，
-- 这里同步一份给全新安装的库）。两者 DDL 由测试逐字符比对，改一处必须改两处。
--
-- id = sha1(tenant|uid|日|标的|方向|规则) 前 16 hex（见 risk/ghost.py:ghost_id），
-- 故同规则同日同标的同方向只一行：幂等重跑靠 ON CONFLICT(id) 回填定价列。
-- fwd 存各期定价明细（state/ret/bench/excess/cost），未到期/不可成交一律 null 而非 0。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS qm_risk_ghost_ledger (
    id             VARCHAR(32) PRIMARY KEY,
    tenant_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id        VARCHAR(64) NOT NULL DEFAULT '',
    trade_date     DATE NOT NULL,
    rule_id        VARCHAR(64) NOT NULL,
    kind           VARCHAR(16) NOT NULL,
    registered     BOOLEAN NOT NULL DEFAULT TRUE,
    symbol         VARCHAR(32) NOT NULL,
    side           VARCHAR(8) NOT NULL,
    quantity       DOUBLE PRECISION,
    source         VARCHAR(32) NOT NULL DEFAULT '',
    reason         VARCHAR(200) NOT NULL DEFAULT '',
    evidence       JSONB NOT NULL DEFAULT '{}',
    enforced       BOOLEAN NOT NULL DEFAULT FALSE,
    version        INTEGER NOT NULL DEFAULT 0,
    blocked_at     TIMESTAMPTZ NOT NULL,
    entry_date     DATE,
    entry_px       DOUBLE PRECISION,
    tradable       BOOLEAN,
    fwd            JSONB,
    priced_at      TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ghost_ledger_date ON qm_risk_ghost_ledger (trade_date, rule_id);
CREATE INDEX IF NOT EXISTS idx_ghost_ledger_rule ON qm_risk_ghost_ledger (rule_id, trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_ghost_ledger_user ON qm_risk_ghost_ledger (tenant_id, user_id, trade_date DESC);

-- ---------------------------------------------------------------------------
-- qm_decision_ledger：决策审计表（P2.1d）——一轮里的一条决策，一行
--
-- 隔壁 `logs/decision_pool.jsonl` 每天每（agent, 标的, 动作）只留**第一条**，
-- 盘中改主意的第二次决策留不下来；原始 log.jsonl 又随隔壁一起下线。本表是
-- QuantMind 决策的唯一持久面：含被拒的决策（带拒绝理由，隔壁静默丢）。
--
-- 两个身份键：id = sha1(round|序号|code|action)[:16]（审计，一轮一条，重跑不覆盖
-- 决策字段）；pool_key = 隔壁 make_id(agent|日|code|动作)[:16]（记分卡去重口径，
-- 读侧 DISTINCT ON 即复现「每天第一条」的池）。与存量池对账按 (agent,日,标的,动作)
-- 元组、**不比哈希**：隔壁哈希吃的是模型原样写法，本表是归一写法。
--
-- 与 backend/shared/decision_ledger_contract.py 同口径（老库由该模块的 ensure_*
-- 在 trade 启动期自愈建表，这里同步一份给全新安装的库）。两者 DDL 由测试逐语句
-- 比对，改一处必须改两处。**不需要 data/upgrade_v1.*.sql**：本文件随代码走、每次
-- 启动完整重放，新表放这里就够了；那份目录靠挂载数据目录到达（且探测目录历史上
-- 找错过一次），送达可靠性低一档——理由详见 contract 模块 docstring。
--
-- decided_at 一律 TIMESTAMPTZ + aware UTC（瞬时列口径）；审计字段先写为准，
-- 只有执行结果（armed/reject_reason/notes/order_id/mirror）与定价列可被后续写入刷新。
-- mirror（P2-2 real 面回执）：逐条镜像段 {"intent", "status", "reason", …}；NULL =
-- 无镜像面（模拟轮/无腿），与 real 轮的 status="unknown"（结果不可知）是两件事。
-- fwd 存各期收益明细，未到期/不可成交一律 null 而非 0；tags 存入场前形态标签
-- （「追高/超跌」这类归因分组），历史不足时为空数组而不是猜一个。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS qm_decision_ledger (
    id             VARCHAR(32) PRIMARY KEY,
    pool_key       VARCHAR(32) NOT NULL,
    round_id       VARCHAR(64) NOT NULL,
    tenant_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id        VARCHAR(64) NOT NULL DEFAULT '',
    agent          VARCHAR(64) NOT NULL DEFAULT '',
    market         VARCHAR(16) NOT NULL DEFAULT 'CN',
    trade_date     DATE NOT NULL,
    decided_at     TIMESTAMPTZ NOT NULL,
    code           VARCHAR(32) NOT NULL DEFAULT '',
    code_raw       VARCHAR(32) NOT NULL DEFAULT '',
    action         VARCHAR(16) NOT NULL,
    kind           VARCHAR(16) NOT NULL DEFAULT 'none',
    pct            DOUBLE PRECISION,
    pct_state      VARCHAR(16) NOT NULL DEFAULT 'missing',
    pct_raw        VARCHAR(32) NOT NULL DEFAULT '',
    confidence     DOUBLE PRECISION,
    stop_loss      DOUBLE PRECISION,
    take_profit    DOUBLE PRECISION,
    move_stop      DOUBLE PRECISION,
    invalidation   TEXT NOT NULL DEFAULT '',
    risk_amount    DOUBLE PRECISION,
    reason         TEXT NOT NULL DEFAULT '',
    armed          BOOLEAN NOT NULL DEFAULT FALSE,
    reject_reason  TEXT NOT NULL DEFAULT '',
    notes          JSONB NOT NULL DEFAULT '[]',
    order_id       VARCHAR(64) NOT NULL DEFAULT '',
    mirror         JSONB,
    pool_ctx       JSONB,
    context_meta   JSONB NOT NULL DEFAULT '{}',
    entry_date     DATE,
    entry_px       DOUBLE PRECISION,
    tradable       BOOLEAN,
    fwd            JSONB,
    tags           JSONB NOT NULL DEFAULT '[]',
    priced_at      TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_decision_ledger_round ON qm_decision_ledger (round_id);
CREATE INDEX IF NOT EXISTS idx_decision_ledger_pool ON qm_decision_ledger (pool_key);
CREATE INDEX IF NOT EXISTS idx_decision_ledger_day ON qm_decision_ledger (tenant_id, user_id, trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_decision_ledger_agent ON qm_decision_ledger (agent, trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_decision_ledger_unpriced ON qm_decision_ledger (trade_date) WHERE priced_at IS NULL;

-- ---------------------------------------------------------------------------
-- 分账账本（P2.7）：几个决策 agent 共用**一个真实账户**时的虚拟子账，四张表
--
-- 多模型竞争下每家模型各自决策，但券商只有一个账户——持仓是同一批股票。2026-09-08
-- 隔壁实录 `pro` 卖了 `flash` 的生益电子，根因是把共享账户的全量持仓当成「你名下」
-- 喂给了空账本的 agent。故本层第一件事是把「这本账里有没有它」变成**可见性**。
-- 与 backend/shared/agent_ledger_contract.py 同口径（老库由该模块启动期自愈建表，
-- 这里同步一份给全新安装的库）。两者 DDL 由测试逐字符比对，改一处必须改两处。
--
-- qm_agent_ledger_account   每个 (租户, 账户, agent) 一行，只有 virtual_cash。
--                           **不存 quota**：它是绑定层参数，存进来就有了第二个事实源。
-- qm_agent_ledger_position  该 agent **名下**的持仓——互卖防线的唯一来源（空表 = 无仓，
--                           不是「没配分账就全给我」）。
-- qm_agent_ledger_fill      成交记账流水。唯一键是 (租户, 账户, **交易日**, fill_key)：
--                           A 股成交编号每日重排（实测形如 00161170），全库唯一索引
--                           会把次日的同号成交静默吞掉（ON CONFLICT DO NOTHING 不报错），
--                           账本于是少一只票、agent 卖不掉自己的持仓。
-- qm_agent_ledger_roundtrip 回合台账（影子账户与行为归因的底座）。
--
-- `code` 一律**后缀式**（600036.SH），与读侧 HoldingRow.code 同口径；存前缀式会让
-- mine 匹配永远失败，互卖防线与成本列同时静默失效。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS qm_agent_ledger_account (
    tenant_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id        VARCHAR(64) NOT NULL,
    agent          VARCHAR(64) NOT NULL,
    virtual_cash   DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, user_id, agent)
);

CREATE TABLE IF NOT EXISTS qm_agent_ledger_position (
    tenant_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id        VARCHAR(64) NOT NULL,
    agent          VARCHAR(64) NOT NULL,
    code           VARCHAR(32) NOT NULL,
    volume         DOUBLE PRECISION NOT NULL,
    cost_price     DOUBLE PRECISION NOT NULL,
    buy_ts         TIMESTAMPTZ,
    last_ts        TIMESTAMPTZ,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, user_id, agent, code)
);

CREATE TABLE IF NOT EXISTS qm_agent_ledger_fill (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id        VARCHAR(64) NOT NULL,
    agent          VARCHAR(64) NOT NULL,
    fill_key       VARCHAR(128) NOT NULL,
    order_id       VARCHAR(64) NOT NULL DEFAULT '',
    trade_date     DATE NOT NULL,
    code           VARCHAR(32) NOT NULL,
    side           VARCHAR(16) NOT NULL,
    volume         DOUBLE PRECISION NOT NULL,
    price          DOUBLE PRECISION NOT NULL,
    applied_volume DOUBLE PRECISION NOT NULL,
    approx_price   BOOLEAN NOT NULL DEFAULT FALSE,
    note           TEXT NOT NULL DEFAULT '',
    filled_at      TIMESTAMPTZ NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_agent_ledger_fill_key
        UNIQUE (tenant_id, user_id, trade_date, fill_key)
);

CREATE TABLE IF NOT EXISTS qm_agent_ledger_roundtrip (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id        VARCHAR(64) NOT NULL,
    agent          VARCHAR(64) NOT NULL,
    market         VARCHAR(16) NOT NULL DEFAULT 'CN',
    code           VARCHAR(32) NOT NULL,
    volume         DOUBLE PRECISION NOT NULL,
    cost_price     DOUBLE PRECISION NOT NULL,
    sell_price     DOUBLE PRECISION NOT NULL,
    realized_pnl   DOUBLE PRECISION NOT NULL,
    pnl_pct        DOUBLE PRECISION,
    buy_ts         TIMESTAMPTZ,
    sell_ts        TIMESTAMPTZ NOT NULL,
    holding_days   DOUBLE PRECISION,
    closed         BOOLEAN NOT NULL DEFAULT FALSE,
    exit_reason    VARCHAR(32) NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_agent_ledger_pos_agent ON qm_agent_ledger_position (tenant_id, user_id, agent);
CREATE INDEX IF NOT EXISTS idx_agent_ledger_fill_day ON qm_agent_ledger_fill (tenant_id, user_id, trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_agent_ledger_fill_order ON qm_agent_ledger_fill (order_id);
CREATE INDEX IF NOT EXISTS idx_agent_ledger_rt_agent ON qm_agent_ledger_roundtrip (tenant_id, user_id, agent, sell_ts DESC);

-- ── 因子池（P1）：rd_agent_factor_pool / _edges / _combos ──────────────
-- 权威出处：backend/shared/factor_pool_contract.py（本段是该文件的逐字镜像，
-- 由 backend/tests/test_factor_pool_contract.py 守着两份不漂移）。
-- 老库自愈走 engine 启动期的 ensure_factor_pool_tables_async()。
CREATE TABLE IF NOT EXISTS rd_agent_factor_pool (
    factor_id           TEXT PRIMARY KEY,
    user_id             TEXT NOT NULL,
    market              TEXT NOT NULL DEFAULT 'a_share',
    universe            TEXT NOT NULL DEFAULT '',
    pool_score          DOUBLE PRECISION,
    novelty             DOUBLE PRECISION,
    max_pool_corr       DOUBLE PRECISION,
    max_pool_corr_with  TEXT,
    diversity_contrib   DOUBLE PRECISION,
    times_retrieved     INTEGER NOT NULL DEFAULT 0,
    last_retrieved_at   TIMESTAMPTZ,
    panel_ref           TEXT,
    extra               JSONB,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    archived_at         TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS rd_agent_factor_edges (
    edge_id        BIGSERIAL PRIMARY KEY,
    user_id        TEXT NOT NULL,
    src_factor_id  TEXT NOT NULL,
    dst_factor_id  TEXT NOT NULL,
    relation       TEXT NOT NULL,
    method         TEXT NOT NULL,
    weight         DOUBLE PRECISION,
    extra          JSONB,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_rd_agent_factor_edges
        UNIQUE (src_factor_id, dst_factor_id, relation, method)
);

CREATE TABLE IF NOT EXISTS rd_agent_factor_combos (
    combo_id       TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL,
    market         TEXT NOT NULL DEFAULT 'a_share',
    universe       TEXT NOT NULL DEFAULT '',
    name           TEXT NOT NULL DEFAULT '',
    factor_ids     JSONB NOT NULL,
    weights        JSONB NOT NULL,
    train_window   TEXT,
    train_metrics  JSONB,
    valid_metrics  JSONB,
    status         TEXT NOT NULL DEFAULT 'pending',
    error          TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rd_factor_pool_scope ON rd_agent_factor_pool (user_id, market, universe);
CREATE INDEX IF NOT EXISTS idx_rd_factor_edges_src ON rd_agent_factor_edges (src_factor_id);
CREATE INDEX IF NOT EXISTS idx_rd_factor_edges_dst ON rd_agent_factor_edges (dst_factor_id);
CREATE INDEX IF NOT EXISTS idx_rd_factor_combos_scope ON rd_agent_factor_combos (user_id, market);

-- ── 滚动训练 campaign 台账（P1）：qm_rolling_campaigns ──────────────────
-- 权威出处：backend/shared/rolling_campaigns.py 的 _DDL_STATEMENTS（本段是
-- 逐字镜像，由 backend/tests/test_rolling_campaigns.py 守着两份不漂移）。
-- 老库自愈走 api 启动期的 rolling_campaigns.ensure_tables()。
CREATE TABLE IF NOT EXISTS qm_rolling_campaigns (
    campaign_id   TEXT PRIMARY KEY,
    market        VARCHAR(16)  NOT NULL,
    recipe_id     VARCHAR(128) NOT NULL,
    recipe_hash   VARCHAR(64)  NOT NULL,
    trigger       VARCHAR(16)  NOT NULL,
    status        VARCHAR(16)  NOT NULL,
    window_index  INTEGER      NOT NULL,
    anchor_date   DATE         NOT NULL,
    purge_days    INTEGER      NOT NULL,
    window_policy JSONB,
    window_plan   JSONB,
    run_id        VARCHAR(64),
    model_id      VARCHAR(128),
    attempts      INTEGER      NOT NULL DEFAULT 0,
    detail        JSONB,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    dispatched_at TIMESTAMPTZ,
    finished_at   TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_qm_rolling_campaigns_window
ON qm_rolling_campaigns (market, recipe_id, anchor_date, trigger);

CREATE INDEX IF NOT EXISTS idx_qm_rolling_campaigns_status
ON qm_rolling_campaigns (status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_qm_rolling_campaigns_run
ON qm_rolling_campaigns (run_id)
WHERE run_id IS NOT NULL;

-- ── P2 晋升流程台账：qm_model_rollouts ────────────────────────────────
-- 权威出处：backend/shared/model_rollout_store.py 的 _DDL_STATEMENTS（本段是
-- 逐字镜像，由 backend/tests/test_observation_lifecycle.py 守着两份不漂移）。
-- 老库自愈走 api 启动期的 model_rollout_store.ensure_tables()。
CREATE TABLE IF NOT EXISTS qm_model_rollouts (
    rollout_id             TEXT PRIMARY KEY,
    tenant_id              VARCHAR(64)  NOT NULL,
    user_id                VARCHAR(64)  NOT NULL,
    market                 VARCHAR(16)  NOT NULL,
    campaign_id            VARCHAR(128),
    champion_model_id      VARCHAR(128) NOT NULL,
    challenger_model_id    VARCHAR(128) NOT NULL,
    stage                  VARCHAR(16)  NOT NULL,
    gate_result            JSONB,
    evidence               JSONB,
    prior_default_model_id VARCHAR(128),
    decided_by             VARCHAR(128),
    decided_at             TIMESTAMPTZ,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    notes                  TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_qm_model_rollouts_active
ON qm_model_rollouts (tenant_id, user_id, market, challenger_model_id)
WHERE stage IN ('replay_eval', 'observing', 'gate_passed');

CREATE INDEX IF NOT EXISTS idx_qm_model_rollouts_roster
ON qm_model_rollouts (tenant_id, user_id, market, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_qm_model_rollouts_challenger
ON qm_model_rollouts (challenger_model_id, stage);

-- ── P3 Regime 感知：市场状态日表 qm_regime_daily ──────────────────────
-- 权威出处：backend/shared/regime_daily_store.py 的 _DDL_STATEMENTS（本段是
-- 逐字镜像，由 backend/tests/test_regime_daily_persist.py 守着两份不漂移）。
-- 老库自愈走 api 启动期的 regime_daily_store.ensure_tables()；受控升级链另有
-- data/upgrade_v1.1.5.sql（同一 DDL，幂等）。
-- 语义：行 (market, trade_date) = 该交易日开盘前即可确定的状态（由截至前一
-- 交易日的行情按 i→i+1 标注算出）；写入冻结——历史行一经写入不得事后重算覆盖
-- （INSERT … ON CONFLICT DO NOTHING，computed_at 留痕）。
CREATE TABLE IF NOT EXISTS qm_regime_daily (
    market          VARCHAR(16) NOT NULL,
    trade_date      DATE        NOT NULL,
    state           VARCHAR(16) NOT NULL,
    ret_window      DOUBLE PRECISION,
    vol_window      DOUBLE PRECISION,
    volume_ratio    DOUBLE PRECISION,
    thresholds_hash VARCHAR(64),
    computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (market, trade_date),
    CONSTRAINT ck_qm_regime_daily_state CHECK (state IN ('bull', 'neutral', 'bear'))
);

-- ── 通达信桥数据采集：tdx_* 表（批次 1，2026-10-15）──────────────────────
-- 权威出处：backend/shared/tdx_ingest_contract.py 的 _CREATE_SQL（本段是逐字
-- 镜像，由 backend/tests/test_tdx_ingest_contract.py 守着两份不漂移）。
-- 老库自愈走 trade 启动期的 tdx_ingest_contract.ensure_tdx_ingest_tables_async()。
-- 口径：stock_code=后缀式（桥原生）/ symbol=前缀式；trade_date 等业务日
-- VARCHAR(8) YYYYMMDD；数值空→NULL（不填 0）；raw JSONB 留全量。
-- 一次建全 20 张（数据 13 + 引用 5 + 运维 2）：批次 2 数据集（fn/kzz/ipo/
-- trackzs/成分/个股信息）的表一并建好，避免两份 DDL 二次手抄。

CREATE TABLE IF NOT EXISTS tdx_gpjy_long (
    stock_code  VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    trade_date  VARCHAR(8)  NOT NULL,
    field_code  VARCHAR(16) NOT NULL,
    v1          DOUBLE PRECISION,
    v2          DOUBLE PRECISION,
    value_text  TEXT NOT NULL DEFAULT '',
    units       VARCHAR(16) NOT NULL DEFAULT '',
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, trade_date, field_code)
);
CREATE INDEX IF NOT EXISTS idx_tdx_gpjy_long_date ON tdx_gpjy_long (trade_date);
CREATE INDEX IF NOT EXISTS idx_tdx_gpjy_long_symbol ON tdx_gpjy_long (symbol, trade_date);
CREATE TABLE IF NOT EXISTS tdx_bkjy_long (
    bk_code     VARCHAR(16) NOT NULL,
    bk_name     VARCHAR(64) NOT NULL DEFAULT '',
    trade_date  VARCHAR(8)  NOT NULL,
    field_code  VARCHAR(16) NOT NULL,
    v1          DOUBLE PRECISION,
    v2          DOUBLE PRECISION,
    value_text  TEXT NOT NULL DEFAULT '',
    units       VARCHAR(16) NOT NULL DEFAULT '',
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (bk_code, trade_date, field_code)
);
CREATE INDEX IF NOT EXISTS idx_tdx_bkjy_long_date ON tdx_bkjy_long (trade_date);
CREATE TABLE IF NOT EXISTS tdx_scjy_long (
    trade_date  VARCHAR(8)  NOT NULL,
    field_code  VARCHAR(16) NOT NULL,
    v1          DOUBLE PRECISION,
    v2          DOUBLE PRECISION,
    value_text  TEXT NOT NULL DEFAULT '',
    units       VARCHAR(16) NOT NULL DEFAULT '',
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (trade_date, field_code)
);
CREATE TABLE IF NOT EXISTS tdx_gp_one_data (
    stock_code  VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    trade_date  VARCHAR(8)  NOT NULL,
    field_code  VARCHAR(16) NOT NULL,
    value_num   DOUBLE PRECISION,
    value_text  TEXT NOT NULL DEFAULT '',
    units       VARCHAR(16) NOT NULL DEFAULT '',
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, trade_date, field_code)
);
CREATE INDEX IF NOT EXISTS idx_tdx_gp_one_data_date ON tdx_gp_one_data (trade_date);
CREATE INDEX IF NOT EXISTS idx_tdx_gp_one_data_symbol ON tdx_gp_one_data (symbol, trade_date);
CREATE TABLE IF NOT EXISTS tdx_zdt_daily (
    stock_code        VARCHAR(16) NOT NULL,
    symbol            VARCHAR(16) NOT NULL,
    trade_date        VARCHAR(8)  NOT NULL,
    zdt_status_now    INTEGER,
    zdt_status_ori    INTEGER,
    first_time_zt     VARCHAR(16) NOT NULL DEFAULT '',
    last_time_zt      VARCHAR(16) NOT NULL DEFAULT '',
    last_open_time_zt VARCHAR(16) NOT NULL DEFAULT '',
    first_time_dt     VARCHAR(16) NOT NULL DEFAULT '',
    last_time_dt      VARCHAR(16) NOT NULL DEFAULT '',
    last_open_time_dt VARCHAR(16) NOT NULL DEFAULT '',
    open_times_zt     INTEGER,
    open_times_dt     INTEGER,
    fd_vol_max_zt     DOUBLE PRECISION,
    fd_vol_max_dt     DOUBLE PRECISION,
    vol_zt            DOUBLE PRECISION,
    days_zt_series    INTEGER,
    days_dt_series    INTEGER,
    zt_status_days    TEXT NOT NULL DEFAULT '',
    zt_recent_days    TEXT NOT NULL DEFAULT '',
    raw               JSONB NOT NULL DEFAULT '{}',
    fetched_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_tdx_zdt_daily_date ON tdx_zdt_daily (trade_date);
CREATE TABLE IF NOT EXISTS tdx_more_info_daily (
    stock_code  VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    trade_date  VARCHAR(8)  NOT NULL,
    zaf         DOUBLE PRECISION,
    f_hsl       DOUBLE PRECISION,
    zjl         DOUBLE PRECISION,
    zjl_hb      DOUBLE PRECISION,
    ltsz        DOUBLE PRECISION,
    zsz         DOUBLE PRECISION,
    zt_price    DOUBLE PRECISION,
    dt_price    DOUBLE PRECISION,
    hq_date     VARCHAR(8) NOT NULL DEFAULT '',
    raw         JSONB NOT NULL DEFAULT '{}',
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_tdx_more_info_daily_date ON tdx_more_info_daily (trade_date);
CREATE INDEX IF NOT EXISTS idx_tdx_more_info_daily_symbol ON tdx_more_info_daily (symbol, trade_date);
CREATE TABLE IF NOT EXISTS tdx_fin_report (
    stock_code  VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    report_date VARCHAR(8)  NOT NULL,
    data        JSONB NOT NULL DEFAULT '{}',
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, report_date)
);
CREATE INDEX IF NOT EXISTS idx_tdx_fin_report_date ON tdx_fin_report (report_date);
CREATE TABLE IF NOT EXISTS tdx_gb_info (
    stock_code  VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    end_date    VARCHAR(8)  NOT NULL,
    ltgb        DOUBLE PRECISION,
    zgb         DOUBLE PRECISION,
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, end_date)
);
CREATE INDEX IF NOT EXISTS idx_tdx_gb_info_date ON tdx_gb_info (end_date);
CREATE TABLE IF NOT EXISTS tdx_divid_factors (
    stock_code   VARCHAR(16) NOT NULL,
    symbol       VARCHAR(16) NOT NULL,
    ex_date      VARCHAR(8)  NOT NULL,
    div_type     VARCHAR(8)  NOT NULL DEFAULT '',
    bonus        DOUBLE PRECISION,
    allo_price   DOUBLE PRECISION,
    share_bonus  DOUBLE PRECISION,
    allotment    DOUBLE PRECISION,
    fetched_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, ex_date, div_type)
);
CREATE INDEX IF NOT EXISTS idx_tdx_divid_factors_date ON tdx_divid_factors (ex_date);
CREATE TABLE IF NOT EXISTS tdx_kzz_daily (
    kzz_code      VARCHAR(16) NOT NULL,
    symbol        VARCHAR(16) NOT NULL,
    trade_date    VARCHAR(8)  NOT NULL,
    name          VARCHAR(64) NOT NULL DEFAULT '',
    hs_code       VARCHAR(16) NOT NULL DEFAULT '',
    hs_name       VARCHAR(64) NOT NULL DEFAULT '',
    kzz_now       DOUBLE PRECISION,
    ag_now        DOUBLE PRECISION,
    cur_rate      DOUBLE PRECISION,
    expire_yield  DOUBLE PRECISION,
    force_redeem  DOUBLE PRECISION,
    put_back      DOUBLE PRECISION,
    put_date      VARCHAR(8) NOT NULL DEFAULT '',
    end_date      VARCHAR(8) NOT NULL DEFAULT '',
    raw           JSONB NOT NULL DEFAULT '{}',
    fetched_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (kzz_code, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_tdx_kzz_daily_date ON tdx_kzz_daily (trade_date);
CREATE TABLE IF NOT EXISTS tdx_ipo_info (
    ipo_code    VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    name        VARCHAR(64) NOT NULL DEFAULT '',
    sg_code     VARCHAR(16) NOT NULL DEFAULT '',
    sg_date     VARCHAR(8)  NOT NULL DEFAULT '',
    max_sg      DOUBLE PRECISION,
    pe_issue    DOUBLE PRECISION,
    sg_price    DOUBLE PRECISION,
    ipo_type    INTEGER,
    raw         JSONB NOT NULL DEFAULT '{}',
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (ipo_code, sg_date)
);
CREATE INDEX IF NOT EXISTS idx_tdx_ipo_info_sg_date ON tdx_ipo_info (sg_date);
CREATE TABLE IF NOT EXISTS tdx_trackzs_daily (
    zs_code     VARCHAR(16) NOT NULL,
    zs_name     VARCHAR(64) NOT NULL DEFAULT '',
    etf_code    VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    trade_date  VARCHAR(8)  NOT NULL,
    etf_name    VARCHAR(64) NOT NULL DEFAULT '',
    iopv        DOUBLE PRECISION,
    now_price   DOUBLE PRECISION,
    pre_close   DOUBLE PRECISION,
    sz          DOUBLE PRECISION,
    zgb         DOUBLE PRECISION,
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (zs_code, etf_code, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_tdx_trackzs_daily_date ON tdx_trackzs_daily (trade_date);
CREATE TABLE IF NOT EXISTS tdx_pricevol_daily (
    stock_code  VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    trade_date  VARCHAR(8)  NOT NULL,
    last_close  DOUBLE PRECISION,
    now_price   DOUBLE PRECISION,
    zaf         DOUBLE PRECISION,
    volume_hand DOUBLE PRECISION,
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_tdx_pricevol_daily_date ON tdx_pricevol_daily (trade_date);
CREATE TABLE IF NOT EXISTS tdx_auction_snapshot (
    stock_code  VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    trade_date  VARCHAR(8)  NOT NULL,
    last_close  DOUBLE PRECISION,
    now_price   DOUBLE PRECISION,
    zaf         DOUBLE PRECISION,
    volume_hand DOUBLE PRECISION,
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_tdx_auction_snapshot_date ON tdx_auction_snapshot (trade_date);
CREATE TABLE IF NOT EXISTS tdx_stock_list_snapshot (
    trade_date  VARCHAR(8)  NOT NULL,
    market_key  VARCHAR(16) NOT NULL,
    stock_code  VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    name        VARCHAR(64) NOT NULL DEFAULT '',
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (trade_date, market_key, stock_code)
);
CREATE INDEX IF NOT EXISTS idx_tdx_stock_list_snapshot_stock ON tdx_stock_list_snapshot (stock_code, trade_date);
CREATE TABLE IF NOT EXISTS tdx_sector_list (
    trade_date   VARCHAR(8)  NOT NULL,
    sector_code  VARCHAR(16) NOT NULL,
    symbol       VARCHAR(16) NOT NULL,
    name         VARCHAR(64) NOT NULL DEFAULT '',
    fetched_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (trade_date, sector_code)
);
CREATE TABLE IF NOT EXISTS tdx_sector_members (
    trade_date   VARCHAR(8)  NOT NULL,
    sector_code  VARCHAR(16) NOT NULL,
    stock_code   VARCHAR(16) NOT NULL,
    symbol       VARCHAR(16) NOT NULL,
    fetched_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (trade_date, sector_code, stock_code)
);
CREATE INDEX IF NOT EXISTS idx_tdx_sector_members_stock ON tdx_sector_members (stock_code, trade_date);
CREATE TABLE IF NOT EXISTS tdx_stock_info_snapshot (
    stock_code  VARCHAR(16) NOT NULL,
    symbol      VARCHAR(16) NOT NULL,
    trade_date  VARCHAR(8)  NOT NULL,
    name        VARCHAR(64) NOT NULL DEFAULT '',
    industry    VARCHAR(64) NOT NULL DEFAULT '',
    raw         JSONB NOT NULL DEFAULT '{}',
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stock_code, trade_date)
);
CREATE TABLE IF NOT EXISTS tdx_trading_dates (
    market_key  VARCHAR(16) NOT NULL,
    trade_date  VARCHAR(8)  NOT NULL,
    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (market_key, trade_date)
);
CREATE TABLE IF NOT EXISTS tdx_ingest_cursor (
    dataset          VARCHAR(32) NOT NULL,
    window_key       VARCHAR(32) NOT NULL,
    cursor           JSONB NOT NULL DEFAULT '{}',
    status           VARCHAR(16) NOT NULL DEFAULT '',
    last_error       TEXT NOT NULL DEFAULT '',
    last_target_date VARCHAR(8) NOT NULL DEFAULT '',
    rows_total       BIGINT NOT NULL DEFAULT 0,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (dataset, window_key)
);
CREATE TABLE IF NOT EXISTS tdx_ingest_runs (
    id            BIGSERIAL PRIMARY KEY,
    dataset       VARCHAR(32) NOT NULL,
    slot          VARCHAR(8)  NOT NULL,
    target_date   VARCHAR(8)  NOT NULL,
    status        VARCHAR(16) NOT NULL,
    rows_written  BIGINT NOT NULL DEFAULT 0,
    rows_archived BIGINT NOT NULL DEFAULT 0,
    calls         INTEGER NOT NULL DEFAULT 0,
    duration_ms   BIGINT NOT NULL DEFAULT 0,
    error         TEXT NOT NULL DEFAULT '',
    started_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_tdx_ingest_runs_dataset ON tdx_ingest_runs (dataset, target_date DESC);
CREATE INDEX IF NOT EXISTS idx_tdx_ingest_runs_day ON tdx_ingest_runs (target_date, started_at DESC);
