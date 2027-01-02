-- 0042: one business per Google account (keyed by verified Google sub), with persisted revocation reservations
-- and a durable revocation boundary so disconnecting or replacing an account never releases it to another business
-- or an overlapping sign-in before Google confirms revocation.
--
-- Forward-only. Apply once, after 0041, as the database owner.

DO $migration$
DECLARE
    other text;
BEGIN
    IF EXISTS (SELECT 1 FROM google_connections) THEN
        RAISE EXCEPTION '0042 requires no pre-existing google_connections without account_sub; disconnect existing accounts before upgrading';
    END IF;

    ALTER TABLE google_connections
        ADD COLUMN account_sub text NOT NULL CHECK (
            account_sub = btrim(account_sub) AND length(account_sub) BETWEEN 1 AND 255
        );
    CREATE UNIQUE INDEX google_connections_account_sub_key ON google_connections (account_sub);

    CREATE TABLE google_account_claims (
        account_sub             text        PRIMARY KEY CHECK (
            account_sub = btrim(account_sub) AND length(account_sub) BETWEEN 1 AND 255
        ),
        business_id             uuid        NOT NULL REFERENCES businesses (id) ON DELETE CASCADE,
        state                   text        NOT NULL CHECK (state IN ('active', 'revoking', 'revoked')),
        operation_id            uuid,
        refresh_token_encrypted text,
        revoked_at              timestamptz,
        updated_at              timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT google_account_claims_revoking_has_op CHECK ((state = 'revoking') = (operation_id IS NOT NULL)),
        CONSTRAINT google_account_claims_revoking_has_token CHECK (
            (state = 'revoking') = (refresh_token_encrypted IS NOT NULL)
        ),
        CONSTRAINT google_account_claims_revoked_has_time CHECK ((state = 'revoked') = (revoked_at IS NOT NULL))
    );
    CREATE INDEX google_account_claims_business_idx ON google_account_claims (business_id);
    CREATE UNIQUE INDEX google_account_claims_one_active_per_business
        ON google_account_claims (business_id) WHERE state = 'active';

    ALTER TABLE google_account_claims ENABLE ROW LEVEL SECURITY;
    REVOKE ALL ON google_account_claims FROM PUBLIC;
    FOR other IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role') LOOP
        EXECUTE format('REVOKE ALL ON google_account_claims FROM %I', other);
    END LOOP;
    GRANT SELECT, INSERT, UPDATE, DELETE ON google_account_claims TO app_api;

    CREATE FUNCTION app_private.claim_google_account(
        p_account_sub text,
        p_business_id uuid,
        p_sign_in_started_at timestamptz
    ) RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = ''
    AS $fn$
    DECLARE
        current_biz uuid;
        existing    record;
    BEGIN
        current_biz := NULLIF(current_setting('app.business_id', true), '')::uuid;
        IF current_biz IS NULL OR p_business_id IS NULL OR current_biz <> p_business_id THEN
            RETURN 'denied';
        END IF;
        IF p_account_sub IS NULL OR p_account_sub <> btrim(p_account_sub)
           OR length(p_account_sub) NOT BETWEEN 1 AND 255 OR p_sign_in_started_at IS NULL THEN
            RETURN 'invalid';
        END IF;

        SELECT business_id, state, revoked_at INTO existing
        FROM public.google_account_claims
        WHERE account_sub = p_account_sub
        FOR UPDATE;

        IF NOT FOUND THEN
            INSERT INTO public.google_account_claims (account_sub, business_id, state)
            VALUES (p_account_sub, p_business_id, 'active');
            RETURN 'claimed';
        END IF;

        IF existing.state = 'active' AND existing.business_id = p_business_id THEN
            UPDATE public.google_account_claims
            SET updated_at = now()
            WHERE account_sub = p_account_sub;
            RETURN 'claimed';
        END IF;

        IF existing.state = 'revoked' THEN
            IF p_sign_in_started_at <= existing.revoked_at THEN
                RETURN 'reauthorize';
            END IF;
            UPDATE public.google_account_claims
            SET business_id = p_business_id,
                state = 'active',
                operation_id = NULL,
                refresh_token_encrypted = NULL,
                revoked_at = NULL,
                updated_at = now()
            WHERE account_sub = p_account_sub;
            RETURN 'claimed';
        END IF;

        RETURN 'conflict';
    EXCEPTION
        WHEN unique_violation THEN
            RETURN 'conflict';
    END;
    $fn$;

    REVOKE ALL ON FUNCTION app_private.claim_google_account(text, uuid, timestamptz) FROM PUBLIC;
    FOR other IN SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role') LOOP
        EXECUTE format('REVOKE ALL ON FUNCTION app_private.claim_google_account(text, uuid, timestamptz) FROM %I', other);
    END LOOP;
    GRANT EXECUTE ON FUNCTION app_private.claim_google_account(text, uuid, timestamptz) TO app_api;

    INSERT INTO schema_migrations (version) VALUES ('0042_google_account_unique');
END
$migration$;
