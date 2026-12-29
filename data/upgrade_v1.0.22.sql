-- upgrade_v1.0.22.sql：模拟实盘多任务。账本/撮合对象增加 task_id，
-- 存量回填 legacy；simulation_accounts 唯一约束改为 (tenant, user, task_id)。
-- 与 backend/shared/db_init.sql 第 69 节同 DDL，幂等可重放。

CREATE TABLE IF NOT EXISTS simulation_live_tasks (
    task_id           VARCHAR(64) NOT NULL,
    tenant_id         VARCHAR(64) NOT NULL DEFAULT 'default',
    user_id           VARCHAR(64) NOT NULL,
    model_id          VARCHAR(128),
    strategy_id       VARCHAR(96) NOT NULL,
    strategy_name     VARCHAR(255),
    account_id        VARCHAR(128) NOT NULL,
    status            VARCHAR(32) NOT NULL DEFAULT 'running',
    live_trade_config JSONB NOT NULL DEFAULT '{}'::jsonb,
    execution_config  JSONB NOT NULL DEFAULT '{}'::jsonb,
    initial_capital   FLOAT NOT NULL DEFAULT 1000000,
    started_at        TIMESTAMPTZ,
    stopped_at        TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, user_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_sim_live_tasks_owner_status
    ON simulation_live_tasks (tenant_id, user_id, status);

ALTER TABLE simulation_accounts ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE simulation_accounts ADD COLUMN IF NOT EXISTS model_id VARCHAR(128);
ALTER TABLE simulation_accounts ADD COLUMN IF NOT EXISTS strategy_id VARCHAR(96);
ALTER TABLE simulation_accounts ALTER COLUMN account_id TYPE VARCHAR(128);

DROP INDEX IF EXISTS idx_simulation_accounts_tenant_user;
CREATE UNIQUE INDEX IF NOT EXISTS idx_simulation_accounts_tenant_user_task
    ON simulation_accounts (tenant_id, user_id, task_id);

ALTER TABLE simulation_account_daily ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE simulation_account_daily ALTER COLUMN account_id TYPE VARCHAR(128);

ALTER TABLE simulation_cash_ledger ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE simulation_cash_ledger ALTER COLUMN account_id TYPE VARCHAR(128);

ALTER TABLE simulation_position_lots ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE simulation_position_lots ALTER COLUMN account_id TYPE VARCHAR(128);

ALTER TABLE simulation_position_daily ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE simulation_position_daily ALTER COLUMN account_id TYPE VARCHAR(128);

ALTER TABLE sim_orders ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE sim_orders ADD COLUMN IF NOT EXISTS account_id VARCHAR(128);
ALTER TABLE sim_orders ADD COLUMN IF NOT EXISTS model_id VARCHAR(128);
ALTER TABLE sim_orders ADD COLUMN IF NOT EXISTS strategy_key VARCHAR(96);

ALTER TABLE sim_trades ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE sim_trades ADD COLUMN IF NOT EXISTS account_id VARCHAR(128);
ALTER TABLE sim_trades ADD COLUMN IF NOT EXISTS model_id VARCHAR(128);
ALTER TABLE sim_trades ADD COLUMN IF NOT EXISTS strategy_key VARCHAR(96);

ALTER TABLE simulation_orders ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE simulation_orders ADD COLUMN IF NOT EXISTS model_id VARCHAR(128);

ALTER TABLE simulation_fills ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE simulation_fills ADD COLUMN IF NOT EXISTS model_id VARCHAR(128);

ALTER TABLE simulation_fund_snapshots ADD COLUMN IF NOT EXISTS task_id VARCHAR(64) NOT NULL DEFAULT 'legacy';
ALTER TABLE simulation_fund_snapshots DROP CONSTRAINT IF EXISTS simulation_fund_snapshots_tenant_id_user_id_snapshot_date_key;
ALTER TABLE simulation_fund_snapshots DROP CONSTRAINT IF EXISTS uq_simulation_fund_snapshots_scope_date;
CREATE UNIQUE INDEX IF NOT EXISTS uq_simulation_fund_snapshots_task_date
    ON simulation_fund_snapshots (tenant_id, user_id, task_id, snapshot_date);

UPDATE simulation_accounts SET task_id = 'legacy' WHERE task_id IS NULL OR task_id = '';
UPDATE simulation_cash_ledger SET task_id = 'legacy' WHERE task_id IS NULL OR task_id = '';
UPDATE simulation_position_lots SET task_id = 'legacy' WHERE task_id IS NULL OR task_id = '';
UPDATE sim_orders SET task_id = 'legacy' WHERE task_id IS NULL OR task_id = '';
UPDATE sim_trades SET task_id = 'legacy' WHERE task_id IS NULL OR task_id = '';
UPDATE simulation_fund_snapshots SET task_id = 'legacy' WHERE task_id IS NULL OR task_id = '';

UPDATE sim_orders
SET account_id = 'sim:' || tenant_id || ':' || user_id::text
WHERE account_id IS NULL OR account_id = '';
UPDATE sim_trades
SET account_id = 'sim:' || tenant_id || ':' || user_id::text
WHERE account_id IS NULL OR account_id = '';
