-- 0031: the test reminder an owner sends to their own address.
--
-- Forward-only. Apply once, after 0030, as the database owner.
--
-- On the reminders settings screen the owner can send themselves a sample of the reminder customers get.
--
--     * email_log: accepts the new kind, ``reminder_test``. These rows have no booking.
--     * reminder_tests: one row per test email asked for, so a business can be held to a few an hour. The API role
--       is not allowed to read the email log, so the count is kept here instead; the log's rule is unchanged.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE email_log DROP CONSTRAINT email_log_kind_check;
    ALTER TABLE email_log
        ADD CONSTRAINT email_log_kind_check CHECK (
            kind IN ('confirmed', 'cancelled', 'moved', 'reminder', 'reminder_early',
                     'trial_started', 'trial_ending', 'trial_ended', 'team_invite',
                     'payment_link', 'hold_released', 'late_payment',
                     'payments_stopped', 'payments_started', 'reminder_test')
        );

    CREATE TABLE reminder_tests (
        id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
        business_id uuid        NOT NULL REFERENCES businesses (id),
        created_at  timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX reminder_tests_business_idx ON reminder_tests (business_id, created_at);

    ALTER TABLE reminder_tests ENABLE ROW LEVEL SECURITY;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON reminder_tests FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON reminder_tests FROM authenticated;
    END IF;
    GRANT SELECT, INSERT ON reminder_tests TO app_api;

    INSERT INTO schema_migrations (version) VALUES ('0031_reminder_test_email');
END
$$;
