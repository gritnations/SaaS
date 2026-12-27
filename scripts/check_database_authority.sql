-- What the database roles may actually do. Reads only; compare the results with DATABASE_AUTHORITY.md.
-- Read from the system catalogs: the information_schema grant views leave out some grants, depending on who asks.
-- Roles covered: app_api, refund_ops, app_refunds, anon, authenticated and service_role where they exist, and PUBLIC
-- for grants.

BEGIN TRANSACTION READ ONLY;

-- 1. The API role's own attributes.
SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolinherit, rolbypassrls
FROM pg_roles
WHERE rolname = 'app_api';

-- 2. Every membership these roles take part in, with what each one allows. NOINHERIT on a role changes only
--    memberships granted afterwards, so the flags here are what counts.
SELECT g.rolname AS role, u.rolname AS member, b.rolname AS granted_by, m.admin_option, m.inherit_option, m.set_option
FROM pg_auth_members m
JOIN pg_roles g ON g.oid = m.roleid
JOIN pg_roles u ON u.oid = m.member
JOIN pg_roles b ON b.oid = m.grantor
WHERE g.rolname IN ('app_api', 'refund_ops', 'app_refunds', 'anon', 'authenticated', 'service_role')
   OR u.rolname IN ('app_api', 'refund_ops', 'app_refunds', 'anon', 'authenticated', 'service_role')
ORDER BY g.rolname, u.rolname, b.rolname;

-- 3. Roles the API role could switch to, directly or through another role (expected: none).
SELECT rolname AS can_switch_to
FROM pg_roles
WHERE rolname <> 'app_api' AND pg_has_role('app_api', oid, 'SET');

-- 4. Objects the API role owns (expected: 0).
SELECT count(*) AS objects_owned
FROM pg_shdepend
WHERE refclassid = 'pg_authid'::regclass AND refobjid = 'app_api'::regrole AND deptype = 'o';

-- 5. Every grant written on a table, view or column. column_name is empty for a grant on the whole table.
WITH grants AS (
    SELECT c.relname AS table_name, NULL::name AS column_name, a.grantee, a.privilege_type, a.is_grantable
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN LATERAL aclexplode(c.relacl) a
    WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
    UNION ALL
    SELECT c.relname, t.attname, a.grantee, a.privilege_type, a.is_grantable
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_attribute t ON t.attrelid = c.oid AND NOT t.attisdropped
    CROSS JOIN LATERAL aclexplode(t.attacl) a
    WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
)
SELECT COALESCE(r.rolname, 'PUBLIC') AS grantee, g.table_name, g.column_name,
       string_agg(
           g.privilege_type || CASE WHEN g.is_grantable THEN ' (may grant it on)' ELSE '' END,
           ', ' ORDER BY g.privilege_type
       ) AS privileges
FROM grants g
LEFT JOIN pg_roles r ON r.oid = g.grantee
WHERE g.grantee = 0 OR r.rolname IN ('app_api', 'refund_ops', 'app_refunds', 'anon', 'authenticated', 'service_role')
GROUP BY 1, 2, 3
ORDER BY 1, 2, 3 NULLS FIRST;

-- 6. What each role can actually write, counting grants to PUBLIC and inherited memberships. Memberships that only
--    allow switching are in section 2.
SELECT r.rolname AS role, c.relname AS table_name,
       concat_ws(
           ', ',
           CASE WHEN has_table_privilege(r.oid, c.oid, 'INSERT') THEN 'INSERT' END,
           CASE WHEN has_table_privilege(r.oid, c.oid, 'UPDATE') THEN 'UPDATE' END,
           CASE WHEN has_table_privilege(r.oid, c.oid, 'DELETE') THEN 'DELETE' END,
           CASE WHEN has_table_privilege(r.oid, c.oid, 'TRUNCATE') THEN 'TRUNCATE' END
       ) AS whole_table,
       (
           SELECT string_agg(t.attname, ', ' ORDER BY t.attname)
           FROM pg_attribute t
           WHERE t.attrelid = c.oid AND t.attnum > 0 AND NOT t.attisdropped
             AND has_column_privilege(r.oid, c.oid, t.attnum, 'INSERT')
             AND NOT has_table_privilege(r.oid, c.oid, 'INSERT')
       ) AS insert_on_columns_only,
       (
           SELECT string_agg(t.attname, ', ' ORDER BY t.attname)
           FROM pg_attribute t
           WHERE t.attrelid = c.oid AND t.attnum > 0 AND NOT t.attisdropped
             AND has_column_privilege(r.oid, c.oid, t.attnum, 'UPDATE')
             AND NOT has_table_privilege(r.oid, c.oid, 'UPDATE')
       ) AS update_on_columns_only
FROM pg_roles r
CROSS JOIN pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE r.rolname IN ('app_api', 'refund_ops', 'app_refunds', 'anon', 'authenticated', 'service_role')
  AND n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND (has_any_column_privilege(r.oid, c.oid, 'INSERT, UPDATE') OR has_table_privilege(r.oid, c.oid, 'DELETE, TRUNCATE'))
ORDER BY r.rolname, c.relname;

-- 7. Row-level security and how many policies each table has.
SELECT c.relname AS table_name, c.relrowsecurity AS row_security, count(p.oid) AS policies
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_policy p ON p.polrelid = c.oid
WHERE n.nspname = 'public' AND c.relkind = 'r'
GROUP BY c.relname, c.relrowsecurity
ORDER BY c.relname;

ROLLBACK;
