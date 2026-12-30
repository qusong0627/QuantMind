-- upgrade_v1.0.22.sql：移除系统内置策略「动态股票池TOPK策略」（dynamic_universe_topk）
-- 与「动态风控TOPK策略」（dynamic_risk_topk）的存量系统同步副本。
-- 幂等可重放（main_oss 启动自动扫描 + deploy/update.sh 去重执行）。
-- 仅删除带 SystemSync 或 template:* 标签的系统副本，不误删用户自建策略。

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public'
          AND table_name = 'strategies'
    ) THEN
        DELETE FROM strategies
        WHERE (
            strategy_type IN ('dynamic_universe_topk', 'dynamic_risk_topk')
            OR tags && ARRAY['template:dynamic_universe_topk', 'template:dynamic_risk_topk']
        )
        AND tags && ARRAY['SystemSync', 'template:dynamic_universe_topk', 'template:dynamic_risk_topk'];
    END IF;
END $$;
