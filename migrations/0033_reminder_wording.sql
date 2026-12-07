-- 0033: the owner's own heading and opening message for reminder emails.
--
-- Forward-only. Apply once, after 0032, as the database owner. Apply it before deploying code that reads these
-- columns: every booking email is loaded with the same query.
--
--     * businesses: reminder_heading and reminder_intro. Both are optional. NULL means the standard wording, so
--       existing businesses see no change.
--
-- The API role already reads and updates businesses, so no grant changes.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE businesses
        ADD COLUMN reminder_heading text
            CONSTRAINT businesses_reminder_heading
            CHECK (reminder_heading IS NULL OR length(reminder_heading) BETWEEN 1 AND 60),
        ADD COLUMN reminder_intro   text
            CONSTRAINT businesses_reminder_intro
            CHECK (reminder_intro IS NULL OR length(reminder_intro) BETWEEN 1 AND 200);

    INSERT INTO schema_migrations (version) VALUES ('0033_reminder_wording');
END
$$;
