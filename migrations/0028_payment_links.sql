-- 0028: payment links for bookings the business adds.
--
-- Forward-only. Apply once, after 0027, as the database owner.
--
-- The owner, or a staff member allowed to request payment, can add a paid booking and send the customer a link to
-- pay online. The booking is held while the link is open: for 24 hours, or until the appointment if that is sooner.
-- An unpaid link hold is released, and the customer and the business are told once.
--
--     * bookings: payment_link_sent_at marks a link hold, so customers' own short checkouts get no release email.
--       payment_link_by and payment_link_by_name record who sent the link, as the account identifier and the name
--       at the time. link_released_at records that the release emails were claimed, so they are sent once.
--     * email_log: accepts the payment link email and the hold released email.
--
-- The API role already reads and updates bookings, so no grant changes.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE bookings
        ADD COLUMN payment_link_sent_at timestamptz,
        ADD COLUMN payment_link_by      uuid,
        ADD COLUMN payment_link_by_name text CHECK (payment_link_by_name IS NULL OR length(payment_link_by_name) BETWEEN 1 AND 100),
        ADD COLUMN link_released_at     timestamptz;
    CREATE INDEX bookings_link_release_idx ON bookings (hold_expires_at)
        WHERE payment_link_sent_at IS NOT NULL AND link_released_at IS NULL;

    ALTER TABLE email_log DROP CONSTRAINT email_log_kind_check;
    ALTER TABLE email_log
        ADD CONSTRAINT email_log_kind_check CHECK (
            kind IN ('confirmed', 'cancelled', 'moved', 'reminder', 'reminder_early',
                     'trial_started', 'trial_ending', 'trial_ended', 'team_invite',
                     'payment_link', 'hold_released')
        );

    INSERT INTO schema_migrations (version) VALUES ('0028_payment_links');
END
$$;
