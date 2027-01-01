-- 修复因子代码修订触发器，为存量因子的当前代码补齐遗漏修订。
-- 历史修订及作业快照保持原样。重复运行只补当前代码与最新修订不一致的行。
BEGIN;

-- 和因子写入串行，避免回填与触发器同时分配一个修订号。
LOCK TABLE rd_agent_factors IN SHARE ROW EXCLUSIVE MODE;

CREATE OR REPLACE FUNCTION capture_rd_agent_factor_revision()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
DECLARE next_revision BIGINT;
BEGIN
    IF NEW.factor_code IS NULL OR btrim(NEW.factor_code) = '' THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.factor_code IS NOT DISTINCT FROM OLD.factor_code THEN
        RETURN NEW;
    END IF;
    IF NEW.tenant_id IS NULL OR btrim(NEW.tenant_id) = ''
       OR NEW.user_id IS NULL OR btrim(NEW.user_id) = '' THEN
        RAISE EXCEPTION 'factor source revisions require tenant and user ownership';
    END IF;
    SELECT COALESCE(MAX(revision_no),0) + 1 INTO next_revision
    FROM rd_agent_factor_revisions
    WHERE tenant_id=NEW.tenant_id AND user_id=NEW.user_id
      AND factor_id=NEW.factor_id;
    INSERT INTO rd_agent_factor_revisions
        (tenant_id,user_id,factor_id,revision_no,factor_name,factor_code,factor_formulation)
    VALUES
        (NEW.tenant_id,NEW.user_id,NEW.factor_id,next_revision,NEW.factor_name,
         NEW.factor_code,NEW.factor_formulation);
    RETURN NEW;
END
$function$;

INSERT INTO rd_agent_factor_revisions
    (tenant_id, user_id, factor_id, revision_no, factor_name, factor_code, factor_formulation)
SELECT f.tenant_id, f.user_id, f.factor_id, COALESCE(latest.revision_no, 0) + 1,
       f.factor_name, f.factor_code, f.factor_formulation
FROM rd_agent_factors AS f
LEFT JOIN LATERAL (
    SELECT r.revision_no, r.factor_code
    FROM rd_agent_factor_revisions AS r
    WHERE r.tenant_id = f.tenant_id AND r.user_id = f.user_id AND r.factor_id = f.factor_id
    ORDER BY r.revision_no DESC
    LIMIT 1
) AS latest ON true
WHERE btrim(f.tenant_id) <> ''
  AND btrim(f.user_id) <> ''
  AND btrim(f.factor_code) <> ''
  AND f.factor_code IS DISTINCT FROM latest.factor_code;

COMMIT;
