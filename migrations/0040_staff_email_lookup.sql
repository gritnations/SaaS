-- 0040: one private lookup, for the staff invitation address check, and the right for the API's role to run it.
--
-- Forward-only. Apply once, after 0039, as the database owner. Apply it before the program that calls it is deployed.
--
-- Inviting staff refuses an address that is already linked to any business: a business owner's sign-in address, an
-- accepted invitation, or a pending invitation that has not run out. That question reads across every business. Once
-- the API's role no longer skips row security it sees only the business it has named, so the question needs a lookup.
--
--     * staff_email_in_use: answers true or false and nothing else. It never says which business, or why. The address
--       must already be in the stored form: lower case, no white space, 3 to 254 characters. For anything else,
--       including no address, the answer is null, which is no decision; the caller must refuse on null.
--
-- It does not decide who may ask. The program asks only after it has checked that the account owns the business. It
-- is a check, not a uniqueness rule: two businesses that invite one address at the same moment can both pass it.
--
-- Like the lookups of 0038 it runs with the owner's rights and an empty search path. PostgreSQL, or a default
-- privilege of the hosting provider, may let other roles run a new function, so that is taken away by name. No
-- privilege on a table changes.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $migration$
DECLARE
    other text;
BEGIN
    CREATE FUNCTION app_private.staff_email_in_use(p_email text) RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$
            SELECT CASE
                WHEN p_email IS NULL
                    OR length(p_email) NOT BETWEEN 3 AND 254
                    OR p_email <> lower(p_email)
                    OR p_email ~ '\s' THEN NULL
                ELSE EXISTS (SELECT 1 FROM public.businesses WHERE lower(account_email) = p_email)
                    OR EXISTS (
                        SELECT 1 FROM public.team_invitations
                        WHERE email = p_email
                            AND (status = 'accepted' OR (status = 'pending' AND expires_at > now()))
                    )
            END
        $body$;

    REVOKE ALL ON FUNCTION app_private.staff_email_in_use(text) FROM PUBLIC;
    FOR other IN
        SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role')
    LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION app_private.staff_email_in_use(text) FROM %I', other);
    END LOOP;
    GRANT EXECUTE ON FUNCTION app_private.staff_email_in_use(text) TO app_api;

    INSERT INTO schema_migrations (version) VALUES ('0040_staff_email_lookup');
END
$migration$;
