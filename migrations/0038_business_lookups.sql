-- 0038: a private area, and the lookups that find a business when the program does not know it yet.
--
-- Forward-only. Apply once, after 0037, as the database owner.
--
-- Row policies per business (a later step) make the API's role see only the business it has named. Some actions
-- start without a business: the public booking page starts from a web address name, a team invitation from its
-- secret, a payment notice from a checkout. Each function below answers one such question and returns identifiers
-- only, never a row. They live in a private schema that the browser-facing roles cannot use, run with the owner's
-- rights (so they still work once the API's role no longer skips row security) and have a fixed search path, so a
-- caller cannot redirect what they read.
--
-- Nothing calls them yet and no privilege on a table changes. No role may run a function yet: PostgreSQL would
-- otherwise let every role run a new function, so that is revoked, and each function is granted to app_api by the
-- migration that adds its first caller, with the reason written in DATABASE_AUTHORITY.md. app_api may use the
-- schema, which every such grant needs and which exposes nothing on its own.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $migration$
BEGIN
    CREATE SCHEMA app_private;
    REVOKE ALL ON SCHEMA app_private FROM PUBLIC;
    GRANT USAGE ON SCHEMA app_private TO app_api;

    CREATE FUNCTION app_private.business_id_for_slug(p_slug text) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$ SELECT id FROM public.businesses WHERE slug = p_slug $body$;

    CREATE FUNCTION app_private.business_id_for_member(p_slug text, p_user uuid) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$
            SELECT b.id FROM public.businesses b
            JOIN public.business_members m ON m.business_id = b.id
            WHERE b.slug = p_slug AND m.user_id = p_user
        $body$;

    CREATE FUNCTION app_private.business_ids_for_user(p_user uuid) RETURNS SETOF uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$ SELECT business_id FROM public.business_members WHERE user_id = p_user $body$;

    CREATE FUNCTION app_private.business_id_for_invitation(p_token_hash bytea) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$ SELECT business_id FROM public.team_invitations WHERE token_hash = p_token_hash $body$;

    CREATE FUNCTION app_private.business_id_for_payment_account(p_account text) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$ SELECT id FROM public.businesses WHERE payment_account_id = p_account $body$;

    CREATE FUNCTION app_private.business_id_for_booking(p_booking uuid) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$ SELECT business_id FROM public.bookings WHERE id = p_booking $body$;

    CREATE FUNCTION app_private.business_id_for_booking_reference(p_reference text) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$ SELECT business_id FROM public.bookings WHERE reference = p_reference $body$;

    CREATE FUNCTION app_private.business_id_for_checkout(p_checkout text) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$ SELECT business_id FROM public.bookings WHERE checkout_id = p_checkout $body$;

    CREATE FUNCTION app_private.business_id_for_payment(p_payment text, p_account text) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$
            SELECT b.business_id FROM public.bookings b
            JOIN public.businesses z ON z.id = b.business_id
            WHERE b.payment_id = p_payment AND z.payment_account_id = p_account
        $body$;

    CREATE FUNCTION app_private.all_business_ids() RETURNS SETOF uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$ SELECT id FROM public.businesses $body$;

    CREATE FUNCTION app_private.google_account_in_use(p_email text) RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = ''
        AS $body$ SELECT EXISTS (SELECT 1 FROM public.google_connections WHERE lower(account_email) = lower(p_email)) $body$;

    REVOKE ALL ON ALL FUNCTIONS IN SCHEMA app_private FROM PUBLIC;

    INSERT INTO schema_migrations (version) VALUES ('0038_business_lookups');
END
$migration$;
