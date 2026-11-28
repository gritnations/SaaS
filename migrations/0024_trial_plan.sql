-- 0024: which paid plan a business's trial is of.
--
-- Forward-only. Apply once, after 0023, as the database owner.
--
-- A new business chooses how it starts: a 14-day trial of Starter or of Pro, or the Free plan with no trial.
-- trial_plan records the choice; it is null for a business that started without a trial. trial_ends_at keeps
-- saying when the trial ends. Every business that already has a trial date was given the one trial offered until
-- now, shown to its owner as a Starter trial, so it is recorded as 'starter'.
--
-- The API role already reads, adds and updates businesses, so no grant changes.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE businesses
        ADD COLUMN trial_plan text
            CONSTRAINT businesses_trial_plan CHECK (trial_plan IS NULL OR trial_plan IN ('starter', 'pro'));

    UPDATE businesses SET trial_plan = 'starter' WHERE trial_ends_at IS NOT NULL;

    INSERT INTO schema_migrations (version) VALUES ('0024_trial_plan');
END
$$;
