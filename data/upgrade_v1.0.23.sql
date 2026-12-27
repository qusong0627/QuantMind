-- upgrade_v1.0.23.sql：模拟实盘任务增加可选备注名 task_name。
-- 与 backend/shared/db_init.sql 第 69 节同 DDL，幂等可重放。

ALTER TABLE simulation_live_tasks
    ADD COLUMN IF NOT EXISTS task_name VARCHAR(64);
