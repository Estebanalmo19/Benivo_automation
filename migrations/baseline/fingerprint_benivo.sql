-- READ-ONLY fingerprint of the benivo (UAT) schema: row counts, content
-- hashes, sequence positions and a structure hash. Prints hashes only --
-- never row contents. Run before and after provisioning benivo_prod (with
-- the UAT automation paused) and diff the outputs: they must be identical.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;

SELECT 'candidates' AS object, count(*) AS row_count, md5(coalesce(string_agg(t::text, '|' ORDER BY t.id), '')) AS hash
FROM benivo.candidates t
UNION ALL
SELECT 'post_log', count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY t.id), ''))
FROM benivo.post_log t
UNION ALL
SELECT 'scope_history', count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY t.application_eid), ''))
FROM benivo.scope_history t
UNION ALL
SELECT '_schema_migrations', count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY t.filename), ''))
FROM benivo._schema_migrations t
UNION ALL
SELECT 'candidates_id_seq', last_value, is_called::text FROM benivo.candidates_id_seq
UNION ALL
SELECT 'post_log_id_seq', last_value, is_called::text FROM benivo.post_log_id_seq
UNION ALL
SELECT 'structure', count(*), md5(string_agg(def, '|' ORDER BY def))
FROM (
    SELECT format('%s.%s %s %s %s', c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                  pg_get_expr(d.adbin, d.adrelid)) AS def
    FROM pg_attribute a
    JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
    LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE n.nspname = 'benivo' AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
    UNION ALL
    SELECT pg_get_constraintdef(con.oid) FROM pg_constraint con JOIN pg_namespace n ON n.oid = con.connamespace WHERE n.nspname = 'benivo'
    UNION ALL
    SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'benivo'
    UNION ALL
    SELECT pg_get_triggerdef(tg.oid) FROM pg_trigger tg JOIN pg_class c ON c.oid = tg.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'benivo' AND NOT tg.tgisinternal
    UNION ALL
    SELECT md5(p.prosrc) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'benivo'
) s;

ROLLBACK;
