-- 0029: the email about a payment that arrived after its booking's time was taken.
--
-- Forward-only. Apply once, after 0028, as the database owner.
--
-- When an online payment arrives after its hold ran out and someone else has taken the time, the payment is now
-- refunded at once and both sides are told. If the refund fails, only the business is told, and asked to refund it.
--
--     * email_log: accepts the late payment email.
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
                     'payment_link', 'hold_released', 'late_payment')
        );

    INSERT INTO schema_migrations (version) VALUES ('0029_late_payment_email');
END
$$;
