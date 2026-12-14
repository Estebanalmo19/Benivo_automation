-- READ-ONLY verification after benivo_prod_baseline.sql: every query must
-- return zero rows except the summary at the end.
BEGIN TRANSACTION READ ONLY;

-- 1. Column differences (name, type, nullability, default with schema normalised).
WITH cols AS (
    SELECT table_schema, table_name, column_name, data_type, character_maximum_length, is_nullable,
           replace(coalesce(column_default, ''), table_schema || '.', '') AS column_default
    FROM information_schema.columns
    WHERE table_schema IN ('benivo', 'benivo_prod')
)
(SELECT 'only in benivo' AS diff, table_name, column_name FROM (
    SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, column_default FROM cols WHERE table_schema = 'benivo'
    EXCEPT
    SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, column_default FROM cols WHERE table_schema = 'benivo_prod') a)
UNION ALL
(SELECT 'only in benivo_prod', table_name, column_name FROM (
    SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, column_default FROM cols WHERE table_schema = 'benivo_prod'
    EXCEPT
    SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, column_default FROM cols WHERE table_schema = 'benivo') b);

-- 2. Constraint, index, trigger and function differences (definitions with schema normalised).
--    Expected: index ux_benivo_post_terminal_application_action once per
--    side -- equivalent predicate, different deparse (see
--    docs/PRODUCTION_SCHEMA_ISOLATION.md). Any other row is a real difference.
WITH defs AS (
    SELECT n.nspname AS schema, 'constraint' AS kind, t.relname || '.' || con.conname AS name,
           replace(pg_get_constraintdef(con.oid), n.nspname || '.', '') AS def
    FROM pg_constraint con JOIN pg_class t ON t.oid = con.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname IN ('benivo', 'benivo_prod')
    UNION ALL
    SELECT n.nspname, 'index', c.relname, replace(pg_get_indexdef(c.oid), n.nspname || '.', '')
    FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname IN ('benivo', 'benivo_prod')
    UNION ALL
    SELECT n.nspname, 'trigger', tg.tgname, replace(pg_get_triggerdef(tg.oid), n.nspname || '.', '')
    FROM pg_trigger tg JOIN pg_class t ON t.oid = tg.tgrelid JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname IN ('benivo', 'benivo_prod') AND NOT tg.tgisinternal
    UNION ALL
    SELECT n.nspname, 'function', p.proname, md5(replace(p.prosrc, n.nspname || '.', ''))
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname IN ('benivo', 'benivo_prod')
)
(SELECT 'only in benivo' AS diff, kind, name FROM (SELECT kind, name, def FROM defs WHERE schema = 'benivo'
    EXCEPT SELECT kind, name, def FROM defs WHERE schema = 'benivo_prod') a)
UNION ALL
(SELECT 'only in benivo_prod', kind, name FROM (SELECT kind, name, def FROM defs WHERE schema = 'benivo_prod'
    EXCEPT SELECT kind, name, def FROM defs WHERE schema = 'benivo') b);

-- 3. Independence: no benivo_prod object may depend on a benivo object
--    (column defaults -> sequences, triggers -> functions).
SELECT d.classid::regclass AS catalog, d.objid, d.refobjid
FROM pg_depend d
WHERE d.refclassid = 'pg_class'::regclass
  AND d.refobjid IN (SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'benivo')
  AND d.objid IN (
      SELECT ad.oid FROM pg_attrdef ad JOIN pg_class c ON c.oid = ad.adrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'benivo_prod'
  );
SELECT tg.tgname FROM pg_trigger tg
JOIN pg_class t ON t.oid = tg.tgrelid JOIN pg_namespace tn ON tn.oid = t.relnamespace
JOIN pg_proc p ON p.oid = tg.tgfoid JOIN pg_namespace pn ON pn.oid = p.pronamespace
WHERE tn.nspname = 'benivo_prod' AND pn.nspname <> 'benivo_prod';

-- 4. Summary: migration history matches, Production data is empty, sequences fresh.
SELECT
    (SELECT count(*) FROM benivo._schema_migrations) AS uat_migrations,
    (SELECT count(*) FROM benivo_prod._schema_migrations) AS prod_migrations,
    (SELECT count(*) FROM (SELECT filename FROM benivo._schema_migrations
                           EXCEPT SELECT filename FROM benivo_prod._schema_migrations) x) AS migrations_missing_in_prod,
    (SELECT count(*) FROM benivo_prod.candidates) AS prod_candidates,
    (SELECT count(*) FROM benivo_prod.post_log) AS prod_post_log,
    (SELECT count(*) FROM benivo_prod.scope_history) AS prod_scope_history,
    (SELECT last_value FROM benivo_prod.candidates_id_seq) AS prod_candidates_seq,
    (SELECT is_called FROM benivo_prod.candidates_id_seq) AS prod_candidates_seq_used;

ROLLBACK;
