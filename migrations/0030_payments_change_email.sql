-- 0030: the emails telling a business's owner that card payments stopped or started.
--
-- Forward-only. Apply once, after 0029, as the database owner.
--
-- When the payment provider says a business's payment account changed, the product asks the provider whether the
-- account can take card payments and, when the answer changes, emails the owner once.
--
--     * email_log: accepts the two new emails.
--
-- No table or grant changes.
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
                     'payments_stopped', 'payments_started')
        );

    INSERT INTO schema_migrations (version) VALUES ('0030_payments_change_email');
END
$$;
