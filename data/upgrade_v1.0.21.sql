-- upgrade_v1.0.21.sql：补齐因子作业池（alpha_factor_jobs）与短研究请求池
-- （alpha_research_llm）种子行，并将存量空 tenant_id 的 rd_agent_factors 收敛为 default。
-- 与 backend/shared/db_init.sql Q 节保持一致，幂等可重放（main_oss 启动自动扫描）。
-- ON CONFLICT 仅覆盖 ready（保留 reconciler 维护的 epoch）。

INSERT INTO resource_lease_pools (pool, epoch, ready)
VALUES ('alpha_factor_jobs', 'oss-bootstrap', TRUE),
       ('alpha_research_llm', 'oss-bootstrap', TRUE)
ON CONFLICT (pool) DO UPDATE SET ready = TRUE, updated_at = NOW();

UPDATE rd_agent_factors
SET tenant_id = 'default'
WHERE tenant_id = '';
