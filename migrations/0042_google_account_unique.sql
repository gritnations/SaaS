-- 0042: one business per Google account, with persisted revocation reservations so disconnecting or replacing
-- an account never releases it to another business (or a racing reconnect) before Google confirms revocation.
--
-- Forward-only. Apply once, after 0041, as the database owner.

DO $migration$
DECLARE
    other text;
BEGIN
    IF EXISTS (
        SELECT 1 FROM google_connections GROUP BY lower(btrim(account_email)) HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION '0042 requires at most one business per Google account; resolve duplicate google_connections before upgrading';
    END IF;

    CREATE UNIQUE INDEX google_connections_account_email_key ON google_connections (lower(account_email));

    CREATE TABLE google_account_claims (
        account_email_lower     text        PRIMARY KEY CHECK (
            account_email_lower = lower(btrim(account_email_lower)) AND length(account_email_lower) BETWEEN 3 AND 254
        ),
        business_id             uuid        NOT NULL REFERENCES businesses (id) ON DELETE CASCADE,
        state                   text        NOT NULL CHECK (state IN ('active', 'revoking')),
        operation_id            uuid,
        refresh_token_encrypted text,
        updated_at              timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT google_account_claims_revoking_has_op CHECK ((state = 'revoking') = (operation_id IS NOT NULL)),
        CONSTRAINT google_account_claims_revoking_has_token CHECK (
            (state = 'revoking') = (refresh_token_encrypted IS NOT NULL)
        )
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

    INSERT INTO google_account_claims (account_email_lower, business_id, state)
        SELECT lower(btrim(account_email)), business_id, 'active' FROM google_connections;

    INSERT INTO schema_migrations (version) VALUES ('0042_google_account_unique');
END
$migration$;
