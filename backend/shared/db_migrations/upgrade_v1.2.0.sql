-- upgrade_v1.2.0: 评估治理（P2-2/P2-3）与评分校准
--
-- 纪律：全部幂等（CREATE IF NOT EXISTS / ADD COLUMN IF NOT EXISTS /
-- CREATE OR REPLACE / DROP TRIGGER IF EXISTS + CREATE TRIGGER）；
-- 不出现 DROP TABLE / TRUNCATE / DELETE / DROP COLUMN。
-- eval_scores 只加列，历史行保持原样（读取侧缺字段给 null）。

-- 1) eval_scores：动作与口径版本（写入时由 save_eval_score 统一填）
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS policy_version VARCHAR(32);
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS action VARCHAR(16);
ALTER TABLE eval_scores ADD COLUMN IF NOT EXISTS action_reason JSONB NOT NULL DEFAULT '{}'::jsonb;

CREATE INDEX IF NOT EXISTS idx_eval_scores_action
    ON eval_scores (object_type, action, snapshot_date DESC);

-- 2) 评分校准：分数桶 → 后续实现收益（P2-2）
CREATE TABLE IF NOT EXISTS eval_calibration (
    id              BIGSERIAL PRIMARY KEY,
    object_type     VARCHAR(32) NOT NULL,
    object_id       VARCHAR(128) NOT NULL,
    as_of           DATE        NOT NULL,
    window_days     INTEGER     NOT NULL DEFAULT 60,
    score_bucket    VARCHAR(16) NOT NULL,
    n_objects       INTEGER     NOT NULL DEFAULT 0,
    mean_forward    DOUBLE PRECISION,
    hit_rate        DOUBLE PRECISION,
    spearman        DOUBLE PRECISION,
    monotonic       BOOLEAN,
    detail          JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (object_type, object_id, as_of, window_days, score_bucket)
);

CREATE INDEX IF NOT EXISTS idx_eval_calibration_asof
    ON eval_calibration (as_of DESC, object_type);

-- 3) 治理对象（P2-3）：风险分级/状态/审批/年审/急停
CREATE TABLE IF NOT EXISTS eval_governance_objects (
    object_type     VARCHAR(32) NOT NULL,
    object_id       VARCHAR(128) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    risk_tier       VARCHAR(8) NOT NULL DEFAULT 'T2'
                    CHECK (risk_tier IN ('T1', 'T2', 'T3')),
    status          VARCHAR(24) NOT NULL DEFAULT 'draft'
                    CHECK (status IN ('draft', 'validated', 'approved', 'production',
                                      'de_risked', 'review_due', 'retired')),
    owner           VARCHAR(128),
    validator       VARCHAR(128),
    approved_by     VARCHAR(128),
    approved_at     TIMESTAMPTZ,
    next_review_at  DATE,
    kill_switch     BOOLEAN NOT NULL DEFAULT FALSE,
    change_seq      INTEGER NOT NULL DEFAULT 1,
    note            TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (object_type, object_id, tenant_id)
);

CREATE INDEX IF NOT EXISTS idx_eval_governance_status
    ON eval_governance_objects (status, risk_tier, next_review_at);

-- 4) 治理事件：append-only（触发器禁止 UPDATE/DELETE）
CREATE TABLE IF NOT EXISTS eval_governance_events (
    event_id        BIGSERIAL PRIMARY KEY,
    object_type     VARCHAR(32) NOT NULL,
    object_id       VARCHAR(128) NOT NULL,
    tenant_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    event_type      VARCHAR(48) NOT NULL,
    from_status     VARCHAR(24),
    to_status       VARCHAR(24),
    actor           VARCHAR(128) NOT NULL,
    reason          TEXT,
    payload         JSONB NOT NULL DEFAULT '{}'::jsonb,
    at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_eval_governance_events_object
    ON eval_governance_events (object_type, object_id, at DESC);

CREATE OR REPLACE FUNCTION eval_governance_events_append_only() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' OR TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'eval_governance_events is append-only';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_eval_governance_events_append_only
    ON eval_governance_events;
CREATE TRIGGER trg_eval_governance_events_append_only
    BEFORE UPDATE OR DELETE ON eval_governance_events
    FOR EACH ROW EXECUTE FUNCTION eval_governance_events_append_only();
