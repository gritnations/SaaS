-- What the database roles may actually do. Reads only; compare the results with DATABASE_AUTHORITY.md.

BEGIN TRANSACTION READ ONLY;

-- 1. The API role's own attributes.
SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolinherit, rolbypassrls
FROM pg_roles
WHERE rolname = 'app_api';

-- 2. Roles the API role could switch to (expected: none).
SELECT rolname AS can_switch_to
FROM pg_roles
WHERE rolname <> 'app_api' AND pg_has_role('app_api', oid, 'SET');

-- 3. Objects the API role owns (expected: 0).
SELECT count(*) AS objects_owned
FROM pg_shdepend
WHERE refclassid = 'pg_authid'::regclass AND refobjid = 'app_api'::regrole AND deptype = 'o';

-- 4. Table privileges of the API role and the public roles.
SELECT grantee, table_name, string_agg(privilege_type, ', ' ORDER BY privilege_type) AS privileges
FROM information_schema.role_table_grants
WHERE table_schema = 'public' AND grantee IN ('app_api', 'anon', 'authenticated', 'PUBLIC', 'service_role')
GROUP BY grantee, table_name
ORDER BY grantee, table_name;

-- 5. Columns the API role may update where it has no update on the whole table.
SELECT c.table_name, string_agg(c.column_name, ', ' ORDER BY c.column_name) AS columns_it_may_update
FROM information_schema.columns c
WHERE c.table_schema = 'public'
  AND has_column_privilege('app_api', format('public.%I', c.table_name), c.column_name, 'UPDATE')
  AND NOT has_table_privilege('app_api', format('public.%I', c.table_name), 'UPDATE')
GROUP BY c.table_name
ORDER BY c.table_name;

-- 6. Row-level security and how many policies each table has.
SELECT c.relname AS table_name, c.relrowsecurity AS row_security, count(p.oid) AS policies
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_policy p ON p.polrelid = c.oid
WHERE n.nspname = 'public' AND c.relkind = 'r'
GROUP BY c.relname, c.relrowsecurity
ORDER BY c.relname;

ROLLBACK;
