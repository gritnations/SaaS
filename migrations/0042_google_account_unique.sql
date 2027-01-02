-- 0042: one business per Google account, so revoking a disconnected grant never needs a cross-business read.
--
-- Forward-only. Apply once, after 0041, as the database owner.

DO $migration$
BEGIN
    CREATE UNIQUE INDEX google_connections_account_email_key ON google_connections (lower(account_email));
    INSERT INTO schema_migrations (version) VALUES ('0042_google_account_unique');
END
$migration$;
