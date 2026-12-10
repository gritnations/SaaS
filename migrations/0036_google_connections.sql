-- 0036: a business's connection to its Google account, and sign-ins that are under way.
--
-- Forward-only. Apply once, after 0035, as the database owner.
--
--     * google_connections: at most one per business. The refresh token is stored encrypted with Fernet; the check
--       on its shape stops a token being written as Google sends it. status turns to 'broken' when Google no longer
--       accepts the token. connected_by is the sign-in account that connected it.
--     * google_sign_ins: one row while someone is on Google's approval page. Only a hash of the state value is
--       stored. The row also holds the PKCE verifier, lasts at most ten minutes, and is deleted when it is used.
--
-- Both are removed with their business. The API role may read, add, change and delete connections, and read, add
-- and delete sign-ins. Nothing here is readable through the public data roles.
--
-- Nothing reads or writes these tables yet.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    CREATE TABLE google_connections (
        business_id             uuid        PRIMARY KEY REFERENCES businesses (id) ON DELETE CASCADE,
        account_email           text        NOT NULL CHECK (length(account_email) BETWEEN 3 AND 254),
        refresh_token_encrypted text        NOT NULL CHECK (
            refresh_token_encrypted LIKE 'gAAAAA%' AND length(refresh_token_encrypted) <= 4096
        ),
        status                  text        NOT NULL DEFAULT 'working' CHECK (status IN ('working', 'broken')),
        connected_by            uuid        NOT NULL,
        connected_at            timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE google_sign_ins (
        state_hash    bytea       PRIMARY KEY CHECK (length(state_hash) = 32),
        business_id   uuid        NOT NULL REFERENCES businesses (id) ON DELETE CASCADE,
        user_id       uuid        NOT NULL,
        code_verifier text        NOT NULL CHECK (code_verifier ~ '^[A-Za-z0-9._~-]{43,128}$'),
        created_at    timestamptz NOT NULL DEFAULT now(),
        expires_at    timestamptz NOT NULL,
        CONSTRAINT google_sign_ins_short_lived CHECK (
            expires_at > created_at AND expires_at <= created_at + interval '10 minutes'
        )
    );

    ALTER TABLE google_connections ENABLE ROW LEVEL SECURITY;
    ALTER TABLE google_sign_ins ENABLE ROW LEVEL SECURITY;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON google_connections, google_sign_ins FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON google_connections, google_sign_ins FROM authenticated;
    END IF;
    GRANT SELECT, INSERT, UPDATE, DELETE ON google_connections TO app_api;
    GRANT SELECT, INSERT, DELETE ON google_sign_ins TO app_api;

    INSERT INTO schema_migrations (version) VALUES ('0036_google_connections');
END
$$;
