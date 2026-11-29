-- 0025: emails about a business's trial, and where to send them.
--
-- Forward-only. Apply once, after 0024, as the database owner.
--
--     * businesses.account_email: the owner's sign-in address, recorded at sign-up from the verified sign-in token.
--       Null for businesses created before this; their trial emails go to the contact email.
--     * trial_notices: one row per business and kind of email ('started', 'ending', 'ended'). claimed_at marks an
--       email as being sent or settled, so two runs never send it twice; a failed send clears it, up to a limit of
--       attempts. sent_at records when the email provider accepted it.
--     * email_log accepts the three trial kinds.
--
-- Businesses that exist when this is applied get no "started" email, and those whose trial has already ended get
-- none at all: their rows are inserted here as already settled.
--
-- Row security is on and the hosted database's public roles hold nothing, as for every other table. The API role may
-- read, add and change notices.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE businesses
        ADD COLUMN account_email text
            CONSTRAINT businesses_account_email CHECK (account_email IS NULL OR length(account_email) BETWEEN 3 AND 254);

    CREATE TABLE trial_notices (
        business_id uuid        NOT NULL REFERENCES businesses (id) ON DELETE CASCADE,
        kind        text        NOT NULL CHECK (kind IN ('started', 'ending', 'ended')),
        claimed_at  timestamptz,
        attempts    smallint    NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 10),
        sent_at     timestamptz,
        PRIMARY KEY (business_id, kind)
    );

    INSERT INTO trial_notices (business_id, kind, claimed_at)
    SELECT id, 'started', now() FROM businesses WHERE trial_ends_at IS NOT NULL;

    INSERT INTO trial_notices (business_id, kind, claimed_at)
    SELECT b.id, k.kind, now()
    FROM businesses b CROSS JOIN (VALUES ('ending'), ('ended')) AS k (kind)
    WHERE b.trial_ends_at <= now();

    ALTER TABLE email_log
        DROP CONSTRAINT email_log_kind_check,
        ADD CONSTRAINT email_log_kind_check CHECK (
            kind IN ('confirmed', 'cancelled', 'moved', 'reminder', 'reminder_early',
                     'trial_started', 'trial_ending', 'trial_ended')
        );

    ALTER TABLE trial_notices ENABLE ROW LEVEL SECURITY;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON trial_notices FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON trial_notices FROM authenticated;
    END IF;

    REVOKE ALL ON trial_notices FROM app_api;
    GRANT SELECT, INSERT, UPDATE ON trial_notices TO app_api;

    INSERT INTO schema_migrations (version) VALUES ('0025_trial_notices');
END
$$;
