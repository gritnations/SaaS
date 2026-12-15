-- 0039: let the API's role run the four lookups that the signed-in screens, sign-up and invitation links call.
--
-- Forward-only. Apply once, after 0038, as the database owner.
--
-- Migration 0038 created the private lookups and granted none of them. Each is granted by the migration that adds
-- its first caller, and the reason is written in DATABASE_AUTHORITY.md. These four are called by the program now:
--
--     * business_id_for_member: the owner, billing and payment screens find the business a signed-in member
--       belongs to.
--     * business_ids_for_user: the business list, and the sign-up check that an account has no business yet.
--     * business_id_for_invitation: invitation preview and accept route a link to its business. It routes; it does
--       not decide whether acceptance is allowed.
--     * business_id_for_slug: sign-up finds a free web address name, which is unique across every business.
--
-- Not granted, and not called: the list of every business (for background jobs, which need a login of their own),
-- the Google account check, and the lookups for the public booking pages and payment notices.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $migration$
BEGIN
    GRANT EXECUTE ON FUNCTION
        app_private.business_id_for_member(text, uuid),
        app_private.business_ids_for_user(uuid),
        app_private.business_id_for_invitation(bytea),
        app_private.business_id_for_slug(text)
    TO app_api;

    INSERT INTO schema_migrations (version) VALUES ('0039_grant_signed_in_lookups');
END
$migration$;
