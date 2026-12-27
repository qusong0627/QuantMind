-- upgrade_v1.0.22: 个人中心策略收藏列
-- 2026-12-21
--
-- 旧库缺 strategies.is_favorite 时，收藏写入会静默失败（后端探测到缺列返回 404）。
-- 幂等补列，保证源码/数据库一致。

BEGIN;

ALTER TABLE strategies
    ADD COLUMN IF NOT EXISTS is_favorite BOOLEAN NOT NULL DEFAULT FALSE;

COMMIT;
